import os
import json

import osmnx as ox
import geopandas as gpd

from shapely.ops import unary_union
from sqlalchemy import create_engine, text, Text

# -------- PostGIS connection string --------
# 推荐用环境变量 PG_CONN 覆盖；默认值仅作示例
PG_CONN = os.environ.get(
    "PG_CONN",
    "postgresql+psycopg2://postgres:CHANGE_ME@localhost:5432/gis_db"
)

# -------- OSM tags (only hospitals) --------
TAGS = {"amenity": ["hospital"]}

TABLE_NAME = "osm_spb_features"

def pick_first_nonempty(series):
    """Pick the first non-empty value from a pandas Series."""
    for v in series:
        if v is None:
            continue
        s = str(v).strip()
        if s != "":
            return v
    return None

def merge_dicts(dicts):
    """Merge a list of dicts, keeping the first non-null value for each key."""
    merged = {}
    for d in dicts:
        if not isinstance(d, dict):
            continue
        for k, v in d.items():
            if v is None:
                continue
            if k not in merged:
                merged[k] = v
    return merged

def main():
    # 1) 使用 osmnx.geocode_to_gdf 获取圣彼得堡行政边界，并提取医院要素
    place = "Saint Petersburg, Russia"
    gdf_place = ox.geocode_to_gdf(place)
    if gdf_place.empty:
        raise RuntimeError(f"未获取到指定地点的边界: {place}")
    polygon = gdf_place.loc[0, "geometry"]
    gdf = ox.features_from_polygon(polygon, TAGS)

    if gdf.empty:
        raise RuntimeError("未获取到任何医院要素，请检查地点名称或 TAGS 是否正确。")

    # 2) Normalize columns
    gdf = gdf.reset_index()

    if "osmid" not in gdf.columns and "id" in gdf.columns:
        gdf = gdf.rename(columns={"id": "osmid"})
    if "element_type" not in gdf.columns and "type" in gdf.columns:
        gdf = gdf.rename(columns={"type": "element_type"})
    if "name" not in gdf.columns:
        gdf["name"] = None

    # Keep base cols and pack the rest into tags dict
    base_cols = {"osmid", "element_type", "name", "geometry"}
    tag_cols = [c for c in gdf.columns if c not in base_cols]

    tags_as_dict = gdf[tag_cols].where(gdf[tag_cols].notnull(), None).to_dict(orient="records")
    out = gdf[["osmid", "element_type", "name", "geometry"]].copy()
    out["tags"] = tags_as_dict  # 注意：此时 tags 还是 dict（不要先 dumps）

    # Rename geometry column for PostGIS table schema
    out = out.rename(columns={"geometry": "geom"})
    out = gpd.GeoDataFrame(out, geometry="geom", crs="EPSG:4326")

    # 3) Debug: confirm DB/schema/table row count (before insert)
    engine = create_engine(PG_CONN)
    with engine.begin() as conn:
        db = conn.execute(text("SELECT current_database(), current_user, current_schema();")).fetchone()
        print("DB/User/Schema:", db)
        cnt = conn.execute(text(f"SELECT COUNT(*) FROM public.{TABLE_NAME};")).scalar()
        print(f"Rows in {TABLE_NAME} before insert:", cnt)

    # 4) Batch-level de-dup by merging duplicates (方案 2)
    dup_n = int(out.duplicated(subset=["osmid", "element_type"]).sum())
    print("Duplicate rows in this batch:", dup_n)

    if dup_n > 0:
        merged = (
            out.groupby(["osmid", "element_type"], as_index=False)
               .agg(
                   name=("name", pick_first_nonempty),
                   tags=("tags", merge_dicts),
                   geom=("geom", lambda gs: unary_union(list(gs)))
               )
        )
        out = gpd.GeoDataFrame(merged, geometry="geom", crs="EPSG:4326")

    # 5) Convert tags dict -> JSON text (valid JSON) for COPY; Postgres casts text -> jsonb
    out["tags"] = out["tags"].apply(
        lambda d: json.dumps(d, ensure_ascii=False, default=str) if isinstance(d, dict) else None
    )

    # 6) Create target table (mixed geometry)
    with engine.begin() as conn:
        conn.execute(text(f"""
            CREATE TABLE IF NOT EXISTS public.{TABLE_NAME} (
                id BIGSERIAL PRIMARY KEY,
                osmid BIGINT,
                element_type TEXT,
                name TEXT,
                tags JSONB,
                geom geometry(Geometry, 4326)
            );
        """))
        # 你已有唯一约束也没问题；若没有，可以创建
        conn.execute(text(f"""
            DO $$
            BEGIN
                IF NOT EXISTS (
                    SELECT 1 FROM pg_indexes
                    WHERE schemaname='public' AND indexname='{TABLE_NAME}_uniq'
                ) THEN
                    EXECUTE 'CREATE UNIQUE INDEX {TABLE_NAME}_uniq ON public.{TABLE_NAME} (osmid, element_type)';
                END IF;
            END$$;
        """))

    # 7) Insert (append) - now batch is unique, so it won't violate unique index on an empty table
    out.to_postgis(
        TABLE_NAME,
        engine,
        if_exists="append",
        index=False,
        dtype={"tags": Text()},  # text -> jsonb cast by Postgres
    )

    with engine.begin() as conn:
        conn.execute(text(f"CREATE INDEX IF NOT EXISTS {TABLE_NAME}_geom_gix ON public.{TABLE_NAME} USING GIST (geom);"))
        conn.execute(text(f"ANALYZE public.{TABLE_NAME};"))

    print(f"Done. Inserted {len(out)} features into {TABLE_NAME}.")

if __name__ == "__main__":
    main()
