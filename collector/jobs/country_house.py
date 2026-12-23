"""
서울·경기 전원주택/단독주택 경매 전용 수집 파이프라인
- 출처: 대한민국 법원경매정보 공식 WebSquare JSON 엔드포인트 (COURTAUCTION_BASE_URL 환경변수)
- 대상: 서울특별시(11), 경기도(41) — 용도코드 20000 / 20100 / 20101 (단독주택)
- 주의: 텔레그램 자동전송 파이프라인과 완전히 분리되어 `country_house_auctions` 테이블에만 적재합니다.
"""

from __future__ import annotations

import base64
from collections import defaultdict
from datetime import datetime
import math
import re
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

import httpx

from shared.config import settings
from shared.models import CountryHouseAuction, compute_country_house_age_info

BASE_URL = settings.COURTAUCTION_BASE_URL
WARMUP_URL = f"{BASE_URL}/pgj/index.on?w2xPath=/pgj/ui/pgj100/PGJ151F00.xml" if BASE_URL else ""
SEARCH_URL = f"{BASE_URL}/pgj/pgjsearch/searchControllerMain.on" if BASE_URL else ""
DETAIL_URL = f"{BASE_URL}/pgj/pgj15B/selectAuctnCsSrchRslt.on" if BASE_URL else ""

DEFAULT_PAGE_SIZE = 40  # 법원경매 서버 허용 값 (10, 20, 40)

TARGET_SIDO_CODES: Tuple[Tuple[str, str], ...] = (
    ("11", "서울특별시"),
    ("41", "경기도"),
)

# 경기 대표 전원주택 밀집 시군구
GYEONGGI_COUNTRY_SIGUNGU = {
    "양평군", "가평군", "여주시", "이천시", "광주시", "용인시", "남양주시",
    "포천시", "연천군", "파주시", "김포시", "안성시", "화성시", "평택시",
    "양주시", "동두천시", "의왕시", "과천시", "하남시", "고양시", "안산시",
    "시흥시", "오산시",
}

# 서울 외곽 전원형 단독주택 대표 동
SEOUL_COUNTRY_DONGS = {
    "평창동", "부암동", "구기동", "신영동", "홍지동",
    "성북동", "정릉동",
    "세곡동", "자곡동", "율현동",
    "내곡동", "신원동", "염곡동", "원지동",
    "진관동", "우이동", "도봉동", "수유동",
    "상일동", "고덕동", "암사동",
}

STRUCTURE_PATTERNS: Tuple[Tuple[str, str], ...] = (
    (r"철골철근콘크리트", "철골철근콘크리트조"),
    (r"철근콘크리트", "철근콘크리트조"),
    (r"프리캐스트콘크리트", "프리캐스트콘크리트조"),
    (r"일반목구조|일반목조", "일반목구조"),
    (r"경량목구조|경량목조", "경량목구조"),
    (r"통나무", "통나무조"),
    (r"목구조|목조", "목조"),
    (r"경량철골", "경량철골조"),
    (r"일반철골|철골조|철골구조|스틸하우스", "철골조"),
    (r"시멘트벽돌", "시멘트벽돌조"),
    (r"벽돌구조|벽돌조|적벽돌|연와조|연와구조|조적조|조적구조", "벽돌/조적조"),
    (r"시멘트블록|시멘트블럭|블록조|블럭조|ALC", "블록조"),
    (r"조립식판넬|샌드위치판넬|판넬조|강파이프", "조립식/판넬조"),
    (r"석조|돌조", "석조"),
)

ROOF_PATTERNS: Tuple[Tuple[str, str], ...] = (
    (r"아스팔트슁글|슁글지붕", "아스팔트슁글"),
    (r"징크", "징크지붕"),
    (r"기와지붕|기와", "기와지붕"),
    (r"경사지붕", "경사지붕"),
    (r"평슬래브|평스라브|슬래브지붕|스라브지붕|슬라브지붕|슬래브|스라브", "슬래브지붕"),
    (r"강판지붕|칼라강판|강판", "강판지붕"),
    (r"판넬지붕|샌드위치판넬", "판넬지붕"),
    (r"스레트|슬레이트", "슬레이트지붕"),
    (r"함석", "함석지붕"),
)

LAND_JIMOK_KEYWORDS = {
    "대", "전", "답", "과수원", "목장용지", "임야", "광천지", "염전",
    "공장용지", "학교용지", "주차장", "주유소용지", "창고용지", "도로",
    "철도용지", "제방", "하천", "구거", "유지", "양어장", "수도용지",
    "공원", "체육용지", "유원지", "종교용지", "사적지", "묘지", "잡종지",
}


def _build_headers(referer: str = WARMUP_URL) -> Dict[str, str]:
    return {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
        "Content-Type": "application/json; charset=UTF-8",
        "X-Requested-With": "XMLHttpRequest",
        "Origin": BASE_URL,
        "Referer": referer,
        "SC-Userid": "NONMBER",
    }


def _safe_int(val: Any, default: int = 0) -> int:
    if val is None:
        return default
    if isinstance(val, (int, float)):
        return int(val)
    cleaned = re.sub(r"[^\d\-]", "", str(val))
    try:
        return int(cleaned) if cleaned and cleaned != "-" else default
    except ValueError:
        return default


def _format_ymd(raw: Any) -> str:
    s = re.sub(r"\D", "", str(raw or ""))
    if len(s) >= 8:
        return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    return str(raw or "").strip()


def _parse_first_area_m2(text: str) -> float:
    """단일 토지 행의 면적(㎡)을 파싱합니다. 지분 표기('100㎡ 중 50㎡')가 있으면 앞의 전체 면적 대신 '중' 뒤 지분면적을 우선합니다."""
    if not text:
        return 0.0
    m_share = re.search(r"중\s*([\d,]+(?:\.\d+)?)\s*㎡", text)
    if m_share:
        try:
            return float(m_share.group(1).replace(",", ""))
        except ValueError:
            pass
    m = re.search(r"([\d,]+(?:\.\d+)?)\s*㎡", text)
    if m:
        try:
            return float(m.group(1).replace(",", ""))
        except ValueError:
            pass
    return 0.0


def parse_building_text(text: str) -> Tuple[float, str, str, str]:
    """
    법원경매 건물 내역 문자열(pjbBuldList / areaList)에서
    (연면적 합계 ㎡, 주구조, 지붕형태, 층수요약)을 추출합니다.
    """
    if not text:
        return 0.0, "", "", ""

    structure = ""
    for pat, label in STRUCTURE_PATTERNS:
        if re.search(pat, text):
            structure = label
            break

    roof = ""
    for pat, label in ROOF_PATTERNS:
        if re.search(pat, text):
            roof = label
            break

    # 층수 추출
    above_floors = 0
    has_basement = False
    has_rooftop = False
    if re.search(r"단층|1층건|단층주택", text):
        above_floors = max(above_floors, 1)
    m_abv = re.findall(r"(?:지상\s*)?(\d+)\s*층(?:\s*(?:주택|단독|건|건물|근린|다가구))?", text)
    for num_s in m_abv:
        n = int(num_s)
        if 1 <= n <= 10:
            above_floors = max(above_floors, n)
    if re.search(r"지하|지층|지1층|지\d+층", text):
        has_basement = True
    if re.search(r"옥탑", text):
        has_rooftop = True

    floors_parts: List[str] = []
    if above_floors == 1 and not has_basement:
        floors_parts.append("단층(1층)")
    elif above_floors >= 1:
        floors_parts.append(f"지상 {above_floors}층")
    if has_basement:
        floors_parts.append("지하 1층")
    if has_rooftop:
        floors_parts.append("옥탑")
    floors_info = " / ".join(floors_parts)

    # 면적 합산 (제시외, 부속이 아닌 본 건물 기준; '연면적'이나 '계' 행이 있으면 중복 합산 방지)
    total_area = 0.0
    lines = [ln.strip() for ln in re.split(r"[\r\n]+", text) if ln.strip()]
    for ln in lines:
        if any(skip in ln for skip in ("제시외", "소계", "합계", "연면적")):
            continue
        # '100㎡ 중 50㎡' 같은 지분 면적 표기 처리
        m_share = re.findall(r"중\s*([\d,]+(?:\.\d+)?)\s*㎡", ln)
        if m_share:
            total_area += sum(float(x.replace(",", "")) for x in m_share)
            continue
        # '1층 52.92㎡', '105.12㎡' 등
        nums = re.findall(r"([\d,]+(?:\.\d+)?)\s*㎡", ln)
        if nums:
            total_area += sum(float(x.replace(",", "")) for x in nums)

    return round(total_area, 2), structure, roof, floors_info


def classify_house_category(
    sido: str,
    sigungu: str,
    dong_myeon: str,
    jibun_address: str,
    usage_name: str,
    land_area_m2: float,
    residential_land_m2: float,
    land_breakdown: str,
    location_summary: str = "",
    remarks: str = "",
) -> str:
    """서울·경기 단독주택 경매 물건을 전원주택 / 타운하우스 / 농가·기타주택 / 단독주택으로 분류합니다."""
    combined = " ".join([jibun_address, usage_name, location_summary, remarks])

    if any(kw in combined for kw in ("타운하우스", "테라스하우스", "단지형 전원", "빌리지")):
        return "타운하우스"

    if any(kw in location_summary for kw in ("전원주택", "전원마을", "별장", "휴양")):
        return "전원주택"

    if any(kw in combined for kw in ("농가주택", "폐가", "공가", "축사", "돈사", "계사")):
        return "농가·기타주택"

    is_dagagu = "다가구" in usage_name and "단독주택다가구" not in usage_name
    is_rural_addr = bool(re.search(r"(?:읍|면)\s+\S*리\b", jibun_address)) or dong_myeon.endswith(("읍", "면", "리"))
    sigu_root = (sigungu or "").split()[0] if sigungu else ""

    if "경기" in sido and not is_dagagu:
        if is_rural_addr:
            if land_area_m2 >= 120 or residential_land_m2 >= 100 or "전원" in combined:
                return "전원주택"
            return "농가·기타주택"
        if sigu_root in GYEONGGI_COUNTRY_SIGUNGU and (land_area_m2 >= 250 or residential_land_m2 >= 200):
            # 전/답/임야가 대지보다 5배 이상 크면 농가·기타주택으로
            if residential_land_m2 > 0 and land_area_m2 > residential_land_m2 * 6 and usage_name == "기타":
                return "농가·기타주택"
            return "전원주택"

    if "서울" in sido and not is_dagagu:
        if any(d in jibun_address or d == dong_myeon for d in SEOUL_COUNTRY_DONGS):
            if land_area_m2 >= 180 or residential_land_m2 >= 180 or "전원" in location_summary:
                return "전원주택"

    if usage_name == "기타" and is_rural_addr:
        return "농가·기타주택"

    return "단독주택"


def _detect_share_auction(rows: List[dict], remarks: str) -> bool:
    """도로 지분만 공유하는 정상 전원주택의 오탐을 피하면서 실제 본건 지분매각 여부를 판별합니다."""
    from collector.sources.parsers import CourtAuctionParser

    if remarks:
        remark_info = CourtAuctionParser.analyze_share_sale(text=remarks)
        if remark_info["is_share_sale"]:
            return True
    for r in rows:
        lcls = str(r.get("lclsUtilCd") or "")
        jimok = str(r.get("jimokList") or "").strip()
        maejibun = str(r.get("maejibun") or "").strip()
        area_txt = str(r.get("areaList") or "")
        # 도로/구거/하천/잡종지의 소수 지분은 전원주택 진입도로 공유지분이므로 제외
        if jimok in ("도로", "구거", "하천", "제방"):
            continue
        if maejibun and ("중" in maejibun or "/" in maejibun or "지분" in maejibun or "분의" in maejibun):
            return True
        if (lcls == "20000" or jimok == "대") and re.search(r"지분|\/\s*\d+|\d+\s*분의\s*\d+", area_txt):
            # 정상 대지권/대지지분 표현은 오탐 방지
            if not re.search(r"대지권?\s*지분|대지권\s*비율|토지\s*지분\s*비율", area_txt):
                return True
    return False


def _build_road_address(row: dict) -> str:
    parts = [
        str(row.get("rd1Nm") or "").strip(),
        str(row.get("rd2Nm") or "").strip(),
        str(row.get("rdEubMyun") or "").strip(),
        str(row.get("rdNm") or "").strip(),
        str(row.get("buldNo") or "").strip(),
    ]
    addr = " ".join(p for p in parts if p)
    return re.sub(r"\s+", " ", addr).strip()


def _extract_approval_date_from_texts(texts: List[str]) -> Tuple[Optional[str], Optional[int]]:
    """감정평가요항표 텍스트 목록에서 사용승인일/준공연도를 추출합니다."""
    joined = "\n".join(texts)
    # 1) YYYY.MM.DD 사용승인 / 사용승인일: YYYY.MM.DD
    patterns = [
        r"(?:사용승인|준공)(?:일|일자)?\s*[:：]?\s*(\d{4})[.\-/년]\s*(\d{1,2})[.\-/월]\s*(\d{1,2})",
        r"(\d{4})[.\-/년]\s*(\d{1,2})[.\-/월]\s*(\d{1,2})일?\s*(?:경\s*)?(?:사용승인|준공|신축)",
    ]
    for pat in patterns:
        m = re.search(pat, joined)
        if m:
            y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
            if 1940 <= y <= 2027 and 1 <= mo <= 12 and 1 <= d <= 31:
                return f"{y:04d}-{mo:02d}-{d:02d}", y

    # 2) 연도만 있는 경우 (예: 2018년 사용승인, 2018.05. 준공)
    year_pats = [
        r"(?:사용승인|준공)(?:일|일자|연도)?\s*[:：]?\s*(\d{4})[.\-/년]",
        r"(\d{4})년\s*(?:\d{1,2}월\s*)?(?:경\s*)?(?:사용승인|준공|신축)",
    ]
    for pat in year_pats:
        m = re.search(pat, joined)
        if m:
            y = int(m.group(1))
            if 1940 <= y <= 2027:
                return None, y
    return None, None


def _extract_year_from_registry_no(bld_list_all: Any) -> Optional[int]:
    """
    건물 등기부 고유번호(rletCarUnqNo, 14자리: 등기소4 + 접수연도4 + 일련번호6)에서
    보존등기/전산화 연도를 추정합니다.
    """
    years: List[int] = []
    if not isinstance(bld_list_all, list):
        return None
    for entry in bld_list_all:
        sub_list = entry if isinstance(entry, list) else [entry]
        for item in sub_list:
            if not isinstance(item, dict):
                continue
            unq = re.sub(r"\D", "", str(item.get("rletCarUnqNo") or ""))
            if len(unq) == 14:
                y = int(unq[4:8])
                if 1960 <= y <= 2027:
                    years.append(y)
    return max(years) if years else None


def _save_thumbnail_from_pics(
    pics: Any,
    court_code: str,
    sa_no: str,
    item_no: int,
) -> str:
    """법원경매 상세 사진 목록(csPicLst) 중 대표 외관 사진 1장을 디스크에 저장하고 파일명을 반환합니다."""
    if not isinstance(pics, list) or not pics:
        return ""
    # 000241(전경도/외관사진) 우선
    ordered = sorted(
        [p for p in pics if isinstance(p, dict) and p.get("picFile")],
        key=lambda p: (0 if str(p.get("cortAuctnPicDvsCd")) == "000241" else 1, str(p.get("cortAuctnPicSeq") or "9")),
    )
    if not ordered:
        return ""
    raw_b64 = str(ordered[0].get("picFile") or "").strip()
    if not raw_b64 or len(raw_b64) > 1_200_000:
        # 1.2MB 초과는 너무 커서 건너뜀 (다른 더 작은 사진 탐색)
        smaller = [p for p in ordered if 100 < len(str(p.get("picFile") or "")) <= 1_200_000]
        if not smaller:
            return ""
        raw_b64 = str(smaller[0]["picFile"]).strip()

    try:
        img_bytes = base64.b64decode(raw_b64)
        if len(img_bytes) < 500:
            return ""
        settings.COUNTRY_HOUSE_THUMBS_DIR.mkdir(parents=True, exist_ok=True)
        fname = f"{court_code}_{sa_no}_{item_no}.jpg"
        fpath = settings.COUNTRY_HOUSE_THUMBS_DIR / fname
        fpath.write_bytes(img_bytes)
        return fname
    except Exception:
        return ""


def fetch_country_house_list(
    client: httpx.Client,
    sido_codes: Tuple[Tuple[str, str], ...] = TARGET_SIDO_CODES,
    max_pages_per_sido: int = 30,
    delay_sec: float = 1.2,
    progress_cb: Optional[Callable[[str], None]] = None,
) -> Tuple[List[CountryHouseAuction], Dict[str, Any]]:
    """
    법원경매정보 공식 API에서 서울·경기 단독주택(20000/20100/20101) 진행중 목록 전체를
    페이지네이션 수집하고, 동일 물건(boCd, saNo, maemulSer)의 토지·건물 목록을 병합하여 반환합니다.
    """
    grouped_rows: Dict[Tuple[str, str, int], Dict[str, dict]] = defaultdict(dict)
    stats: Dict[str, Any] = {
        "regions": {},
        "total_raw_rows": 0,
        "ip_blocked": False,
        "errors": [],
    }

    if not BASE_URL:
        stats["errors"].append("COURTAUCTION_BASE_URL is not configured in .env")
        return [], stats

    # 세션 워밍업
    try:
        client.get(WARMUP_URL, headers=_build_headers())
        time.sleep(max(1.0, delay_sec))
    except Exception as exc:
        stats["errors"].append(f"warmup_failed: {exc}")

    for sd_cd, sd_name in sido_codes:
        page_no = 1
        total_cnt = None
        fetched_rows = 0
        region_groups = set()

        while page_no <= max_pages_per_sido:
            payload = {
                "dma_pageInfo": {
                    "pageNo": page_no,
                    "pageSize": DEFAULT_PAGE_SIZE,
                    "bfPageNo": "" if page_no == 1 else str(page_no - 1),
                    "startRowNo": str((page_no - 1) * DEFAULT_PAGE_SIZE + 1),
                    "totalCnt": "" if total_cnt is None else str(total_cnt),
                    "totalYn": "Y" if page_no == 1 else "N",
                    "groupTotalCount": "",
                },
                "dma_srchGdsDtlSrchInfo": {
                    "bidDvsCd": "000331",  # 기일입찰
                    "mvprpRletDvsCd": "00031R",  # 부동산
                    "cortAuctnSrchCondCd": "0004602",  # 소재지(지번)
                    "rprsAdongSdCd": sd_cd,
                    "rprsAdongSggCd": "",
                    "rprsAdongEmdCd": "",
                    "lclDspslGdsLstUsgCd": "20000",  # 건물
                    "mclDspslGdsLstUsgCd": "20100",  # 주거용건물
                    "sclDspslGdsLstUsgCd": "20101",  # 단독주택
                    "notifyLoc": "off",
                    "pgmId": "PGJ151F01",
                    "cortStDvs": "2",
                    "statNum": 1,
                },
            }

            try:
                resp = client.post(
                    SEARCH_URL,
                    json=payload,
                    headers=_build_headers(f"{BASE_URL}/pgj/index.on?w2xPath=/pgj/ui/pgj100/PGJ151M01.xml"),
                )
            except Exception as exc:
                stats["errors"].append(f"{sd_name} p{page_no} request_error: {exc}")
                break

            if resp.status_code != 200:
                stats["errors"].append(f"{sd_name} p{page_no} http_{resp.status_code}")
                if resp.status_code in (403, 429):
                    stats["ip_blocked"] = True
                break

            try:
                body = resp.json()
            except Exception as exc:
                stats["errors"].append(f"{sd_name} p{page_no} json_error: {exc}")
                break

            data = body.get("data") or {}
            if data.get("ipcheck") is False:
                stats["ip_blocked"] = True
                stats["errors"].append(f"{sd_name} p{page_no} ipcheck=False (rate limited)")
                break

            if total_cnt is None:
                page_info = data.get("dma_pageInfo") or {}
                total_cnt = _safe_int(page_info.get("totalCnt"), 0)

            rows = data.get("dlt_srchResult") or []
            if not rows:
                break

            for row in rows:
                bo_cd = str(row.get("boCd") or "").strip()
                sa_no = str(row.get("saNo") or "").strip()
                item_no = _safe_int(row.get("maemulSer"), 1)
                mok_ser = str(row.get("mokmulSer") or f"r{len(grouped_rows[(bo_cd, sa_no, item_no)])}")
                if not bo_cd or not sa_no:
                    continue
                grouped_rows[(bo_cd, sa_no, item_no)][mok_ser] = row
                region_groups.add((bo_cd, sa_no, item_no))

            fetched_rows += len(rows)
            if progress_cb:
                progress_cb(f"[{sd_name}] {page_no}페이지 수집 ({fetched_rows}/{total_cnt}행, 물건 {len(region_groups)}건)")

            if total_cnt and fetched_rows >= total_cnt:
                break
            if len(rows) < DEFAULT_PAGE_SIZE:
                break

            page_no += 1
            time.sleep(delay_sec)

        stats["regions"][sd_name] = {
            "total_rows_reported": total_cnt or 0,
            "fetched_rows": fetched_rows,
            "unique_items": len(region_groups),
        }
        stats["total_raw_rows"] += fetched_rows
        if stats["ip_blocked"]:
            break
        time.sleep(delay_sec)

    # 그룹 병합 -> CountryHouseAuction 변환
    items: List[CountryHouseAuction] = []
    for (bo_cd, sa_no, item_no), mok_map in grouped_rows.items():
        rows = list(mok_map.values())
        primary = rows[0]

        case_no = str(primary.get("srnSaNo") or "").strip()
        if not case_no:
            continue

        # 시도/시군구/읍면동 & 주소 (건물 행 우선, 없으면 첫 행)
        addr_row = next((r for r in rows if str(r.get("lclsUtilCd")) == "20000"), primary)
        sido = str(addr_row.get("hjguSido") or primary.get("hjguSido") or "").strip()
        sigungu = str(addr_row.get("hjguSigu") or primary.get("hjguSigu") or "").strip()
        dong_myeon = str(addr_row.get("hjguDong") or primary.get("hjguDong") or "").strip()
        jibun_address = re.sub(r"\s+", " ", str(addr_row.get("printSt") or primary.get("printSt") or "")).strip()
        road_address = _build_road_address(addr_row) or _build_road_address(primary)

        if not jibun_address:
            lotno = str(addr_row.get("daepyoLotno") or "").strip()
            jibun_address = re.sub(r"\s+", " ", f"{sido} {sigungu} {dong_myeon} {lotno}").strip()

        # 서울·경기 외 타지역 방어 필터
        if not (sido.startswith("서울") or sido.startswith("경기")):
            continue

        # 토지/건물 집계
        land_by_jimok: Dict[str, float] = defaultdict(float)
        land_total = 0.0
        building_total = 0.0
        structure_type = ""
        roof_type = ""
        floors_info = ""
        building_raw_parts: List[str] = []

        for r in rows:
            lcls = str(r.get("lclsUtilCd") or "")
            jimok = str(r.get("jimokList") or "").strip()
            area_txt = str(r.get("areaList") or "").strip()
            buld_txt = str(r.get("pjbBuldList") or r.get("buldList") or "").strip()

            if lcls == "20000" or (not jimok and buld_txt):
                target_txt = buld_txt or area_txt
                if target_txt:
                    building_raw_parts.append(target_txt)
                    b_area, st, rf, fl = parse_building_text(target_txt)
                    building_total += b_area
                    if st and not structure_type:
                        structure_type = st
                    if rf and not roof_type:
                        roof_type = rf
                    if fl and not floors_info:
                        floors_info = fl
            elif lcls == "10000" or jimok in LAND_JIMOK_KEYWORDS or jimok:
                l_area = _parse_first_area_m2(area_txt)
                if l_area > 0:
                    key = jimok or "토지"
                    land_by_jimok[key] += l_area
                    land_total += l_area

        residential_land = round(land_by_jimok.get("대", 0.0), 2)
        land_breakdown = ", ".join(
            f"{jm} {round(ar, 1)}㎡"
            for jm, ar in sorted(land_by_jimok.items(), key=lambda kv: (0 if kv[0] == "대" else 1, -kv[1]))
        )

        remarks = re.sub(r"\s+", " ", str(primary.get("mulBigo") or "")).strip()
        usage_name = str(primary.get("dspslUsgNm") or "단독주택").strip()
        is_share = _detect_share_auction(rows, remarks)
        is_bulk = "일괄매각" in remarks
        has_unlisted = "제시외" in remarks

        appraisal = _safe_int(primary.get("gamevalAmt"), 0)
        min_bid = _safe_int(primary.get("minmaePrice"), 0)
        failed_cnt = _safe_int(primary.get("yuchalCnt"), 0)
        auction_date = _format_ymd(primary.get("maeGiil"))

        category = classify_house_category(
            sido=sido,
            sigungu=sigungu,
            dong_myeon=dong_myeon,
            jibun_address=jibun_address,
            usage_name=usage_name,
            land_area_m2=round(land_total, 2),
            residential_land_m2=residential_land,
            land_breakdown=land_breakdown,
            remarks=remarks,
        )

        items.append(
            CountryHouseAuction(
                court_code=bo_cd,
                court_name=str(primary.get("jiwonNm") or "").strip(),
                dept_name=str(primary.get("jpDeptNm") or "").strip(),
                sa_no=sa_no,
                case_no=case_no,
                item_no=item_no,
                usage_name=usage_name,
                house_category=category,
                sido=sido,
                sigungu=sigungu,
                dong_myeon=dong_myeon,
                jibun_address=jibun_address,
                road_address=road_address,
                appraisal_price=appraisal,
                min_bid_price=min_bid,
                failed_count=failed_cnt,
                auction_date=auction_date,
                status="진행중",
                building_area_m2=round(building_total, 2),
                land_area_m2=round(land_total, 2),
                residential_land_m2=residential_land,
                land_breakdown=land_breakdown,
                building_detail_raw="\n---\n".join(building_raw_parts),
                structure_type=structure_type,
                roof_type=roof_type,
                floors_info=floors_info,
                is_share_auction=is_share,
                is_bulk_sale=is_bulk,
                has_unlisted_building=has_unlisted,
                remarks=remarks,
                raw_x=str(addr_row.get("xCordi") or primary.get("xCordi") or "") or None,
                raw_y=str(addr_row.get("yCordi") or primary.get("yCordi") or "") or None,
            )
        )

    stats["merged_items"] = len(items)
    return items, stats


def enrich_country_house_detail(
    item: CountryHouseAuction,
    client: Optional[httpx.Client] = None,
    save_thumbnail: bool = True,
) -> Tuple[CountryHouseAuction, bool]:
    """
    단일 전원주택 경매 물건의 법원 상세 API(selectAuctnCsSrchRslt.on)를 조회하여
    사용승인일/등기연도(건물 연식), 주위환경, 건물상태, 용도지역, 권리/인수사항, 대표 외관 사진을 보강합니다.
    Returns: (업데이트된 모델, 성공 여부)
    """
    if not BASE_URL or not item.sa_no or not item.court_code:
        return item, False

    own_client = client is None
    if own_client:
        client = httpx.Client(timeout=20.0, follow_redirects=True)
        try:
            client.get(WARMUP_URL, headers=_build_headers())
            time.sleep(0.8)
        except Exception:
            pass

    try:
        payload = {
            "dma_srchGdsDtlSrch": {
                "csNo": item.sa_no,
                "cortOfcCd": item.court_code,
                "dspslGdsSeq": str(item.item_no),
                "pgmId": "PGJ151F01",
                "srchInfo": "",
            }
        }
        resp = client.post(
            DETAIL_URL,
            json=payload,
            headers=_build_headers(f"{BASE_URL}/pgj/index.on?w2xPath=/pgj/ui/pgj100/PGJ15BM01.xml"),
        )
        if resp.status_code != 200:
            return item, False

        body = resp.json()
        res = (body.get("data") or {}).get("dma_result") or {}
        if not res:
            return item, False

        updated = item.model_copy(deep=True)
        updated.detail_fetched = True

        # 1) 감정평가요항표
        mnpnt = res.get("aeeWevlMnpntLst") or []
        all_texts: List[str] = []
        loc_parts: List[str] = []
        bld_parts: List[str] = []
        zone_parts: List[str] = []
        for entry in mnpnt:
            if not isinstance(entry, dict):
                continue
            code = str(entry.get("aeeWevlMnpntItmCd") or "")
            ctt = re.sub(r"\s+", " ", str(entry.get("aeeWevlMnpntCtt") or "")).strip()
            if not ctt or ctt == "없 음.":
                continue
            all_texts.append(ctt)
            if code in ("00083001", "00083003"):  # 위치/주위환경, 교통상황
                loc_parts.append(ctt)
            elif code in ("00083015", "00083017"):  # 건물의 구조/외벽/창호, 설비
                bld_parts.append(ctt)
            elif code == "00083011":  # 공법상 제한상태 (용도지역)
                zone_parts.append(ctt)

        if loc_parts:
            updated.location_summary = " / ".join(loc_parts)[:800]
        if bld_parts:
            updated.building_summary = " / ".join(bld_parts)[:800]
        if zone_parts:
            updated.zoning = " / ".join(zone_parts)[:500]

        # 2) 사용승인일 / 연식 (수동입력은 덮어쓰지 않음)
        if updated.built_year_source != "수동입력":
            apr_date, apr_year = _extract_approval_date_from_texts(all_texts)
            if apr_year:
                updated.approval_date = apr_date
                updated.built_year = apr_year
                updated.built_year_source = "사용승인일"
            else:
                reg_year = _extract_year_from_registry_no(res.get("bldSdtrDtlLstAll"))
                if reg_year and (not updated.built_year or updated.built_year_source == "미확인"):
                    updated.built_year = reg_year
                    updated.built_year_source = "등기연도(추정)"
            if updated.built_year:
                updated.building_age_years, updated.age_grade = compute_country_house_age_info(
                    updated.built_year, reference_year=datetime.now().year
                )

        # 건물 구조/지붕/층수가 비어 있으면 요항표에서 보완
        if updated.building_summary:
            _, st, rf, fl = parse_building_text(updated.building_summary)
            if st and not updated.structure_type:
                updated.structure_type = st
            if rf and not updated.roof_type:
                updated.roof_type = rf
            if fl and not updated.floors_info:
                updated.floors_info = fl

        # 3) 권리/인수/비고
        dxdy = res.get("dspslGdsDxdyInfo") or {}
        if isinstance(dxdy, dict):
            base_r = re.sub(r"\s+", " ", str(dxdy.get("tprtyRnkHypthcStngDts") or "")).strip()
            if base_r:
                updated.base_right_info = base_r[:300]
            assumed_parts = [
                re.sub(r"\s+", " ", str(dxdy.get(k) or "")).strip()
                for k in ("ndstrcRghCtt", "sprfcExstcDts")
                if dxdy.get(k)
            ]
            if assumed_parts:
                updated.assumed_rights_note = " / ".join(assumed_parts)[:500]
            spec_rmk = re.sub(r"\s+", " ", str(dxdy.get("gdsSpcfcRmk") or "")).strip()
            if spec_rmk and spec_rmk not in updated.remarks:
                updated.remarks = (f"{updated.remarks} | {spec_rmk}" if updated.remarks else spec_rmk)[:600]

        # 4) 대표 외관 사진 썸네일 저장
        if save_thumbnail and not updated.thumbnail_file:
            fname = _save_thumbnail_from_pics(
                res.get("csPicLst"), updated.court_code, updated.sa_no, updated.item_no
            )
            if fname:
                updated.thumbnail_file = fname

        # 5) 주위환경 반영해 카테고리 재분류
        updated.house_category = classify_house_category(
            sido=updated.sido,
            sigungu=updated.sigungu,
            dong_myeon=updated.dong_myeon,
            jibun_address=updated.jibun_address,
            usage_name=updated.usage_name,
            land_area_m2=updated.land_area_m2,
            residential_land_m2=updated.residential_land_m2,
            land_breakdown=updated.land_breakdown,
            location_summary=updated.location_summary,
            remarks=updated.remarks,
        )

        return updated, True
    except Exception:
        return item, False
    finally:
        if own_client:
            client.close()


def run_country_house_sync_pipeline(
    sido_filter: Optional[str] = None,
    max_pages_per_sido: int = 30,
    enrich_limit: int = 25,
    list_delay_sec: float = 1.2,
    detail_delay_sec: float = 1.5,
    skip_list_fetch: bool = False,
    progress_cb: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    """
    서울·경기 전원주택/단독주택 경매 전체 수집 파이프라인 실행:
    1) 법원경매 목록 수집 및 DB Upsert (skip_list_fetch=False일 때)
    2) 아직 상세정보가 미수집(detail_fetched=False)인 물건 중 최대 `enrich_limit`건을
       전원주택/타운하우스 우선순위로 상세 조회하여 연식·주위환경·권리·사진을 보강
    ※ 텔레그램 알림은 절대 발송하지 않습니다.
    """
    from app.database import load_country_houses, upsert_country_houses_bulk

    target_sidos = TARGET_SIDO_CODES
    if sido_filter == "서울":
        target_sidos = (("11", "서울특별시"),)
    elif sido_filter == "경기":
        target_sidos = (("41", "경기도"),)

    list_stats: Dict[str, Any] = {"skipped": skip_list_fetch}
    upsert_stats: Dict[str, int] = {"inserted": 0, "updated": 0, "total": 0}
    enriched_count = 0
    enrich_failed = 0

    with httpx.Client(timeout=20.0, follow_redirects=True) as client:
        if not skip_list_fetch:
            items, list_stats = fetch_country_house_list(
                client=client,
                sido_codes=target_sidos,
                max_pages_per_sido=max_pages_per_sido,
                delay_sec=list_delay_sec,
                progress_cb=progress_cb,
            )
            upsert_stats = upsert_country_houses_bulk(items)
            if list_stats.get("ip_blocked"):
                return {
                    "ok": False,
                    "list_stats": list_stats,
                    "upsert_stats": upsert_stats,
                    "enriched_count": 0,
                    "enrich_failed": 0,
                    "warning": "법원경매 서버 요청 제한(ipcheck)이 감지되어 수집을 안전하게 중단했습니다.",
                }

        # 상세 미수집 물건 우선 보강 (전원주택/타운하우스 & 비지분매각 & 건물면적 있는 물건 우선)
        if enrich_limit > 0:
            all_stored = load_country_houses(sort_by="country_first")
            pending = [
                x for x in all_stored
                if not x.detail_fetched and x.sa_no and (not sido_filter or sido_filter in x.sido)
            ]
            # 비지분 + 전원주택/타운하우스 + 경기 외곽 우선
            pending.sort(
                key=lambda x: (
                    x.is_share_auction,
                    0 if x.house_category in ("전원주택", "타운하우스") else 1,
                    0 if x.building_area_m2 > 0 else 1,
                    x.auction_date or "9999-12-31",
                )
            )
            targets = pending[:enrich_limit]
            if targets:
                if skip_list_fetch:
                    try:
                        client.get(WARMUP_URL, headers=_build_headers())
                        time.sleep(1.0)
                    except Exception:
                        pass
                enriched_batch: List[CountryHouseAuction] = []
                for idx, target in enumerate(targets, 1):
                    upd, ok = enrich_country_house_detail(target, client=client, save_thumbnail=True)
                    if ok:
                        enriched_batch.append(upd)
                        enriched_count += 1
                    else:
                        enrich_failed += 1
                    if progress_cb:
                        progress_cb(
                            f"[상세보강 {idx}/{len(targets)}] {target.case_no} {target.sigungu} "
                            f"-> {upd.house_category} / {upd.built_year or '미확인'} ({'OK' if ok else 'FAIL'})"
                        )
                    if len(enriched_batch) >= 5:
                        upsert_country_houses_bulk(enriched_batch)
                        enriched_batch.clear()
                    if idx < len(targets):
                        time.sleep(detail_delay_sec)
                if enriched_batch:
                    upsert_country_houses_bulk(enriched_batch)

    total_after = len(load_country_houses())
    return {
        "ok": True,
        "list_stats": list_stats,
        "upsert_stats": upsert_stats,
        "enriched_count": enriched_count,
        "enrich_failed": enrich_failed,
        "total_in_db": total_after,
    }


if __name__ == "__main__":
    import argparse
    import json

    parser = argparse.ArgumentParser(description="서울·경기 전원주택/단독주택 경매 수집 파이프라인")
    parser.add_argument("--sido", choices=["서울", "경기"], default=None, help="특정 시도만 수집")
    parser.add_argument("--max-pages", type=int, default=30, help="시도별 최대 페이지 수 (페이지당 40행)")
    parser.add_argument("--enrich-limit", type=int, default=25, help="상세정보(연식·사진·환경) 보강 건수")
    parser.add_argument("--skip-list", action="store_true", help="목록 수집 생략하고 상세보강만 실행")
    args = parser.parse_args()

    result = run_country_house_sync_pipeline(
        sido_filter=args.sido,
        max_pages_per_sido=args.max_pages,
        enrich_limit=args.enrich_limit,
        skip_list_fetch=args.skip_list,
        progress_cb=lambda msg: print(msg, flush=True),
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
