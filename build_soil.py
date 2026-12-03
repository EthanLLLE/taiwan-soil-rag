import argparse
import hashlib
import io
import json
import math
import shutil
import sqlite3
import struct
import tempfile
from collections import Counter
from contextlib import closing
from pathlib import Path
from zipfile import ZipFile

import shapefile
from pyproj import CRS, Transformer
from shapely import STRtree, Point, Polygon, make_valid
from shapely.geometry import shape

from soil_model import BOUNDARY_SOURCE, FIELDS, LIMITATION, SOURCE, parse_measurement

ROOT = Path(__file__).resolve().parent
SOIL = ROOT / "全台平地農田表土層土壤網格肥力資訊.shp"
DEFAULT_TOWNS = ROOT / "nlsc-townships.zip"


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def raw_dbf(path):
    with path.open("rb") as stream:
        header = stream.read(32)
        count, header_bytes, row_bytes = struct.unpack_from("<IHH", header, 4)
        columns = []
        while (first := stream.read(1)) != b"\r":
            desc = first + stream.read(31)
            columns.append((desc[:11].split(b"\0")[0].decode("ascii"), desc[16]))
        if [key for key, _ in columns] != list(FIELDS) or 1 + sum(n for _, n in columns) != row_bytes:
            raise ValueError("DBF 欄位或記錄長度與資料字典不一致")
        stream.seek(header_bytes)
        for _ in range(count):
            row = stream.read(row_bytes)
            if len(row) != row_bytes or row[0:1] != b" ":
                raise ValueError("DBF 有損毀或已刪除記錄，請先確認與幾何的對應")
            offset = 1
            values = {}
            for key, width in columns:
                values[key] = row[offset:offset + width].decode("ascii").strip()
                offset += width
            yield values


class Townships:
    def __init__(self, archive, layer):
        self.names, polygons = [], []
        with ZipFile(archive) as source:
            members = {Path(name).stem: name for name in source.namelist()
                       if name.lower().endswith(".shp")}
            choices = [name for name in members if name.upper().startswith("TOWN_MOI_")]
            if layer is None:
                if len(choices) != 1:
                    raise ValueError(f"請用 --town-layer 指定主圖層：{list(members)}")
                layer = choices[0]
            stem = members[layer][:-4]
            crs = CRS.from_wkt(source.read(stem + ".prj").decode("utf-8-sig"))
            self.project = Transformer.from_crs(3826, crs, always_xy=True)
            with shapefile.Reader(shp=io.BytesIO(source.read(stem + ".shp")),
                                  dbf=io.BytesIO(source.read(stem + ".dbf"))) as reader:
                for row in reader.iterShapeRecords():
                    values = row.record.as_dict()
                    names = tuple(str(values[key]).strip() for key in ("COUNTYNAME", "TOWNNAME", "TOWNCODE"))
                    if not all(names):
                        raise ValueError("鄉鎮圖層缺少行政區名稱或代碼")
                    polygons.append(make_valid(shape(row.shape.__geo_interface__)))
                    self.names.append(names)
        self.layer = layer
        self.tree = STRtree(polygons)

    def lookup(self, x, y):
        point = Point(*self.project.transform(x, y, errcheck=True))
        matches = {self.names[i] for i in self.tree.query(point, predicate="covered_by")}
        if len(matches) == 1:
            return (*matches.pop(), "matched")
        return (None, None, None, "ambiguous" if matches else "unmatched")


def build(soil, towns, town_layer, target, chunk_size):
    if target.exists():
        raise FileExistsError(f"輸出已存在：{target}，請使用新的 --out 路徑")
    source_crs = CRS.from_wkt(soil.with_suffix(".prj").read_text(encoding="utf-8-sig"))
    if source_crs.to_epsg() != 3826:
        raise ValueError(f"預期 EPSG:3826，收到 {source_crs.name}")
    districts = Townships(towns, town_layer)
    target.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".soil-build-", dir=target.parent))
    try:
        export(soil, towns, districts, staging, chunk_size)
        staging.rename(target)
    finally:
        if staging.exists():
            shutil.rmtree(staging)


def export(soil, towns, districts, output, chunk_size):
    full = output / "jsonl"
    full.mkdir()
    shutil.copyfile(ROOT / "土壤資料字典.md", output / "土壤資料字典.md")
    projector = Transformer.from_crs(3826, 4326, always_xy=True)
    counters = {key: Counter() for key in FIELDS}
    area_counts = Counter()
    origin = None
    with (closing(sqlite3.connect(output / "soil.sqlite")) as db,
          (output / "pilot.jsonl").open("w", encoding="utf-8", newline="\n") as pilot,
          shapefile.Reader(str(soil)) as reader):
        db.executescript("""
            CREATE TABLE grid (
                id INTEGER PRIMARY KEY, grid_id TEXT NOT NULL UNIQUE,
                county TEXT, district TEXT, lon REAL NOT NULL, lat REAL NOT NULL,
                west REAL NOT NULL, south REAL NOT NULL, east REAL NOT NULL, north REAL NOT NULL,
                payload TEXT NOT NULL
            );
            CREATE INDEX grid_admin ON grid(county, district);
            CREATE VIRTUAL TABLE grid_index USING rtree(id, west, east, south, north);
        """)
        shard = None
        try:
            for index, (geom, raw) in enumerate(zip(reader.iterShapes(), raw_dbf(soil.with_suffix(".dbf")), strict=True), 1):
                west, south, east, north = geom.bbox
                corners = {(west, south), (west, north), (east, south), (east, north)}
                if (geom.shapeType != shapefile.POLYGON or list(geom.parts) != [0]
                        or len(geom.points) != 5 or geom.points[0] != geom.points[-1]
                        or {tuple(p) for p in geom.points[:-1]} != corners
                        or not math.isclose(Polygon(geom.points).area, 62500, abs_tol=0.01)
                        or abs(east - west - 250) > 1e-6 or abs(north - south - 250) > 1e-6):
                    raise ValueError(f"第 {index} 筆不是預期的 250 公尺矩形")
                if origin is None:
                    origin = west, south
                for coordinate, base in zip((west, south), origin):
                    offset = (coordinate - base) / 250
                    if abs(offset - round(offset)) > 1e-8:
                        raise ValueError(f"第 {index} 筆未對齊 250 公尺網格")
                grid_id = f"soil_3826_{west:.4f}_{south:.4f}"
                x, y = (west + east) / 2, (south + north) / 2
                lon, lat = projector.transform(x, y, errcheck=True)
                extent = projector.transform_bounds(west, south, east, north, densify_pts=21, errcheck=True)
                county, district, town_code, admin_status = districts.lookup(x, y)
                area_counts[admin_status] += 1
                metadata = dict(county=county, district=district, town_code=town_code,
                                admin_status=admin_status, longitude=lon, latitude=lat,
                                bbox_wgs84=extent, center_twd97=[x, y], bbox_twd97=[west, south, east, north],
                                epsg=4326, source_epsg=3826, source=SOURCE,
                                boundary_source=BOUNDARY_SOURCE, boundary_layer=districts.layer,
                                source_record=index)
                original, measures, statuses = {}, {}, {}
                for key, token in raw.items():
                    original[key], measures[key], statuses[key] = parse_measurement(token)
                    counters[key][statuses[key]] += 1
                location = f"{county}{district}" if county else "行政區未確認"
                values = "；".join(f"{key} {FIELDS[key][0]} {measures[key]}"
                                   for key in FIELDS if measures[key] is not None)
                content = (f"土壤網格 {grid_id}，中心點行政區 {location}，經度 {lon:.7f}，緯度 {lat:.7f}。"
                           f"{values or '無可用測值'}。{LIMITATION}")
                record = dict(grid_id=grid_id, content=content, metadata=metadata, measurements=measures,
                              raw_measurements=original, data_status=statuses, limitation=LIMITATION)
                payload = encode(record)
                db.execute("INSERT INTO grid VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                           (index, grid_id, county, district, lon, lat, west, south, east, north, payload))
                db.execute("INSERT INTO grid_index VALUES (?,?,?,?,?)", (index, west, east, south, north))
                if (index - 1) % chunk_size == 0:
                    if shard:
                        shard.close()
                    shard = (full / f"soil-{(index - 1) // chunk_size + 1:03d}.jsonl").open("w", encoding="utf-8", newline="\n")
                shard.write(payload + "\n")
                if (index - 1) % 113 == 0:
                    pilot.write(payload + "\n")
            if origin is None:
                raise ValueError("土壤來源沒有記錄")
            db.commit()
        finally:
            if shard:
                shard.close()
    shards = sorted(full.glob("*.jsonl"))
    if any(path.stat().st_size >= 100_000_000 for path in shards):
        raise ValueError("分檔超過 100 MB，請降低 --chunk-size")
    manifest = dict(records=index, fields=counters, admin=area_counts, sources={},
                    boundary_layer=districts.layer,
                    shards=[dict(name=p.name, bytes=p.stat().st_size) for p in shards])
    for path in [*(soil.with_suffix(ext) for ext in (".dbf", ".shp", ".shx", ".prj", ".cpg")), towns]:
        with path.open("rb") as stream:
            manifest["sources"][path.name] = hashlib.file_digest(stream, "sha256").hexdigest()
    (output / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--soil", type=Path, default=SOIL)
    parser.add_argument("--townships", type=Path, default=DEFAULT_TOWNS)
    parser.add_argument("--town-layer")
    parser.add_argument("--out", type=Path, default=ROOT / "soil-output")
    parser.add_argument("--chunk-size", type=int, default=6000)
    args = parser.parse_args()
    if args.chunk_size < 1:
        parser.error("--chunk-size 必須大於零")
    build(args.soil, args.townships, args.town_layer, args.out, args.chunk_size)
    print(args.out.resolve())
