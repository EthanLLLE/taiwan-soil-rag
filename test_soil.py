import json
import random
import unittest
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from statistics import fmean
from unittest.mock import patch

import httpx
import shapefile
from fastapi.testclient import TestClient
from shapely.geometry import Point, Polygon

from build_soil import SOIL, raw_dbf
from soil_api import TO_TWD97, TO_WGS84, connect, create_app, query_soil_at_location, query_soil_in_area

ROOT = Path(__file__).resolve().parent / "soil-output"


class SoilTests(unittest.TestCase):
    def test_full_export_value_parity_and_counts(self):
        def exported():
            for file in sorted((ROOT / "jsonl").glob("*.jsonl")):
                with file.open(encoding="utf-8") as stream:
                    yield from map(json.loads, stream)

        with closing(connect()) as db:
            rows = db.execute("SELECT grid_id, payload FROM grid ORDER BY id")
            for index, (raw, record, db_record) in enumerate(
                    zip(raw_dbf(SOIL.with_suffix(".dbf")), exported(), rows, strict=True), 1):
                grid_id, payload = db_record
                self.assertEqual(grid_id, record["grid_id"])
                self.assertEqual(index, record["metadata"]["source_record"])
                self.assertEqual(json.loads(payload), record)
                for field, token in raw.items():
                    original = record["raw_measurements"][field]
                    value = record["measurements"][field]
                    status = record["data_status"][field]
                    if not token or set(token) == {"*"}:
                        self.assertEqual((original, value, status), (None, None, "missing"))
                    elif Decimal(token) == 0:
                        self.assertEqual((Decimal(original), value, status), (0, None, "zero_unverified"))
                    else:
                        self.assertEqual(Decimal(original), Decimal(token))
                        self.assertEqual(Decimal(str(value)), Decimal(token))
                        self.assertEqual(status, "reported")
            self.assertEqual(index, 134998)
            self.assertEqual(db.execute("SELECT count(*) FROM grid_index").fetchone()[0], index)

    def test_30_centers_against_original_polygons(self):
        with closing(connect()) as db, shapefile.Reader(str(SOIL)) as reader:
            for index in random.Random(3826).sample(range(134998), 30):
                grid_id, lon, lat = db.execute("SELECT grid_id, lon, lat FROM grid WHERE id=?", (index + 1,)).fetchone()
                x, y = TO_TWD97.transform(lon, lat)
                self.assertTrue(Polygon(reader.shape(index).points).contains(Point(x, y)))
                result = query_soil_at_location(latitude=lat, longitude=lon)
                self.assertEqual(result["status"], "ok")
                self.assertEqual([grid["grid_id"] for grid in result["grids"]], [grid_id])
        lon, lat = TO_WGS84.transform(250000, 0)
        self.assertAlmostEqual(lon, 121.0, places=7)
        self.assertAlmostEqual(lat, 0.0, places=7)

    def test_boundary_and_no_coverage(self):
        with closing(connect()) as db:
            west, south, east, north = db.execute("SELECT west,south,east,north FROM grid WHERE id=1").fetchone()
        lon, lat = TO_WGS84.transform(east, (south + north) / 2)
        result = query_soil_at_location(latitude=lat, longitude=lon)
        self.assertEqual(result["status"], "on_boundary")
        self.assertEqual(len(result["grids"]), 2)
        self.assertEqual(query_soil_at_location(latitude=0, longitude=0)["status"], "no_coverage")
        self.assertEqual(query_soil_at_location(latitude=23, longitude=120)["status"], "no_coverage")

    def test_address_provider_and_rest(self):
        with closing(connect()) as db:
            grid_id, lon, lat = db.execute("SELECT grid_id, lon, lat FROM grid WHERE id=1").fetchone()
        request = httpx.Request("GET", "https://geocoder.example/search")
        answer = dict(lat=str(lat), lon=str(lon), display_name="驗收用地址")
        with (patch.dict("os.environ", {"SOIL_GEOCODER_URL": str(request.url)}),
              patch("soil_api.httpx.get") as get,
              TestClient(create_app()) as client):
            get.return_value = httpx.Response(200, json=[answer], request=request)
            result = client.post("/soil/location", json={"address": "驗收用地址"}).json()
            self.assertEqual(result["grids"][0]["grid_id"], grid_id)
            self.assertEqual(result["grids"][0]["measurements"]["pH_H2O"], 4.72)
            self.assertEqual(get.call_args.kwargs["params"]["countrycodes"], "tw")
            get.return_value = httpx.Response(200, json=[answer, answer], request=request)
            self.assertEqual(client.post("/soil/location", json={"address": "地標"}).json()["status"], "ambiguous_address")
            self.assertEqual(client.post("/soil/location", json={"latitude": 999, "longitude": 121}).status_code, 422)

    def test_admin_and_bbox_statistics(self):
        with closing(connect()) as db, TestClient(create_app()) as client:
            areas = [("新北市", "石門區"), ("新北市", "三芝區")]
            for county, district in areas:
                rows = [json.loads(payload)["measurements"]["pH_H2O"] for payload, in
                        db.execute("SELECT payload FROM grid WHERE county=? AND district=?", (county, district))]
                expected = [v for v in rows if v is not None]
                result = client.post("/soil/area", json=dict(county=county, district=district, indicators=["pH_H2O"])).json()
                self.assertEqual(result["grid_count"], len(rows))
                self.assertAlmostEqual(result["statistics"]["pH_H2O"]["mean"], fmean(expected))
            lon, lat = db.execute("SELECT lon,lat FROM grid WHERE id=1").fetchone()
            result = query_soil_in_area(bbox=[lon-.0001, lat-.0001, lon+.0001, lat+.0001], indicators=["M3_P", "pH_H2O"])
        self.assertEqual(result["grid_count"], 1)
        self.assertIsNone(result["statistics"]["M3_P"]["mean"])
        self.assertEqual(result["statistics"]["pH_H2O"]["median"], 4.72)

    def test_mcp_list_and_call(self):
        headers = {"Accept": "application/json, text/event-stream"}
        with TestClient(create_app(), base_url="http://127.0.0.1:8000") as client:
            result = client.post("/tools/mcp", headers=headers,
                                 json=dict(jsonrpc="2.0", id=1, method="tools/list")).json()
            self.assertEqual({tool["name"] for tool in result["result"]["tools"]},
                             {"query_soil_at_location", "query_soil_in_area"})
            result = client.post("/tools/mcp", headers=headers, json=dict(
                jsonrpc="2.0", id=2, method="tools/call", params=dict(
                    name="query_soil_at_location", arguments=dict(latitude=0, longitude=0)))).json()
            self.assertEqual(result["result"]["structuredContent"]["status"], "no_coverage")


if __name__ == "__main__":
    unittest.main()
