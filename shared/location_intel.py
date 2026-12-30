"""Shared transit (역세권) & school/academy district (학군·초품아·학원가) intelligence module.

Combines:
1. Offline spatial indexes:
   - `shared/data/capital_subway_stations.json` (648 Capital Area subway/GTX stations)
   - `shared/data/seoul_schools.json` (~1,309 Seoul elementary/middle/high schools)
2. Seoul school district tier mapping (S / A / B / C)
3. Optional Kakao Local REST API enrichment (`KAKAO_REST_API_KEY`):
   - Missing coordinate geocoding (`address.json` / `keyword.json`)
   - Real-time academy density (`AC5`, 500m & 800m radius)
   - School verification (`SC4`)
4. Persistent MySQL cache (`property_location_cache`, 30-day TTL).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

import httpx

from shared.auction_utils import normalize_case_no, resolve_court_code
from shared.config import settings
from shared.db import get_connection, init_db
from shared.subway_stations import (
    STATION_AREA_RADIUS_M,
    SUPER_STATION_AREA_RADIUS_M,
    _load_stations,
    haversine_meters,
)
import shared.subway_stations as _subway_mod

_SCHOOLS_PATH = Path(__file__).resolve().parent / "data" / "seoul_schools.json"
_SCHOOL_GRID_STEP = 0.01
_SCHOOLS: List[Dict[str, Any]] = []
_SCHOOL_GRID: Dict[Tuple[int, int], List[int]] = {}
_SCHOOLS_LOADED = False

CACHE_TTL_DAYS = 30

GOLDEN_SUBWAY_LINES: Tuple[str, ...] = (
    "2호선",
    "3호선",
    "7호선",
    "9호선",
    "신분당선",
    "GTX",
)

# 서울 3대 학군·학원가 중심 좌표 (해당 자치구 일치 + 반경 내 S티어 판정)
S_TIER_ACADEMY_HUBS: Tuple[Tuple[str, str, float, float, int], ...] = (
    ("대치동 학원가", "강남구", 37.4995, 127.0605, 1600),
    ("목동 학원가", "양천구", 37.5295, 126.8750, 1600),
    ("중계 은행사거리 학원가", "노원구", 37.6510, 127.0770, 1500),
)

S_TIER_DONGS: Tuple[str, ...] = (
    "대치동",
    "목동",
    "중계동",
    "도곡동",
)

A_TIER_DONGS: Tuple[str, ...] = (
    "반포동",
    "잠원동",
    "서초동",
    "방배동",
    "압구정동",
    "청담동",
    "개포동",
    "일원동",
    "삼성동",
    "역삼동",
    "잠실동",
    "신천동",
    "방이동",
    "오륜동",
    "가락동",
    "광장동",
    "고덕동",
    "명일동",
    "상일동",
    "여의도동",
    "염리동",
    "대흥동",
    "공덕동",
    "용강동",
    "아현동",
    "흑석동",
    "길음동",
    "돈암동",
    "이촌동",
    "신정동",
)

B_TIER_DONGS: Tuple[str, ...] = (
    "상계동",
    "하계동",
    "공릉동",
    "창동",
    "등촌동",
    "가양동",
    "마곡동",
    "응암동",
    "녹번동",
    "진관동",
    "성수동",
    "옥수동",
    "금호동",
    "행당동",
    "상도동",
    "사당동",
    "당산동",
    "문래동",
    "신길동",
    "신도림동",
    "연희동",
    "남가좌동",
    "북가좌동",
    "미아동",
    "석관동",
    "황학동",
    "신대방동",
    "개봉동",
    "신월동",
)


@dataclass
class LocationIntel:
    """매물별 역세권 · 학군 · 초품아 · 학원가 통합 정보"""

    lat: Optional[float] = None
    lng: Optional[float] = None

    # 역세권
    station_name: str = ""
    station_lines: List[str] = field(default_factory=list)
    station_dist_m: Optional[int] = None
    station_walk_min: Optional[int] = None
    nearby_station_count: int = 0
    unique_nearby_lines: List[str] = field(default_factory=list)
    is_super_station_area: bool = False
    is_station_area: bool = False
    is_near_station_area: bool = False
    is_multi_line_station: bool = False
    has_golden_line: bool = False

    # 학군 · 초품아 · 학원가
    nearest_elem_name: str = ""
    nearest_elem_dist_m: Optional[int] = None
    nearest_middle_name: str = ""
    nearest_middle_dist_m: Optional[int] = None
    schools_800m_count: int = 0
    academy_500m_count: int = 0
    academy_800m_count: int = 0
    school_tier: str = "C"
    school_tier_label: str = "일반학군"
    is_chopuma: bool = False  # 초등학교 350m 이내
    source: str = "offline"

    @property
    def transit_summary(self) -> str:
        if not self.station_name or self.station_dist_m is None:
            return "역세권 미확인"
        lines_str = "·".join(self.station_lines[:2])
        if self.is_super_station_area:
            grade = "초역세권"
        elif self.is_station_area:
            grade = "역세권"
        elif self.is_near_station_area:
            grade = "준역세권"
        else:
            grade = f"도보{self.station_walk_min or 15}분"
        multi = "·더블" if self.is_multi_line_station else ""
        line_part = f"({lines_str}{multi})" if lines_str else ""
        return f"{self.station_name} {self.station_dist_m}m{line_part} [{grade}]"

    @property
    def school_summary(self) -> str:
        parts: List[str] = []
        if self.school_tier in ("S", "A", "B"):
            parts.append(f"{self.school_tier}학군({self.school_tier_label})")
        if self.nearest_elem_name and self.nearest_elem_dist_m is not None:
            short_elem = self.nearest_elem_name.replace("서울", "").replace("초등학교", "초")
            if self.is_chopuma:
                parts.append(f"초품아({short_elem} {self.nearest_elem_dist_m}m)")
            elif self.nearest_elem_dist_m <= 550:
                parts.append(f"{short_elem} {self.nearest_elem_dist_m}m")
        if self.academy_800m_count >= 100:
            parts.append(f"대형학원가({self.academy_800m_count}곳)")
        elif self.academy_800m_count >= 40:
            parts.append(f"학원가({self.academy_800m_count}곳)")
        elif self.academy_800m_count >= 15:
            parts.append(f"학원 {self.academy_800m_count}곳")
        return " · ".join(parts) if parts else "학군 정보 미확인"


def _load_schools() -> None:
    global _SCHOOLS, _SCHOOL_GRID, _SCHOOLS_LOADED
    if _SCHOOLS_LOADED:
        return
    if not _SCHOOLS_PATH.exists():
        _SCHOOLS = []
        _SCHOOL_GRID = {}
        _SCHOOLS_LOADED = True
        return
    with _SCHOOLS_PATH.open("r", encoding="utf-8") as fp:
        raw = json.load(fp)
    schools: List[Dict[str, Any]] = []
    grid: Dict[Tuple[int, int], List[int]] = {}
    for item in raw:
        lat = float(item["lat"])
        lng = float(item["lng"])
        idx = len(schools)
        schools.append(
            {
                "name": str(item["name"]).strip(),
                "kind": str(item["kind"]).strip(),
                "lat": lat,
                "lng": lng,
            }
        )
        cell = (int(math.floor(lat / _SCHOOL_GRID_STEP)), int(math.floor(lng / _SCHOOL_GRID_STEP)))
        grid.setdefault(cell, []).append(idx)
    _SCHOOLS = schools
    _SCHOOL_GRID = grid
    _SCHOOLS_LOADED = True


def get_loaded_school_count() -> int:
    _load_schools()
    return len(_SCHOOLS)


def analyze_station_proximity(
    lat: Optional[float],
    lng: Optional[float],
    max_radius_m: int = 1800,
) -> Dict[str, Any]:
    """가장 가까운 역 + 반경 700m 이내 복수 역/환승 노선 정보를 오프라인 계산합니다."""
    if lat is None or lng is None:
        return {}
    try:
        lat_f = float(lat)
        lng_f = float(lng)
    except (TypeError, ValueError):
        return {}
    if not (33.0 <= lat_f <= 39.5 and 124.0 <= lng_f <= 132.0):
        return {}

    _load_stations()
    stations = _subway_mod._STATIONS
    grid = _subway_mod._GRID_INDEX
    if not stations:
        return {}

    step = _subway_mod._GRID_STEP
    cell_lat = int(math.floor(lat_f / step))
    cell_lng = int(math.floor(lng_f / step))
    span = max(1, int(math.ceil(max_radius_m / 850.0)))

    hits: List[Tuple[float, Dict[str, Any]]] = []
    for dlat in range(-span, span + 1):
        for dlng in range(-span, span + 1):
            idxs = grid.get((cell_lat + dlat, cell_lng + dlng))
            if not idxs:
                continue
            for idx in idxs:
                st = stations[idx]
                dist = haversine_meters(lat_f, lng_f, st["lat"], st["lng"])
                if dist <= max_radius_m:
                    hits.append((dist, st))

    if not hits:
        return {}

    hits.sort(key=lambda x: x[0])
    best_dist, best_st = hits[0]
    best_dist_m = int(round(best_dist))
    disp_name = best_st["name"] if best_st["name"].endswith("역") else f"{best_st['name']}역"
    walk_min = max(1, int(math.ceil(best_dist_m / 67.0)))

    # 700m 이내 역/노선 집계 (서로 다른 노선 2개 이상이면 더블·트리플 역세권)
    near_700 = [(d, s) for d, s in hits if d <= 700.0]
    unique_lines: List[str] = []
    unique_station_names: set[str] = set()
    for _, s in near_700:
        unique_station_names.add(s["name"].rstrip("역"))
        for ln in s["lines"]:
            norm_ln = ln.strip()
            if norm_ln and norm_ln not in unique_lines:
                unique_lines.append(norm_ln)
    if not unique_lines:
        unique_lines = list(best_st["lines"])

    has_golden = any(
        any(g in ln for g in GOLDEN_SUBWAY_LINES)
        for ln in (unique_lines if near_700 else best_st["lines"])
    )
    is_multi = len(unique_lines) >= 2

    return {
        "station_name": disp_name,
        "station_lines": list(best_st["lines"]),
        "station_dist_m": best_dist_m,
        "station_walk_min": walk_min,
        "nearby_station_count": len(unique_station_names),
        "unique_nearby_lines": unique_lines,
        "is_super_station_area": best_dist_m <= SUPER_STATION_AREA_RADIUS_M,
        "is_station_area": best_dist_m <= STATION_AREA_RADIUS_M,
        "is_near_station_area": best_dist_m <= 800,
        "is_multi_line_station": is_multi and best_dist_m <= 700,
        "has_golden_line": has_golden and best_dist_m <= 800,
    }


def find_nearby_schools(
    lat: Optional[float],
    lng: Optional[float],
    max_radius_m: int = 1200,
) -> Dict[str, Any]:
    """로컬 서울 초·중·고 데이터셋에서 최인접 초등학교·중학교 및 반경 800m 학교 수를 계산합니다."""
    if lat is None or lng is None:
        return {}
    try:
        lat_f = float(lat)
        lng_f = float(lng)
    except (TypeError, ValueError):
        return {}

    _load_schools()
    if not _SCHOOLS:
        return {}

    cell_lat = int(math.floor(lat_f / _SCHOOL_GRID_STEP))
    cell_lng = int(math.floor(lng_f / _SCHOOL_GRID_STEP))
    span = max(1, int(math.ceil(max_radius_m / 850.0)))

    best_elem: Optional[Tuple[int, str]] = None
    best_mid: Optional[Tuple[int, str]] = None
    within_800 = 0

    for dlat in range(-span, span + 1):
        for dlng in range(-span, span + 1):
            idxs = _SCHOOL_GRID.get((cell_lat + dlat, cell_lng + dlng))
            if not idxs:
                continue
            for idx in idxs:
                sc = _SCHOOLS[idx]
                dist_m = int(round(haversine_meters(lat_f, lng_f, sc["lat"], sc["lng"])))
                if dist_m > max_radius_m:
                    continue
                if dist_m <= 800:
                    within_800 += 1
                if sc["kind"] == "초등학교":
                    if best_elem is None or dist_m < best_elem[0]:
                        best_elem = (dist_m, sc["name"])
                elif sc["kind"] == "중학교":
                    if best_mid is None or dist_m < best_mid[0]:
                        best_mid = (dist_m, sc["name"])

    return {
        "nearest_elem_name": best_elem[1] if best_elem else "",
        "nearest_elem_dist_m": best_elem[0] if best_elem else None,
        "nearest_middle_name": best_mid[1] if best_mid else "",
        "nearest_middle_dist_m": best_mid[0] if best_mid else None,
        "schools_800m_count": within_800,
    }


def classify_seoul_school_tier(
    address: str,
    lat: Optional[float] = None,
    lng: Optional[float] = None,
    academy_800m_count: int = 0,
) -> Tuple[str, str]:
    """주소(법정동) + 3대 학원가 중심 좌표 + 카카오 학원 밀집도로 학군 티어(S/A/B/C)를 판정합니다."""
    addr = (address or "").strip()

    # 1) 3대 학원가 중심 반경 내 좌표 체크 (해당 자치구 일치 필수 — 행정구 경계 오분류 방지)
    if lat is not None and lng is not None:
        try:
            lat_f, lng_f = float(lat), float(lng)
            for hub_name, req_gu, hlat, hlng, radius_m in S_TIER_ACADEMY_HUBS:
                if req_gu in addr and haversine_meters(lat_f, lng_f, hlat, hlng) <= radius_m:
                    return "S", hub_name.replace(" 학원가", "")
        except (TypeError, ValueError):
            pass

    # 2) 법정동 기반 학군 티어
    for dong in S_TIER_DONGS:
        if dong in addr:
            return "S", f"{dong.rstrip('동')} 학군"
    for dong in A_TIER_DONGS:
        if dong in addr:
            return "A", f"{dong.rstrip('동')} 선호학군"
    if academy_800m_count >= 120:
        return "A", "대형학원가권"
    for dong in B_TIER_DONGS:
        if dong in addr:
            return "B", f"{dong.rstrip('동')} 교육권"
    if academy_800m_count >= 50:
        return "B", "학원밀집권"
    return "C", "일반학군"


def build_offline_location_intel(
    address: str,
    lat: Optional[float],
    lng: Optional[float],
    *,
    academy_500m_count: int = 0,
    academy_800m_count: int = 0,
    source: str = "offline",
) -> LocationIntel:
    st = analyze_station_proximity(lat, lng)
    sc = find_nearby_schools(lat, lng)
    tier, tier_label = classify_seoul_school_tier(
        address, lat=lat, lng=lng, academy_800m_count=academy_800m_count
    )
    elem_dist = sc.get("nearest_elem_dist_m")
    return LocationIntel(
        lat=lat,
        lng=lng,
        station_name=st.get("station_name", ""),
        station_lines=st.get("station_lines", []),
        station_dist_m=st.get("station_dist_m"),
        station_walk_min=st.get("station_walk_min"),
        nearby_station_count=int(st.get("nearby_station_count", 0) or 0),
        unique_nearby_lines=st.get("unique_nearby_lines", []),
        is_super_station_area=bool(st.get("is_super_station_area", False)),
        is_station_area=bool(st.get("is_station_area", False)),
        is_near_station_area=bool(st.get("is_near_station_area", False)),
        is_multi_line_station=bool(st.get("is_multi_line_station", False)),
        has_golden_line=bool(st.get("has_golden_line", False)),
        nearest_elem_name=sc.get("nearest_elem_name", ""),
        nearest_elem_dist_m=elem_dist,
        nearest_middle_name=sc.get("nearest_middle_name", ""),
        nearest_middle_dist_m=sc.get("nearest_middle_dist_m"),
        schools_800m_count=int(sc.get("schools_800m_count", 0) or 0),
        academy_500m_count=int(academy_500m_count or 0),
        academy_800m_count=int(academy_800m_count or 0),
        school_tier=tier,
        school_tier_label=tier_label,
        is_chopuma=bool(elem_dist is not None and elem_dist <= 350),
        source=source,
    )


def _clean_geocode_query(address: str) -> str:
    s = (address or "").replace("\ue447", "샵").strip()
    s = re.sub(r"\([^)]*\)", " ", s)
    # Remove trailing dong/floor/unit (e.g., 101동 10층 1004호)
    s = re.sub(r"\s+제?\d+동.*$", "", s)
    s = re.sub(r"\s+제?\d+층.*$", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _geocode_via_kakao(client: httpx.Client, address: str) -> Tuple[Optional[float], Optional[float]]:
    query = _clean_geocode_query(address)
    if not query:
        return None, None
    try:
        r = client.get(
            "https://dapi.kakao.com/v2/local/search/address.json",
            params={"query": query},
        )
        if r.status_code == 200:
            docs = (r.json() or {}).get("documents") or []
            if docs:
                return round(float(docs[0]["y"]), 6), round(float(docs[0]["x"]), 6)
    except Exception:
        pass
    # Fallback to keyword search
    try:
        r2 = client.get(
            "https://dapi.kakao.com/v2/local/search/keyword.json",
            params={"query": query, "size": 1},
        )
        if r2.status_code == 200:
            docs2 = (r2.json() or {}).get("documents") or []
            if docs2:
                return round(float(docs2[0]["y"]), 6), round(float(docs2[0]["x"]), 6)
    except Exception:
        pass
    return None, None


def _fetch_kakao_academy_counts(
    client: httpx.Client,
    lat: float,
    lng: float,
) -> Tuple[int, int]:
    """카카오 로컬 API(AC5)로 반경 500m 및 800m 학원 수를 조회합니다."""
    counts = [0, 0]
    for idx, radius in enumerate((500, 800)):
        try:
            r = client.get(
                "https://dapi.kakao.com/v2/local/search/category.json",
                params={
                    "category_group_code": "AC5",
                    "x": f"{lng:.6f}",
                    "y": f"{lat:.6f}",
                    "radius": radius,
                    "size": 1,
                },
            )
            if r.status_code == 200:
                meta = (r.json() or {}).get("meta") or {}
                counts[idx] = int(meta.get("total_count") or 0)
        except Exception:
            pass
    return counts[0], counts[1]


def _row_to_location_intel(row: Dict[str, Any], address: str = "") -> LocationIntel:
    lat = float(row["lat"]) if row.get("lat") is not None else None
    lng = float(row["lng"]) if row.get("lng") is not None else None
    ac500 = int(row.get("academy_500m_count") or 0)
    ac800 = int(row.get("academy_800m_count") or 0)
    # Recompute rich station & school tier flags cheaply from offline indexes using cached lat/lng + academy counts
    intel = build_offline_location_intel(
        address=address,
        lat=lat,
        lng=lng,
        academy_500m_count=ac500,
        academy_800m_count=ac800,
        source=str(row.get("source") or "cache"),
    )
    if row.get("nearest_elem_name") and not intel.nearest_elem_name:
        intel.nearest_elem_name = str(row["nearest_elem_name"])
        intel.nearest_elem_dist_m = row.get("nearest_elem_dist_m")
        intel.is_chopuma = bool(
            intel.nearest_elem_dist_m is not None and int(intel.nearest_elem_dist_m) <= 350
        )
    return intel


def load_location_intel_cache() -> Dict[Tuple[str, str, int], Dict[str, Any]]:
    """property_location_cache 전체 행을 (court_code, case_no, item_no) 키로 로드합니다."""
    init_db()
    out: Dict[Tuple[str, str, int], Dict[str, Any]] = {}
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM property_location_cache")
            for row in cur.fetchall():
                key = (
                    str(row.get("court_code") or "000210"),
                    normalize_case_no(str(row.get("case_no") or "")),
                    int(row.get("item_no") or 1),
                )
                out[key] = row
    return out


def _upsert_location_cache_row(
    court_code: str,
    case_no: str,
    item_no: int,
    intel: LocationIntel,
    *,
    backfill_property_coords: bool = True,
) -> None:
    init_db()
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO property_location_cache (
                    court_code, case_no, item_no, lat, lng,
                    nearest_elem_name, nearest_elem_dist_m,
                    nearest_middle_name, nearest_middle_dist_m,
                    schools_800m_count, academy_500m_count, academy_800m_count,
                    school_tier, school_tier_label,
                    station_name, station_lines_json, station_dist_m,
                    station_walk_min, nearby_station_count, source, updated_at
                ) VALUES (
                    %s, %s, %s, %s, %s,
                    %s, %s,
                    %s, %s,
                    %s, %s, %s,
                    %s, %s,
                    %s, %s, %s,
                    %s, %s, %s, %s
                )
                ON DUPLICATE KEY UPDATE
                    lat = VALUES(lat),
                    lng = VALUES(lng),
                    nearest_elem_name = VALUES(nearest_elem_name),
                    nearest_elem_dist_m = VALUES(nearest_elem_dist_m),
                    nearest_middle_name = VALUES(nearest_middle_name),
                    nearest_middle_dist_m = VALUES(nearest_middle_dist_m),
                    schools_800m_count = VALUES(schools_800m_count),
                    academy_500m_count = VALUES(academy_500m_count),
                    academy_800m_count = VALUES(academy_800m_count),
                    school_tier = VALUES(school_tier),
                    school_tier_label = VALUES(school_tier_label),
                    station_name = VALUES(station_name),
                    station_lines_json = VALUES(station_lines_json),
                    station_dist_m = VALUES(station_dist_m),
                    station_walk_min = VALUES(station_walk_min),
                    nearby_station_count = VALUES(nearby_station_count),
                    source = VALUES(source),
                    updated_at = VALUES(updated_at)
                """,
                (
                    court_code,
                    case_no,
                    int(item_no),
                    intel.lat,
                    intel.lng,
                    intel.nearest_elem_name,
                    intel.nearest_elem_dist_m,
                    intel.nearest_middle_name,
                    intel.nearest_middle_dist_m,
                    intel.schools_800m_count,
                    intel.academy_500m_count,
                    intel.academy_800m_count,
                    intel.school_tier,
                    intel.school_tier_label,
                    intel.station_name,
                    json.dumps(intel.station_lines, ensure_ascii=False),
                    intel.station_dist_m,
                    intel.station_walk_min,
                    intel.nearby_station_count,
                    intel.source,
                    now_str,
                ),
            )
            if backfill_property_coords and intel.lat is not None and intel.lng is not None:
                cur.execute(
                    """
                    UPDATE auction_properties
                    SET lat = COALESCE(lat, %s), lng = COALESCE(lng, %s)
                    WHERE case_no = %s AND item_no = %s AND (lat IS NULL OR lng IS NULL)
                    """,
                    (intel.lat, intel.lng, case_no, int(item_no)),
                )
        conn.commit()


def _is_cache_fresh(updated_at: str, ttl_days: int = CACHE_TTL_DAYS) -> bool:
    if not updated_at:
        return False
    try:
        dt = datetime.fromisoformat(updated_at.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - dt) <= timedelta(days=ttl_days)
    except Exception:
        return False


def resolve_location_intel_map(
    properties: Sequence[Any],
    *,
    coords_map: Optional[Dict[Tuple[str, str, int], Tuple[Optional[float], Optional[float]]]] = None,
    enable_kakao: bool = True,
    max_live_enrich: int = 30,
) -> Dict[Tuple[str, str, int], LocationIntel]:
    """
    주어진 매물 목록에 대해 (court_code, case_no, item_no) -> LocationIntel 맵을 반환합니다.
    - MySQL `property_location_cache`를 우선 조회하여 반복 API 호출을 방지합니다.
    - 캐시 미스 매물은 오프라인 역세권/학교 인덱스를 즉시 적용하고,
      `enable_kakao=True` & `KAKAO_REST_API_KEY` 설정 시 누락 좌표 지오코딩 + 학원가 밀집도(AC5)를 조회해 DB 캐시에 저장합니다.
    """
    cache_rows: Dict[Tuple[str, str, int], Dict[str, Any]] = {}
    fallback_cache: Dict[Tuple[str, int], Dict[str, Any]] = {}
    try:
        cache_rows = load_location_intel_cache()
        for (_, cn, ino), row in cache_rows.items():
            fallback_cache[(cn, ino)] = row
    except Exception:
        cache_rows = {}

    fallback_coords: Dict[Tuple[str, int], Tuple[Optional[float], Optional[float]]] = {}
    if coords_map:
        for (_, cn, ino), val in coords_map.items():
            if val[0] is not None and val[1] is not None:
                fallback_coords[(normalize_case_no(cn), int(ino))] = val

    kakao_key = settings.KAKAO_REST_API_KEY if enable_kakao else ""
    result: Dict[Tuple[str, str, int], LocationIntel] = {}
    to_enrich: List[Tuple[Tuple[str, str, int], Any, Optional[float], Optional[float]]] = []

    for p in properties:
        cc = resolve_court_code(getattr(p, "court_name", "") or getattr(p, "court_code", "") or "")
        cn = normalize_case_no(getattr(p, "case_no", ""))
        ino = int(getattr(p, "item_no", 1) or 1)
        addr = getattr(p, "address", "") or ""
        key = (cc, cn, ino)

        cached = cache_rows.get(key) or fallback_cache.get((cn, ino))
        if cached and _is_cache_fresh(str(cached.get("updated_at") or "")):
            # If Kakao key is now available and cached row was offline-only without academy data, refresh it
            if not (kakao_key and str(cached.get("source") or "") == "offline"):
                result[key] = _row_to_location_intel(cached, address=addr)
                continue

        lat = lng = None
        if coords_map:
            lat, lng = coords_map.get(key, (None, None))
            if lat is None:
                lat, lng = fallback_coords.get((cn, ino), (None, None))

        if kakao_key and len(to_enrich) < max_live_enrich:
            to_enrich.append((key, p, lat, lng))
        else:
            result[key] = build_offline_location_intel(addr, lat, lng, source="offline")

    if to_enrich and kakao_key:
        headers = {"Authorization": f"KakaoAK {kakao_key}"}
        with httpx.Client(timeout=10.0, headers=headers) as client:
            for key, p, lat, lng in to_enrich:
                cc, cn, ino = key
                addr = getattr(p, "address", "") or ""
                if lat is None or lng is None:
                    lat, lng = _geocode_via_kakao(client, addr)
                ac500 = ac800 = 0
                if lat is not None and lng is not None:
                    ac500, ac800 = _fetch_kakao_academy_counts(client, lat, lng)
                intel = build_offline_location_intel(
                    addr,
                    lat,
                    lng,
                    academy_500m_count=ac500,
                    academy_800m_count=ac800,
                    source="kakao",
                )
                result[key] = intel
                try:
                    _upsert_location_cache_row(cc, cn, ino, intel, backfill_property_coords=True)
                except Exception:
                    pass

    return result
