import os
from typing import Any, Dict, List, Optional

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, Body, HTTPException
from fastapi.middleware.cors import CORSMiddleware

from db import FEATURES_TABLE, fetch_all, fetch_one

load_dotenv()

OSRM_BASE = os.getenv("OSRM_BASE", "http://router.project-osrm.org").rstrip("/")
NOMINATIM_BASE = os.getenv("NOMINATIM_BASE", "https://nominatim.openstreetmap.org").rstrip("/")
NOMINATIM_USER_AGENT = os.getenv("NOMINATIM_USER_AGENT", "spb-hospital-app/1.0")

app = FastAPI(title="SPB Hospital Search & Driving Route API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # 生产环境请收敛到你的前端域名
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ---------- helpers ----------
def feature_from_row(row: Dict[str, Any]) -> Dict[str, Any]:
    # row 需要包含 geom_geojson (json dict)
    geom = row.get("geom_geojson")
    props = {k: v for k, v in row.items() if k not in ("geom_geojson",)}
    return {"type": "Feature", "geometry": geom, "properties": props}

def featurecollection(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    return {"type": "FeatureCollection", "features": [feature_from_row(r) for r in rows]}

async def geocode_one(address: str) -> Dict[str, float]:
    url = f"{NOMINATIM_BASE}/search"
    params = {"q": address, "format": "jsonv2", "limit": 1, "addressdetails": 1}
    headers = {"User-Agent": NOMINATIM_USER_AGENT}
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            r = await client.get(url, params=params, headers=headers)
            r.raise_for_status()
            data = r.json()
    except Exception as e:
        raise HTTPException(502, f"Geocoding failed: {e}")

    if not data:
        raise HTTPException(404, "Address not found")

    return {"lon": float(data[0]["lon"]), "lat": float(data[0]["lat"]), "display_name": data[0].get("display_name", "")}

async def osrm_route(a_lon: float, a_lat: float, b_lon: float, b_lat: float) -> Dict[str, Any]:
    url = f"{OSRM_BASE}/route/v1/driving/{a_lon},{a_lat};{b_lon},{b_lat}"
    params = {"overview": "full", "geometries": "geojson", "steps": "false"}
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            r = await client.get(url, params=params)
            r.raise_for_status()
            data = r.json()
    except Exception as e:
        raise HTTPException(502, f"OSRM route failed: {e}")

    routes = data.get("routes") or []
    if not routes:
        raise HTTPException(502, "OSRM returned no routes")

    best = routes[0]
    if not best.get("geometry"):
        raise HTTPException(502, "OSRM missing geometry")

    return {
        "distance_m": float(best.get("distance", 0.0)),
        "duration_s": float(best.get("duration", 0.0)),
        "geometry": best["geometry"],  # GeoJSON LineString
    }

# ---------- endpoints ----------
@app.get("/health")
def health():
    return {"ok": True}

@app.post("/geocode")
async def geocode(payload: Dict[str, Any] = Body(...)):
    q = (payload.get("q") or payload.get("address") or "").strip()
    limit = int(payload.get("limit", 5))
    if not q:
        raise HTTPException(400, "q/address required")

    # 返回多个候选，用于前端选择
    url = f"{NOMINATIM_BASE}/search"
    params = {"q": q, "format": "jsonv2", "limit": limit, "addressdetails": 1}
    headers = {"User-Agent": NOMINATIM_USER_AGENT}
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            r = await client.get(url, params=params, headers=headers)
            r.raise_for_status()
            data = r.json()
    except Exception as e:
        raise HTTPException(502, f"Geocoding failed: {e}")

    results = []
    for item in data:
        try:
            results.append({
                "display_name": item.get("display_name"),
                "lon": float(item.get("lon")),
                "lat": float(item.get("lat")),
                "type": item.get("type"),
                "class": item.get("class"),
                "address": item.get("address", {}),
            })
        except Exception:
            continue

    return {"query": q, "results": results}

@app.post("/hospitals/nearby")
async def hospitals_nearby(payload: Dict[str, Any] = Body(...)):
    """
    输入：
      - lon, lat 或 address
      - radius_m (米，可配置)
      - limit
    输出：半径内医院 FeatureCollection + 直线距离 dist_m
    """
    lon = payload.get("lon")
    lat = payload.get("lat")
    address = (payload.get("address") or "").strip()

    radius_m = float(payload.get("radius_m", 3000))
    limit = int(payload.get("limit", 200))

    if (lon is None or lat is None) and address:
        g = await geocode_one(address)
        lon, lat = g["lon"], g["lat"]

    if lon is None or lat is None:
        raise HTTPException(400, "lon/lat or address required")

    sql = f"""
    WITH p AS (SELECT ST_SetSRID(ST_MakePoint(%s,%s),4326) AS pt)
    SELECT
      id,
      COALESCE(name,'') AS name,
      tags,
      ST_X(ST_PointOnSurface(geom)) AS lon,
      ST_Y(ST_PointOnSurface(geom)) AS lat,
      ST_Distance(ST_PointOnSurface(geom)::geography, p.pt::geography) AS dist_m,
      ST_AsGeoJSON(geom)::json AS geom_geojson
    FROM public.{FEATURES_TABLE}, p
    WHERE ST_DWithin(ST_PointOnSurface(geom)::geography, p.pt::geography, %s)
    ORDER BY dist_m
    LIMIT %s;
    """
    rows = fetch_all(sql, (float(lon), float(lat), radius_m, limit))

    return {
        "origin": {"lon": float(lon), "lat": float(lat), "radius_m": radius_m},
        "hospitals": featurecollection(rows),
    }

@app.post("/route/to-hospital")
async def route_to_hospital(payload: Dict[str, Any] = Body(...)):
    """
    输入：lon,lat 或 address + hospital_id
    输出：驾车路线（GeoJSON Feature）+ 距离/时长
    """
    lon = payload.get("lon")
    lat = payload.get("lat")
    address = (payload.get("address") or "").strip()
    hospital_id = payload.get("hospital_id")

    if (lon is None or lat is None) and address:
        g = await geocode_one(address)
        lon, lat = g["lon"], g["lat"]

    if lon is None or lat is None or hospital_id is None:
        raise HTTPException(400, "lon/lat (or address) and hospital_id required")

    sql = f"""
    SELECT
      id,
      COALESCE(name,'') AS name,
      tags,
      ST_X(ST_PointOnSurface(geom)) AS lon,
      ST_Y(ST_PointOnSurface(geom)) AS lat,
      ST_Distance(
        ST_PointOnSurface(geom)::geography,
        ST_SetSRID(ST_MakePoint(%s,%s),4326)::geography
      ) AS straight_m
    FROM public.{FEATURES_TABLE}
    WHERE id=%s
    LIMIT 1;
    """
    h = fetch_one(sql, (float(lon), float(lat), int(hospital_id)))
    if not h:
        raise HTTPException(404, "Hospital not found")

    r = await osrm_route(float(lon), float(lat), float(h["lon"]), float(h["lat"]))

    route_feature = {
        "type": "Feature",
        "geometry": r["geometry"],
        "properties": {
            "mode": "driving",
            "drive_distance_m": r["distance_m"],
            "drive_duration_s": r["duration_s"],
        },
    }

    return {
        "origin": {"lon": float(lon), "lat": float(lat)},
        "hospital": h,
        "route": route_feature,
    }

@app.post("/route/shortest")
async def route_shortest(payload: Dict[str, Any] = Body(...)):
    """
    输入：lon,lat 或 address + radius_m + candidates
    逻辑：
      1) 半径内按直线距离取 candidates 个候选医院
      2) 对候选逐个调用 OSRM，取驾车距离最短者
    输出：最短路线 + 最佳医院 + 候选评分列表
    """
    lon = payload.get("lon")
    lat = payload.get("lat")
    address = (payload.get("address") or "").strip()
    radius_m = float(payload.get("radius_m", 3000))
    candidates = int(payload.get("candidates", 10))

    if (lon is None or lat is None) and address:
        g = await geocode_one(address)
        lon, lat = g["lon"], g["lat"]

    if lon is None or lat is None:
        raise HTTPException(400, "lon/lat or address required")

    a_lon, a_lat = float(lon), float(lat)

    sql = f"""
    WITH p AS (SELECT ST_SetSRID(ST_MakePoint(%s,%s),4326) AS pt)
    SELECT
      id,
      COALESCE(name,'') AS name,
      tags,
      ST_X(ST_PointOnSurface(geom)) AS lon,
      ST_Y(ST_PointOnSurface(geom)) AS lat,
      ST_Distance(ST_PointOnSurface(geom)::geography, p.pt::geography) AS dist_m
    FROM public.{FEATURES_TABLE}, p
    WHERE ST_DWithin(ST_PointOnSurface(geom)::geography, p.pt::geography, %s)
    ORDER BY dist_m
    LIMIT %s;
    """
    near = fetch_all(sql, (a_lon, a_lat, radius_m, candidates))

    if not near:
        raise HTTPException(404, "No hospitals found in radius (try larger radius_m)")

    scored = []
    for h in near:
        rr = await osrm_route(a_lon, a_lat, float(h["lon"]), float(h["lat"]))
        scored.append({
            "hospital": h,
            "drive_distance_m": rr["distance_m"],
            "drive_duration_s": rr["duration_s"],
            "route_geometry": rr["geometry"],
        })

    scored.sort(key=lambda x: x["drive_distance_m"])
    best = scored[0]

    route_feature = {
        "type": "Feature",
        "geometry": best["route_geometry"],
        "properties": {
            "mode": "driving",
            "drive_distance_m": best["drive_distance_m"],
            "drive_duration_s": best["drive_duration_s"],
        },
    }

    return {
        "origin": {"lon": a_lon, "lat": a_lat, "radius_m": radius_m},
        "best": {
            "hospital": best["hospital"],
            "route": route_feature,
            "straight_distance_m": float(best["hospital"]["dist_m"]),
            "drive_distance_m": best["drive_distance_m"],
            "drive_duration_s": best["drive_duration_s"],
        },
        "candidates": [
            {
                "hospital_id": x["hospital"]["id"],
                "name": x["hospital"]["name"],
                "straight_distance_m": float(x["hospital"]["dist_m"]),
                "drive_distance_m": x["drive_distance_m"],
                "drive_duration_s": x["drive_duration_s"],
            }
            for x in scored
        ],
    }
