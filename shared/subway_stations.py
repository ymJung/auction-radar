from __future__ import annotations

import json
import math
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

STATION_AREA_RADIUS_M = 500
SUPER_STATION_AREA_RADIUS_M = 300
DEFAULT_SEARCH_RADIUS_M = 1500

_EARTH_RADIUS_M = 6_371_000.0
_GRID_STEP = 0.01  # 약 1.1km(위도) × 0.9km(경도) 격자
_DATA_PATH = Path(__file__).resolve().parent / "data" / "capital_subway_stations.json"

_STATIONS: List[Dict[str, Any]] = []
_GRID_INDEX: Dict[Tuple[int, int], List[int]] = {}
_LOADED = False


def _load_stations() -> None:
    global _STATIONS, _GRID_INDEX, _LOADED
    if _LOADED:
        return
    if not _DATA_PATH.exists():
        _STATIONS = []
        _GRID_INDEX = {}
        _LOADED = True
        return
    with _DATA_PATH.open("r", encoding="utf-8") as fp:
        raw = json.load(fp)
    stations: List[Dict[str, Any]] = []
    grid: Dict[Tuple[int, int], List[int]] = {}
    for item in raw:
        lat = float(item["lat"])
        lng = float(item["lng"])
        name = str(item["name"]).strip()
        lines = [str(x).strip() for x in (item.get("lines") or []) if str(x).strip()]
        idx = len(stations)
        stations.append({"name": name, "lines": lines, "lat": lat, "lng": lng})
        cell = (int(math.floor(lat / _GRID_STEP)), int(math.floor(lng / _GRID_STEP)))
        grid.setdefault(cell, []).append(idx)
    _STATIONS = stations
    _GRID_INDEX = grid
    _LOADED = True


def haversine_meters(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """두 WGS84 위경도 좌표 간 직선거리(m)를 하버사인 공식으로 계산합니다."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlmb = math.radians(lng2 - lng1)
    a = math.sin(dphi / 2.0) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlmb / 2.0) ** 2
    return 2.0 * _EARTH_RADIUS_M * math.asin(min(1.0, math.sqrt(a)))


def _format_station_display_name(raw_name: str) -> str:
    s = (raw_name or "").strip()
    if not s:
        return ""
    return s if s.endswith("역") else f"{s}역"


@lru_cache(maxsize=8192)
def _lookup_nearest_cached(
    lat_q: float,
    lng_q: float,
    max_radius_m: int,
) -> Optional[Tuple[str, Tuple[str, ...], int]]:
    _load_stations()
    if not _STATIONS:
        return None
    cell_lat = int(math.floor(lat_q / _GRID_STEP))
    cell_lng = int(math.floor(lng_q / _GRID_STEP))
    # max_radius_m에 맞춰 검색할 격자 반경 결정 (기본 1500m → ±2셀)
    span = max(1, int(math.ceil((max_radius_m / 850.0))))

    best_dist = float("inf")
    best_station: Optional[Dict[str, Any]] = None
    for dlat in range(-span, span + 1):
        for dlng in range(-span, span + 1):
            idxs = _GRID_INDEX.get((cell_lat + dlat, cell_lng + dlng))
            if not idxs:
                continue
            for idx in idxs:
                st = _STATIONS[idx]
                dist = haversine_meters(lat_q, lng_q, st["lat"], st["lng"])
                if dist < best_dist:
                    best_dist = dist
                    best_station = st

    if best_station is None or best_dist > max_radius_m:
        return None
    return (
        best_station["name"],
        tuple(best_station["lines"]),
        int(round(best_dist)),
    )


def find_nearest_subway_station(
    lat: Optional[float],
    lng: Optional[float],
    max_radius_m: int = DEFAULT_SEARCH_RADIUS_M,
) -> Optional[Dict[str, Any]]:
    """
    주어진 위경도에서 가장 가까운 수도권 전철·지하철·GTX 역 정보를 반환합니다.
    - 격자 인덱스 + LRU 캐시를 사용하여 1,300건 전체 조회도 수 ms 이내에 처리합니다.
    - 500m 이내이면 `is_station_area=True`, 300m 이내이면 `is_super_station_area=True`.
    """
    if lat is None or lng is None:
        return None
    try:
        lat_f = round(float(lat), 5)
        lng_f = round(float(lng), 5)
    except (TypeError, ValueError):
        return None
    if not (33.0 <= lat_f <= 39.5 and 124.0 <= lng_f <= 132.0):
        return None

    hit = _lookup_nearest_cached(lat_f, lng_f, int(max_radius_m))
    if hit is None:
        return None

    raw_name, lines_tuple, dist_m = hit
    disp_name = _format_station_display_name(raw_name)
    lines_list = list(lines_tuple)
    line_summary = "·".join(lines_list[:2]) + (f"+{len(lines_list) - 2}" if len(lines_list) > 2 else "")
    # 도보 평균 4km/h(약 67m/분) 기준 보수적 도보 시간(분)
    walk_min = max(1, int(math.ceil(dist_m / 67.0)))
    is_station_area = dist_m <= STATION_AREA_RADIUS_M
    is_super = dist_m <= SUPER_STATION_AREA_RADIUS_M
    badge = f"🚇 {disp_name} {dist_m}m (도보 {walk_min}분)"
    return {
        "station_name": disp_name,
        "station_lines": lines_list,
        "station_line_summary": line_summary,
        "station_distance_m": dist_m,
        "station_walk_min": walk_min,
        "is_station_area": is_station_area,
        "is_super_station_area": is_super,
        "station_badge": badge,
    }


def get_loaded_station_count() -> int:
    _load_stations()
    return len(_STATIONS)
