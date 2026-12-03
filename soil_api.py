import json
import math
import os
import sqlite3
from contextlib import asynccontextmanager, closing
from pathlib import Path
from statistics import fmean, quantiles
from typing import Any

import httpx
from fastapi import APIRouter, FastAPI, HTTPException
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import BaseModel
from pyproj import Transformer

from soil_model import FIELDS, LIMITATION, SOURCE

DEFAULT_DB = Path(__file__).resolve().parent / "soil-output" / "soil.sqlite"
TO_TWD97 = Transformer.from_crs(4326, 3826, always_xy=True)
TO_WGS84 = Transformer.from_crs(3826, 4326, always_xy=True)


def connect():
    path = Path(os.getenv("SOIL_DB", str(DEFAULT_DB))).resolve()
    return sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)


def check_point(lat, lon):
    if not all(math.isfinite(v) for v in (lat, lon)) or not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise ValueError("請提供有效的 WGS84 經緯度")


def geocode(address):
    url = os.getenv("SOIL_GEOCODER_URL")
    if not url:
        return {"status": "geocoder_not_configured", "message": "請提供 WGS84 經緯度。"}
    try:
        response = httpx.get(url, params={"q": address, "format": "jsonv2", "countrycodes": "tw", "limit": 5},
                             headers={"User-Agent": os.getenv("SOIL_GEOCODER_USER_AGENT", "soil-grid-agent/1.0")},
                             timeout=5)
        response.raise_for_status()
        candidates = []
        for item in response.json():
            lat, lon = float(item["lat"]), float(item["lon"])
            check_point(lat, lon)
            candidates.append(dict(latitude=lat, longitude=lon, label=str(item["display_name"])))
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        return {"status": "geocoder_unavailable", "message": "地址服務無法使用，請提供 WGS84 經緯度。"}
    if not candidates:
        return {"status": "address_not_found"}
    if len(candidates) > 1:
        return {"status": "ambiguous_address", "candidates": candidates}
    return {"status": "ok", **candidates[0]}


def query_soil_at_location(address: str | None = None, latitude: float | None = None,
                           longitude: float | None = None) -> dict[str, Any]:
    """查詢實際涵蓋 WGS84 點位的土壤網格；地址需配置地理編碼。"""
    matched_address = None
    if address is not None:
        address = address.strip()
        if not address or len(address) > 250 or latitude is not None or longitude is not None:
            raise ValueError("請擇一提供地址／地標（最多 250 字）或一組經緯度")
        result = geocode(address)
        if result["status"] != "ok":
            return result
        latitude, longitude = result["latitude"], result["longitude"]
        matched_address = result["label"]
    if latitude is None or longitude is None:
        raise ValueError("請提供地址／地標或同時提供 latitude 與 longitude")
    check_point(latitude, longitude)
    result = dict(source=SOURCE, limitation=LIMITATION, latitude=latitude, longitude=longitude,
                  geocoded_location=matched_address)
    if not (20 <= latitude <= 27 and 118 <= longitude <= 123):
        return dict(status="no_coverage", grids=[], **result)
    x, y = TO_TWD97.transform(longitude, latitude, errcheck=True)
    # Tolerance only compensates for sub-micrometre CRS round-trip error.
    epsilon = 1e-6
    limits = x + epsilon, x - epsilon, y + epsilon, y - epsilon
    with closing(connect()) as db:
        rows = db.execute("""
            SELECT g.payload FROM grid_index i JOIN grid g ON i.id = g.id
            WHERE i.west <= ? AND i.east >= ? AND i.south <= ? AND i.north >= ?
              AND g.west <= ? AND g.east >= ? AND g.south <= ? AND g.north >= ?
            ORDER BY g.grid_id
        """, limits * 2)
        grids = [json.loads(payload) for payload, in rows]
    status = "no_coverage" if not grids else "on_boundary" if len(grids) > 1 else "ok"
    return dict(status=status, grids=grids, **result)


def query_soil_in_area(county: str | None = None, district: str | None = None,
                       bbox: list[float] | None = None, indicators: list[str] | None = None) -> dict[str, Any]:
    """依網格中心的縣市／鄉鎮、或 WGS84 西南東北範圍，統計指定欄位。"""
    county = county.strip().replace("台", "臺") if county is not None else None
    district = district.strip().replace("台", "臺") if district is not None else None
    if ((district and not county) or not (county or bbox is not None)
            or county == "" or district == ""):
        raise ValueError("請指定縣市或 bbox。鄉鎮市區須搭配有效的縣市")
    fields = list(dict.fromkeys(indicators if indicators is not None else FIELDS))
    if not fields or any(field not in FIELDS for field in fields):
        raise ValueError("indicators 至少須包含一個資料字典中的欄位代碼")
    clauses, parameters = [], []
    if county:
        clauses.append("county = ?")
        parameters.append(county)
    if district:
        clauses.append("district = ?")
        parameters.append(district)
    if bbox is not None:
        if len(bbox) != 4:
            raise ValueError("bbox 須為 [西, 南, 東, 北]")
        west, south, east, north = bbox
        check_point(south, west)
        check_point(north, east)
        if west >= east or south >= north:
            raise ValueError("bbox 的西界須小於東界、南界須小於北界")
        clauses.append("lon BETWEEN ? AND ? AND lat BETWEEN ? AND ?")
        parameters.extend((west, east, south, north))
    values = {key: [] for key in fields}
    count = 0
    with closing(connect()) as db:
        for payload, in db.execute("SELECT payload FROM grid WHERE " + " AND ".join(clauses), parameters):
            count += 1
            record = json.loads(payload)["measurements"]
            for key in fields:
                if record[key] is not None:
                    values[key].append(record[key])
    statistics = {}
    for key, numbers in values.items():
        p25, p50, p75 = (quantiles(numbers, n=4, method="inclusive") if len(numbers) > 1
                         else numbers * 3 if numbers else [None] * 3)
        statistics[key] = dict(valid_count=len(numbers), excluded_count=count - len(numbers),
                               mean=fmean(numbers) if numbers else None, median=p50,
                               p25=p25, p75=p75, minimum=min(numbers, default=None),
                               maximum=max(numbers, default=None))
    return dict(status="ok" if count else "no_coverage", grid_count=count, statistics=statistics,
                selection_method="grid_center", county=county, district=district, bbox=bbox,
                source=SOURCE, limitation=LIMITATION)


class LocationRequest(BaseModel):
    address: str | None = None
    latitude: float | None = None
    longitude: float | None = None


class AreaRequest(BaseModel):
    county: str | None = None
    district: str | None = None
    bbox: list[float] | None = None
    indicators: list[str] | None = None


router = APIRouter()


@router.post("/soil/location", operation_id="query_soil_at_location")
def location(request: LocationRequest):
    try:
        return query_soil_at_location(**request.model_dump())
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@router.post("/soil/area", operation_id="query_soil_in_area")
def area(request: AreaRequest):
    try:
        return query_soil_in_area(**request.model_dump())
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


def create_app():
    mcp_host = os.getenv("SOIL_MCP_HOST")
    security = None
    if mcp_host:
        security = TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=[mcp_host, mcp_host + ":*"],
            allowed_origins=["https://" + mcp_host],
        )
    mcp = FastMCP("Taiwan farmland soil", stateless_http=True, json_response=True, transport_security=security)
    mcp.tool(structured_output=True)(query_soil_at_location)
    mcp.tool(structured_output=True)(query_soil_in_area)
    mcp_app = mcp.streamable_http_app()

    @asynccontextmanager
    async def lifespan(_app):
        async with mcp.session_manager.run():
            yield

    application = FastAPI(title="臺灣農田表土查詢", lifespan=lifespan)
    application.include_router(router)
    application.mount("/tools", mcp_app)
    return application


app = create_app()
