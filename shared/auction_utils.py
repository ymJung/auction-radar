"""Pure, network-free auction normalization, address/code resolution, and share-sale detection helpers."""

from __future__ import annotations

import re
from typing import Any, Dict, Optional, Tuple
from urllib.parse import quote


def normalize_case_no(raw_text: str) -> str:
    """
    '2025타경 2768', '2025 타경 2768', '2025타경2768[1]', '2025-2768' 등 다양한 사건번호 입력을
    표준 포맷 'YYYY타경NNNN'으로 정규화합니다.
    """
    cleaned = (raw_text or "").strip()
    m = re.search(r"(20\d{2})\s*타\s*경\s*0*(\d+)", cleaned)
    if m:
        return f"{m.group(1)}타경{m.group(2)}"
    m2 = re.search(r"^(20\d{2})\s*[-_]\s*0*(\d+)$", cleaned)
    if m2:
        return f"{m2.group(1)}타경{m2.group(2)}"
    return re.sub(r"\s+", "", cleaned)


def parse_case_no_and_item_no(raw_text: str) -> Tuple[str, Optional[int]]:
    """
    사건번호 문자열에서 정규화된 사건번호('YYYY타경NNNN')와 명시적 물건번호(item_no)를 분리 추출합니다.
    """
    cleaned = (raw_text or "").strip()
    norm_case = normalize_case_no(cleaned)
    m_after = re.search(
        r"20\d{2}\s*타\s*경\s*\d+\s*(?:\[\s*(\d+)\s*\]|\(\s*(?:물건번호\s*|물번\s*)?(\d+)\s*\)|(?:물건번호|물번|물건)\s*[:#]?\s*(\d+)|[-_]\s*(\d+)\b)",
        cleaned,
    )
    if m_after:
        for grp in m_after.groups():
            if grp is not None:
                return norm_case, int(grp)
    return norm_case, None


def format_case_with_item(case_no: str, item_no: int = 1) -> str:
    """리포트 및 UI 출력용 '2025타경2577 (물건번호 2)' 포맷 생성"""
    norm = normalize_case_no(case_no)
    return f"{norm} (물건번호 {max(1, int(item_no))})"


def clean_scraped_address(raw_addr: str) -> str:
    """웹 스니펫/DOM에서 추출된 소재지 문자열의 UI 노이즈를 제거합니다."""
    if not raw_addr:
        return ""
    s = raw_addr.strip()
    s = re.sub(r"^.*?(?:지방법원|지법|지원)?\s*새\s*창\s*열림\s*", "", s).strip()
    m_sido = re.search(
        r"((?:서울특별시|서울시|서울|경기도|경기|인천광역시|인천시|인천|부산광역시|부산|대구광역시|대구|대전광역시|대전|광주광역시|광주|울산광역시|울산|세종특별자치시|세종)\s+[가-힣0-9\s\-]+)",
        s,
    )
    if m_sido:
        s = m_sido.group(1).strip()
    s = re.sub(r"(\d+층)\s*(\d+호)\s+(?:아파트|오피스텔|다세대|빌라|연립|숙박시설)$", r"\1 \2", s)
    s = re.sub(r"(\d+층)(\d+호)", r"\1 \2", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def clean_address_for_kakao(address: Optional[str]) -> str:
    """경매 소재지 주소에서 동/층/호수 등 세부 표기를 정리해 카카오맵 검색/지오코딩용 주소를 반환합니다."""
    raw = (address or "").strip()
    if not raw:
        return ""
    cleaned = re.sub(
        r"\s*,?\s+(?:제?\d+동|제?[A-Za-z]동|제?지하\d*층|제?\d+층|제?\d+호)(?:\s|$|-|\d).*$",
        "",
        raw,
    )
    cleaned = re.sub(r"\s+도로명\s+.*$", "", cleaned)
    cleaned = re.sub(r"\s*\(?외\s*\d+필지\)?.*$", "", cleaned)
    return cleaned.strip() or raw


def format_kakao_map_url(address: Optional[str]) -> str:
    """경매 소재지 주소에서 동/층/호수 등 세부 표기를 정리해 카카오맵 검색 URL을 생성합니다."""
    query = clean_address_for_kakao(address)
    if not query:
        return ""
    return f"https://map.kakao.com/?q={quote(query)}"


COURT_CODE_MAP: Dict[str, str] = {
    "서울중앙지방법원": "000210",
    "서울중앙지법": "000210",
    "서울동부지방법원": "000211",
    "서울동부지법": "000211",
    "서울남부지방법원": "000212",
    "서울남부지법": "000212",
    "서울강서지원": "000212",
    "서울북부지방법원": "000213",
    "서울북부지법": "000213",
    "의정부지방법원": "000214",
    "의정부지법": "000214",
    "서울서부지방법원": "000215",
    "서울서부지법": "000215",
    "의정부지방법원 고양지원": "214807",
    "고양지원": "214807",
    "의정부지방법원 남양주지원": "214804",
    "남양주지원": "214804",
    "인천지방법원": "000240",
    "인천지법": "000240",
    "인천지방법원 부천지원": "000241",
    "부천지원": "000241",
    "수원지방법원": "000250",
    "수원지법": "000250",
    "수원지방법원 성남지원": "000251",
    "성남지원": "000251",
    "수원지방법원 여주지원": "000252",
    "여주지원": "000252",
    "수원지방법원 평택지원": "000253",
    "평택지원": "000253",
    "수원지방법원 안산지원": "250826",
    "안산지원": "250826",
    "수원지방법원 안양지원": "000254",
    "안양지원": "000254",
}


def resolve_court_code(court_name: str) -> str:
    """관할법원 명칭을 대법원 표준 6자리 법원코드로 변환합니다."""
    cname = (court_name or "").strip()
    if cname in COURT_CODE_MAP:
        return COURT_CODE_MAP[cname]
    for k, code in COURT_CODE_MAP.items():
        if k in cname or cname in k:
            return code
    return "000210"


FULL_BJDONG_CODE_MAP: Dict[Tuple[str, str, str], str] = {
    ("서울", "강남구", "신사동"): "1168010700",
    ("서울", "강남구", "논현동"): "1168010800",
    ("서울", "강남구", "압구정동"): "1168011000",
    ("서울", "강남구", "청담동"): "1168010400",
    ("서울", "강남구", "삼성동"): "1168010500",
    ("서울", "강남구", "대치동"): "1168010600",
    ("서울", "강남구", "역삼동"): "1168010100",
    ("서울", "강남구", "도곡동"): "1168011800",
    ("서울", "강남구", "개포동"): "1168010300",
    ("서울", "강남구", "일원동"): "1168011400",
    ("서울", "강남구", "수서동"): "1168011500",
    ("서울", "은평구", "신사동"): "1138010900",
    ("서울", "관악구", "신사동"): "1162010200",
    ("서울", "관악구", "신림동"): "1162010200",
    ("서울", "관악구", "봉천동"): "1162010100",
    ("서울", "관악구", "남현동"): "1162010300",
    ("서울", "동작구", "상도동"): "1159010200",
    ("서울", "동작구", "노량진동"): "1159010100",
    ("서울", "동작구", "사당동"): "1159010700",
    ("서울", "동작구", "흑석동"): "1159010500",
    ("서울", "서대문구", "남가좌동"): "1141012000",
    ("서울", "서대문구", "북가좌동"): "1141011900",
    ("서울", "서대문구", "홍제동"): "1141011100",
    ("서울", "중랑구", "신내동"): "1126010600",
    ("서울", "중랑구", "면목동"): "1126010100",
    ("서울", "중랑구", "상봉동"): "1126010200",
    ("서울", "중랑구", "묵동"): "1126010400",
    ("서울", "서초구", "서초동"): "1165010800",
    ("서울", "서초구", "반포동"): "1165010700",
    ("서울", "서초구", "잠원동"): "1165010600",
    ("서울", "서초구", "방배동"): "1165010100",
    ("서울", "서초구", "양재동"): "1165010200",
    ("서울", "송파구", "가락동"): "1171010700",
    ("서울", "송파구", "잠실동"): "1171010100",
    ("서울", "송파구", "신천동"): "1171010200",
    ("서울", "송파구", "문정동"): "1171010800",
    ("서울", "송파구", "거여동"): "1171011300",
    ("서울", "송파구", "마천동"): "1171011400",
    ("서울", "용산구", "한남동"): "1117013100",
    ("서울", "용산구", "이촌동"): "1117012900",
    ("서울", "용산구", "한강로동"): "1117012400",
    ("서울", "마포구", "공덕동"): "1144010200",
    ("서울", "마포구", "아현동"): "1144010100",
    ("서울", "마포구", "상암동"): "1144012700",
    ("서울", "성동구", "행당동"): "1120010700",
    ("서울", "성동구", "옥수동"): "1120011300",
    ("서울", "성동구", "성수동"): "1120011400",
    ("서울", "영등포구", "신길동"): "1156013200",
    ("서울", "영등포구", "여의도동"): "1156011000",
    ("서울", "영등포구", "당산동"): "1156011100",
    ("서울", "광진구", "자양동"): "1121510500",
    ("서울", "광진구", "구의동"): "1121510300",
    ("서울", "광진구", "광장동"): "1121510400",
    ("서울", "강서구", "화곡동"): "1150010300",
    ("서울", "강서구", "마곡동"): "1150010500",
    ("서울", "노원구", "상계동"): "1135010500",
    ("서울", "노원구", "중계동"): "1135010600",
    ("경기", "성남시 분당구", "백현동"): "4113511000",
    ("경기", "성남시 분당구", "정자동"): "4113510300",
    ("경기", "성남시 분당구", "서현동"): "4113510500",
    ("경기", "성남시 중원구", "중앙동"): "4113310200",
    ("경기", "부천시 원미구", "중동"): "4119010800",
    ("경기", "부천시", "중동"): "4119010800",
    ("경기", "수원시 팔달구", "인계동"): "4111514100",
    ("경기", "화성시", "장지동"): "4159013600",
    ("경기", "남양주시", "다산동"): "4136011200",
    ("경기", "남양주시", "오남읍"): "4136025900",
    ("경기", "남양주시", "별내동"): "4136011100",
    ("경기", "남양주시", "진접읍"): "4136025300",
    ("경기", "하남시", "덕풍동"): "4145010800",
    ("경기", "하남시", "망월동"): "4145010900",
    ("경기", "하남시", "풍산동"): "4145011000",
}

SIGUNGU_LAWD_CD_MAP: Dict[Tuple[str, str], str] = {
    ("서울", "종로구"): "11110",
    ("서울", "중구"): "11140",
    ("서울", "용산구"): "11170",
    ("서울", "성동구"): "11200",
    ("서울", "광진구"): "11215",
    ("서울", "동대문구"): "11230",
    ("서울", "중랑구"): "11260",
    ("서울", "성북구"): "11290",
    ("서울", "강북구"): "11305",
    ("서울", "도봉구"): "11320",
    ("서울", "노원구"): "11350",
    ("서울", "은평구"): "11380",
    ("서울", "서대문구"): "11410",
    ("서울", "마포구"): "11440",
    ("서울", "양천구"): "11470",
    ("서울", "강서구"): "11500",
    ("서울", "구로구"): "11530",
    ("서울", "금천구"): "11545",
    ("서울", "영등포구"): "11560",
    ("서울", "동작구"): "11590",
    ("서울", "관악구"): "11620",
    ("서울", "서초구"): "11650",
    ("서울", "강남구"): "11680",
    ("서울", "송파구"): "11710",
    ("서울", "강동구"): "11740",
    ("경기", "성남시 수정구"): "41131",
    ("경기", "성남시 중원구"): "41133",
    ("경기", "성남시 분당구"): "41135",
    ("경기", "수원시 장안구"): "41111",
    ("경기", "수원시 권선구"): "41113",
    ("경기", "수원시 팔달구"): "41115",
    ("경기", "수원시 영통구"): "41117",
    ("경기", "의정부시"): "41150",
    ("경기", "안양시 만안구"): "41171",
    ("경기", "안양시 동안구"): "41173",
    ("경기", "부천시 원미구"): "41190",
    ("경기", "부천시 소사구"): "41190",
    ("경기", "부천시 오정구"): "41190",
    ("경기", "부천시"): "41190",
    ("경기", "광명시"): "41210",
    ("경기", "평택시"): "41220",
    ("경기", "동두천시"): "41250",
    ("경기", "안산시 상록구"): "41271",
    ("경기", "안산시 단원구"): "41273",
    ("경기", "고양시 덕양구"): "41281",
    ("경기", "고양시 일산동구"): "41285",
    ("경기", "고양시 일산서구"): "41287",
    ("경기", "과천시"): "41290",
    ("경기", "구리시"): "41310",
    ("경기", "남양주시"): "41360",
    ("경기", "오산시"): "41370",
    ("경기", "시흥시"): "41390",
    ("경기", "군포시"): "41410",
    ("경기", "의왕시"): "41430",
    ("경기", "하남시"): "41450",
    ("경기", "용인시 처인구"): "41461",
    ("경기", "용인시 기흥구"): "41463",
    ("경기", "용인시 수지구"): "41465",
    ("경기", "파주시"): "41480",
    ("경기", "이천시"): "41500",
    ("경기", "안성시"): "41550",
    ("경기", "김포시"): "41570",
    ("경기", "화성시"): "41590",
    ("경기", "광주시"): "41610",
    ("경기", "양주시"): "41630",
    ("경기", "포천시"): "41650",
    ("경기", "여주시"): "41670",
    ("경기", "양평군"): "41830",
    ("인천", "중구"): "28110",
    ("인천", "동구"): "28140",
    ("인천", "미추홀구"): "28177",
    ("인천", "연수구"): "28185",
    ("인천", "남동구"): "28200",
    ("인천", "부평구"): "28237",
    ("인천", "계양구"): "28245",
    ("인천", "서구"): "28260",
}


def resolve_lawd_cd(address: str, fallback_dong: str = "") -> Tuple[str, str, str]:
    """소재지 주소에서 (5자리 LAWD_CD, 10자리 BJDONG_CD, 법정동명)을 반환합니다."""
    addr = clean_scraped_address(address)

    if any(addr.startswith(p) or p in addr for p in ("서울특별시", "서울시", "서울")):
        sido = "서울"
    elif any(addr.startswith(p) or p in addr for p in ("경기도", "경기")):
        sido = "경기"
    elif any(addr.startswith(p) or p in addr for p in ("인천광역시", "인천시", "인천")):
        sido = "인천"
    else:
        sido = "서울"

    sigungu = ""
    m_city_gu = re.search(r"([가-힣]{2,4}시\s+[가-힣]{2,4}구)\b", addr)
    if m_city_gu:
        sigungu = re.sub(r"\s+", " ", m_city_gu.group(1)).strip()
    else:
        m_gu = re.search(r"([가-힣]{1,4}(?:구|시|군))\b", addr)
        if m_gu:
            addr_without_sido = re.sub(
                r"^(?:서울특별시|서울시|서울|경기도|경기|인천광역시|인천시|인천)\s*", "", addr
            )
            m_gu2 = re.search(
                r"^([가-힣]{1,4}시\s+[가-힣]{1,4}구|[가-힣]{1,4}(?:구|시|군))\b",
                addr_without_sido,
            )
            if m_gu2:
                sigungu = re.sub(r"\s+", " ", m_gu2.group(1)).strip()

    dong = ""
    m_paren_dong = re.search(r"\(\s*([가-힣]{1,6}(?:동|읍|면))(?:\s*,|\s*\))", addr)
    if m_paren_dong:
        dong = m_paren_dong.group(1).strip()
    else:
        m_dong = re.search(r"(?:구|시|군)\s+([가-힣]{1,6}(?:동|읍|면))\b", addr)
        if m_dong:
            dong = m_dong.group(1).strip()
        else:
            m_any_dong = re.search(r"\b([가-힣]{1,6}(?:동|읍|면))\b", addr)
            if m_any_dong:
                dong = m_any_dong.group(1).strip()

    if not dong:
        if "다산순환로" in addr or "힐스테이트다산" in addr or "다산아이파크" in addr:
            dong = "다산동"
        elif "신내로" in addr:
            dong = "신내동"
        elif "송파대로 345" in addr or "헬리오시티" in addr:
            dong = "가락동"
        else:
            dong = fallback_dong or ""

    if (sido, sigungu, dong) in FULL_BJDONG_CODE_MAP:
        bjdong_10 = FULL_BJDONG_CODE_MAP[(sido, sigungu, dong)]
        return bjdong_10[:5], bjdong_10, dong

    if (sido, sigungu) in SIGUNGU_LAWD_CD_MAP:
        lawd_5 = SIGUNGU_LAWD_CD_MAP[(sido, sigungu)]
        return lawd_5, f"{lawd_5}00000", dong or sigungu

    if sigungu:
        for (k_sido, k_sgg, k_dong), code10 in FULL_BJDONG_CODE_MAP.items():
            if k_sido == sido and (sigungu in k_sgg or k_sgg in sigungu) and k_dong == dong:
                return code10[:5], code10, dong
        for (k_sido, k_sgg), code5 in SIGUNGU_LAWD_CD_MAP.items():
            if k_sido == sido and (sigungu in k_sgg or k_sgg in sigungu):
                return code5, f"{code5}00000", dong or sigungu

    for (k_sido, k_sgg, k_dong), code10 in FULL_BJDONG_CODE_MAP.items():
        if k_dong == dong and (not sigungu or k_sgg in addr):
            return code10[:5], code10, dong

    return "11000", "1100000000", dong


def mask_non_share_sale_phrases(text: str) -> str:
    """정상적인 대지권 비율·부정문·날짜/층수 슬래시 표기를 마스킹해 지분매각 오탐을 방지합니다."""
    def _blank(match: re.Match) -> str:
        return " " * (match.end() - match.start())

    masked = text
    safe_patterns = [
        r"소유권\s*대지권\s*(?:비율|지분)?\s*[:：\(]?\s*[\d,\.]+\s*(?:/|분의)\s*[\d,\.]+\)?",
        r"대지권\s*(?:의\s*)?(?:비율|지분|표시|면적)?\s*[:：\(]?\s*[\d,\.]+\s*(?:/|분의)\s*[\d,\.]+\)?",
        r"대지\s*권?\s*지분\s*비율(?:\s*[:：\(]?\s*[\d,\.]+\s*(?:/|분의)\s*[\d,\.]+\)?)?",
        r"대지권?\s*지분(?:\s*[:：\(]?\s*[\d,\.]+\s*(?:㎡|m2|평|%|(?:/|분의)\s*[\d,\.]+)\)?)?",
        r"대지권\s*목적(?:인)?\s*토지[^.\n]{0,60}?[\d,\.]+\s*(?:/|분의)\s*[\d,\.]+",
        r"토지\s*(?:공유)?\s*지분\s*비율(?:\s*[:：\(]?\s*[\d,\.]+\s*(?:/|분의)\s*[\d,\.]+\)?)?",
        r"토지\s*(?:공유)?\s*지분\s*[:：\(]?\s*[\d,\.]+\s*(?:㎡|m2|평|%|(?:/|분의)\s*[\d,\.]+)\)?",
        r"지분\s*(?:매각|경매)\s*(?:아님|없음|제외|해당\s*없음|비해당)",
        r"비\s*지분(?:매각|경매)?",
        r"지분\s*(?:아님|해당\s*없음)",
        r"공유\s*지분\s*(?:없음|아님|해당\s*없음)",
        r"공유자\s*(?:우선\s*매수\s*신고\s*)?(?:없음|미존재|미신청|해당\s*없음)",
        r"우선\s*매수\s*신고\s*(?:없음|미신청|해당\s*없음|불가)",
        r"(?:19|20)\d{2}\s*/\s*\d{1,2}(?:\s*/\s*\d{1,2})?",
        r"(?:지상|지하|총)?\s*\d{1,2}\s*/\s*\d{1,2}\s*층",
        r"(?:물건|회|차|세대|동|개|건)\s*\d{1,3}\s*/\s*\d{1,3}",
    ]
    for pat in safe_patterns:
        masked = re.sub(pat, _blank, masked)
    return masked


def extract_snippet(raw_text: str, start: int, end: int, radius: int = 45) -> str:
    """디버깅·로그 확인용 원본 텍스트 스니펫을 추출합니다."""
    if not raw_text:
        return ""
    s = max(0, start - radius)
    e = min(len(raw_text), end + radius)
    snippet = re.sub(r"\s+", " ", raw_text[s:e]).strip()
    prefix = "..." if s > 0 else ""
    suffix = "..." if e < len(raw_text) else ""
    return f"{prefix}{snippet}{suffix}"


def analyze_share_sale(
    text: str = "",
    address: str = "",
    property_type: str = "",
    exclusive_area_m2: float = 0.0,
    appraisal_price: int = 0,
    reference_market_value: int = 0,
) -> Dict[str, Any]:
    """지분매각(공유지분 경매) 여부를 다층적으로 판별합니다 (네트워크 미사용 순수 함수)."""
    combined_raw = " ".join(part.strip() for part in (address or "", text or "") if part and part.strip())
    if combined_raw:
        cleaned = mask_non_share_sale_phrases(combined_raw)

        ratio_str = ""
        m_ratio = re.search(
            r"(?:지분[^\d가-힣]{0,8}(\d+\s*(?:/|분의)\s*\d+|\d{1,2}(?:\.\d+)?\s*%)|(\d+\s*(?:/|분의)\s*\d+)\s*(?:지분|소유권|매각)|((?:이|삼|사|오|육|칠|팔|구|십)\s*분의\s*(?:일|이|삼|사|오|육|칠|팔|구)))",
            cleaned,
        )
        if m_ratio:
            ratio_str = (m_ratio.group(1) or m_ratio.group(2) or m_ratio.group(3) or "").strip()

        explicit_patterns = [
            r"지분\s*매각",
            r"지분\s*경매",
            r"지분\s*물건",
            r"지분\s*입찰",
            r"지분\s*이전",
            r"지분\s*매수",
            r"지분\s*만\s*매각",
            r"지분\s*전부",
            r"지분\s*일부",
            r"매각\s*지분",
            r"공유\s*지분",
            r"일부\s*지분",
            r"소유자\s*지분",
            r"채무자\s*지분",
            r"우선\s*매수\s*신고",
            r"공유자\s*우선\s*매수",
            r"공유물\s*분할",
            r"공유자",
            r"(?:\d+\s*분의\s*\d+|\d+\s*/\s*\d+)\s*지분",
            r"지분\s*[:：\(]?\s*(?:\d+\s*분의\s*\d+|\d+\s*/\s*\d+|\d{1,2}(?:\.\d+)?\s*%)",
            r"(?:이|삼|사|오|육|칠|팔|구|십)\s*분의\s*(?:일|이|삼|사|오|육|칠|팔|구)",
        ]
        matched_kw = ""
        matched_span: Optional[Tuple[int, int]] = None
        for pat in explicit_patterns:
            m = re.search(pat, cleaned)
            if m:
                matched_kw = m.group(0).strip()
                matched_span = (m.start(), m.end())
                break

        if not matched_kw:
            for m in re.finditer(r"(?<![\d\.])(\d{1,5})\s*분의\s*(\d{1,5})(?![\d\.])", cleaned):
                denom = int(m.group(1))
                num = int(m.group(2))
                if denom <= 1 or num <= 0 or num >= denom:
                    continue
                ctx_start = max(0, m.start() - 25)
                ctx_end = min(len(cleaned), m.end() + 25)
                ctx = cleaned[ctx_start:ctx_end]
                if denom >= 1000 and not re.search(r"지분|매각|소유권|전유|건물|채무자|소유자|갑구", ctx):
                    continue
                matched_kw = m.group(0).strip()
                matched_span = (m.start(), m.end())
                if not ratio_str:
                    ratio_str = matched_kw
                break

        if not matched_kw:
            sale_ctx_re = re.compile(
                r"지분|매각|경매|소유권|소유자|채무자|건물|전유|갑구|공유|일부|대상|목록|비고|중"
            )
            non_share_unit_re = re.compile(
                r"^\s*(?:층|평|㎡|m2|세대|동|호|년|월|일|회|차|명|건)"
            )
            for m in re.finditer(r"(?<![\d\.])(\d{1,3})\s*/\s*(\d{1,3})(?![\d\.])", cleaned):
                num = int(m.group(1))
                denom = int(m.group(2))
                if denom <= 1 or num <= 0 or num >= denom:
                    continue
                after_txt = cleaned[m.end() : min(len(cleaned), m.end() + 10)]
                if non_share_unit_re.search(after_txt):
                    continue
                ctx_start = max(0, m.start() - 28)
                ctx_end = min(len(cleaned), m.end() + 28)
                ctx = cleaned[ctx_start:ctx_end]
                in_parens = (
                    m.start() > 0
                    and m.end() < len(cleaned)
                    and cleaned[m.start() - 1] in "([{"
                    and cleaned[m.end()] in ")]}"
                )
                if sale_ctx_re.search(ctx) or (in_parens and denom <= 20):
                    matched_kw = m.group(0).strip()
                    matched_span = (m.start(), m.end())
                    if not ratio_str:
                        ratio_str = matched_kw
                    break

        if not matched_kw and address:
            cleaned_addr = mask_non_share_sale_phrases(address)
            m_addr = re.search(r"지분", cleaned_addr)
            if m_addr:
                matched_kw = "소재지 지분 표기"
                matched_span = (m_addr.start(), m_addr.end())

        if matched_kw:
            ratio_desc = f" ({ratio_str})" if ratio_str and ratio_str not in matched_kw else ""
            snippet = (
                extract_snippet(combined_raw, matched_span[0], matched_span[1])
                if matched_span
                else combined_raw[:120]
            )
            reason = (
                f"지분매각(공유지분 경매) 감지: '{matched_kw}'{ratio_desc} — "
                "100% 단독 소유권이 아니므로 원천 제외(EXCLUDED_SHARE_SALE · 공유자 우선매수신고권·일반 대출/전세 불가)"
            )
            return {
                "is_share_sale": True,
                "reason": reason,
                "snippet": snippet,
                "matched_keyword": matched_kw,
                "share_ratio": ratio_str,
                "source": "text_keyword",
            }

    if (
        reference_market_value >= 150_000_000
        and appraisal_price > 0
        and (appraisal_price / reference_market_value) <= 0.65
    ):
        pct = round((appraisal_price / reference_market_value) * 100, 1)
        app_eok = appraisal_price / 100_000_000
        mkt_eok = reference_market_value / 100_000_000
        reason = (
            f"지분매각(일부지분) 강력 의심: 법원 감정가({app_eok:.2f}억)가 추정 전체시세({mkt_eok:.2f}억)의 {pct}% 수준에 불과함 — "
            "'초저가 급매물'이 아닌 일부 지분매각 여부(매각물건명세서) 필수 확인"
        )
        return {
            "is_share_sale": True,
            "reason": reason,
            "snippet": f"감정가 {app_eok:.2f}억 / 기준시세 {mkt_eok:.2f}억 ({pct}%)",
            "matched_keyword": "시세-감정가 괴리",
            "share_ratio": "",
            "source": "price_gap_heuristic",
        }

    is_seoul = "서울" in (address or "")
    if (
        is_seoul
        and "아파트" in (property_type or "")
        and exclusive_area_m2 >= 50.0
        and 0 < appraisal_price < 400_000_000
    ):
        app_eok = appraisal_price / 100_000_000
        reason = (
            f"지분매각(또는 감정가 이상) 강력 의심: 서울 소재 전용 {exclusive_area_m2}㎡ 아파트 감정가가 "
            f"{app_eok:.2f}억 원(4억 미만)으로 일부 지분매각 가능성 매우 높음"
        )
        return {
            "is_share_sale": True,
            "reason": reason,
            "snippet": f"{address} 전용 {exclusive_area_m2}㎡ 감정가 {app_eok:.2f}억",
            "matched_keyword": "서울 아파트 저감정가",
            "share_ratio": "",
            "source": "seoul_low_appraisal_heuristic",
        }

    return {
        "is_share_sale": False,
        "reason": "",
        "snippet": "",
        "matched_keyword": "",
        "share_ratio": "",
        "source": "",
    }


def detect_share_auction(
    text: str = "",
    address: str = "",
    property_type: str = "",
    exclusive_area_m2: float = 0.0,
    appraisal_price: int = 0,
    reference_market_value: int = 0,
) -> Tuple[bool, str]:
    info = analyze_share_sale(
        text=text,
        address=address,
        property_type=property_type,
        exclusive_area_m2=exclusive_area_m2,
        appraisal_price=appraisal_price,
        reference_market_value=reference_market_value,
    )
    return bool(info["is_share_sale"]), str(info["reason"])


def extract_original_exclusive_area_m2(
    text: str = "",
    fallback_area_m2: float = 0.0,
) -> float:
    raw = (text or "").strip()
    if raw:
        explicit_orig_patterns = [
            r"(?:원\s*전용(?:면적)?|등기(?:부)?상\s*전용(?:면적)?|건축물대장상\s*전용(?:면적)?|전체\s*전용(?:면적)?|전유부분(?:면적)?)\s*[:：\(]?\s*(\d{1,3}(?:\.\d{1,2})?)\s*(?:㎡|m2)",
            r"(?:전용(?:면적)?|건물(?:면적)?)\s*[:：]?\s*(\d{1,3}(?:\.\d{1,2})?)\s*(?:㎡|m2)\s*중",
            r"(?<!지분)(?<!매각)전용(?:면적)?\s*[:：]?\s*(\d{1,3}(?:\.\d{1,2})?)\s*(?:㎡|m2)",
        ]
        for pat in explicit_orig_patterns:
            m = re.search(pat, raw)
            if m:
                val = float(m.group(1))
                if 10.0 <= val <= 500.0:
                    return val

        for m in re.finditer(
            r"(\d{1,3}(?:\.\d{1,2})?)\s*(?:㎡|m2)\s*중\s*(?:지분|[\d\.]+|\d+\s*(?:/|분의)\s*\d+)",
            raw,
        ):
            prefix = raw[max(0, m.start() - 12) : m.start()]
            if any(k in prefix for k in ("대지", "토지", "임야", "전 ", "답 ")):
                continue
            val = float(m.group(1))
            if 10.0 <= val <= 500.0:
                return val

    return float(fallback_area_m2 or 0.0)


def validate_appraisal_and_min_bid(
    appraisal_price: int,
    min_bid_price: int,
    bid_deposit: int = 0,
    failed_count: Optional[int] = None,
) -> Dict[str, Any]:
    """감정평가액, 최저매각가격, 매수신청보증금, 유찰횟수의 정합성을 검증·보정합니다."""
    warnings: list[str] = []
    app_p = appraisal_price
    min_p = min_bid_price
    dep_p = bid_deposit

    if app_p > 0 and min_p > app_p:
        ratio_app_to_min = app_p / float(min_p)
        if 0.24 <= ratio_app_to_min <= 0.26:
            recovered_app = int(round(min_p / 0.80, -5))
            warnings.append(
                f"유찰 차감액 또는 20% 보증금({app_p:,}원)이 감정가로 오매핑된 것을 감지하여 감정평가액({recovered_app:,}원)으로 복구"
            )
            app_p = recovered_app
        elif 0.41 <= ratio_app_to_min <= 0.44:
            recovered_app = int(round(min_p / 0.70, -5))
            warnings.append(
                f"유찰 30% 차감액({app_p:,}원)이 감정가로 오매핑된 것을 감지하여 감정평가액({recovered_app:,}원)으로 복구"
            )
            app_p = recovered_app
        elif 0.09 <= ratio_app_to_min <= 0.11 or 0.19 <= ratio_app_to_min <= 0.21:
            recovered_app = int(round(min_p / 0.80, -5)) if (failed_count and failed_count >= 1) else min_p
            warnings.append(
                f"입찰보증금({app_p:,}원)이 감정가로 오매핑된 것을 감지하여 감정평가액({recovered_app:,}원)으로 복구"
            )
            if dep_p == 0:
                dep_p = app_p
            app_p = recovered_app
        else:
            app_p, min_p = min_p, app_p
            warnings.append("최저매각가격이 감정평가액보다 커서 감정가·최저가 순서를 교정")

    if app_p > 0 and min_p > 0:
        ratio_min_to_app = min_p / float(app_p)
        if (failed_count in (None, 0, 1)) and (0.195 <= ratio_min_to_app <= 0.205):
            recovered_min = int(round(app_p * 0.80, -4))
            warnings.append(
                f"20% 차감액/보증금({min_p:,}원)이 최저가로 오매핑된 것을 감지하여 1회 유찰 최저매각가격({recovered_min:,}원)으로 복구"
            )
            if dep_p == 0:
                dep_p = min_p
            min_p = recovered_min
        elif (failed_count in (None, 0, 1)) and (0.095 <= ratio_min_to_app <= 0.105):
            recovered_min = int(round(app_p * 0.80, -4)) if failed_count == 1 else app_p
            warnings.append(
                f"10% 입찰보증금({min_p:,}원)이 최저가로 오매핑된 것을 감지하여 최저매각가격({recovered_min:,}원)으로 복구"
            )
            if dep_p == 0:
                dep_p = min_p
            min_p = recovered_min

    if app_p > 0 and min_p > app_p:
        min_p = app_p

    if app_p > 0 and min_p > 0:
        ratio = min_p / float(app_p)
        if failed_count is None:
            if ratio >= 0.95:
                inferred_failed = 0
            elif ratio >= 0.68:
                inferred_failed = 1
            elif ratio >= 0.48:
                inferred_failed = 2
            elif ratio >= 0.34:
                inferred_failed = 3
            else:
                inferred_failed = 4
        else:
            inferred_failed = failed_count
            if inferred_failed == 1 and 0.46 <= ratio <= 0.66:
                inferred_failed = 2
            elif inferred_failed == 1 and ratio >= 0.98:
                warnings.append("1회 유찰 사건이나 최저가가 감정가의 100%로 파싱되어 저감률 확인 필요")
    else:
        inferred_failed = failed_count or 0

    if dep_p <= 0 and min_p > 0:
        dep_p = int(round(min_p * 0.10, -4))

    return {
        "appraisal_price": app_p,
        "min_bid_price": min_p,
        "bid_deposit": dep_p,
        "failed_count": inferred_failed,
        "min_bid_ratio_pct": round((min_p / max(app_p, 1)) * 100.0, 1),
        "validation_warnings": warnings,
    }


def infer_last_failed_date(
    auction_date: str,
    failed_count: int,
    outcome_note: str = "",
    prev_auction_date: str = "",
    explicit_failed_date: Optional[str] = None,
) -> Optional[str]:
    """유찰된 경매 물건의 '최근 유찰일자(YYYY-MM-DD)'를 추출하거나 추론합니다."""
    from datetime import date, timedelta

    if explicit_failed_date and explicit_failed_date.strip():
        return explicit_failed_date.strip()
    if failed_count <= 0:
        return None

    if outcome_note:
        m_before = re.search(
            r"(202[4-9][\.\-/]\d{1,2}[\.\-/]\d{1,2})[^→\n]{0,30}유찰",
            outcome_note,
        )
        if m_before:
            parts = re.split(r"[\.\-/]", m_before.group(1))
            return f"{int(parts[0]):04d}-{int(parts[1]):02d}-{int(parts[2]):02d}"
        m_after = re.search(
            r"유찰[^\d→\n]{0,15}(202[4-9][\.\-/]\d{1,2}[\.\-/]\d{1,2})",
            outcome_note,
        )
        if m_after:
            parts = re.split(r"[\.\-/]", m_after.group(1))
            candidate = f"{int(parts[0]):04d}-{int(parts[1]):02d}-{int(parts[2]):02d}"
            if candidate != auction_date:
                return candidate

    if prev_auction_date and prev_auction_date.strip() and prev_auction_date.strip() < (auction_date or "9999-99-99"):
        return prev_auction_date.strip()

    if auction_date:
        try:
            dt = date.fromisoformat(auction_date.strip()[:10])
            return (dt - timedelta(days=28)).isoformat()
        except Exception:
            pass
    return None


def build_pipeline_execution_steps(prop: Any) -> list[dict]:
    """특정 경매 사건번호에 대한 5단계 분석 요약 카드 데이터를 생성합니다."""
    rec = prop.recommendation
    opt_bid_man = (rec.optimal_bid // 10_000) if rec else 0
    mkt_man = (rec.estimated_market_value // 10_000) if rec else 0
    profit_man = (rec.expected_net_profit // 10_000) if rec else 0
    jeonse_man = prop.official_price.jeonse_insurance_limit // 10_000

    return [
        {
            "step": "STEP 1",
            "title": "법원경매 원천 문건 파싱 (현황조사서 · 매각물건명세서)",
            "status": "완료",
            "detail": (
                f"점유자: {prop.occupant_type} ({'임차인 없음✔' if not prop.has_tenant else '임차인 있음⚠️'}) | "
                f"권리하자: {'없음(인수 0원)✔' if not prop.has_rights_defect else '인수주의⚠️'} | "
                f"미납관리비: {prop.unpaid_mgmt_fee // 10000:,}만원 ({prop.unpaid_mgmt_months}개월)"
            ),
        },
        {
            "step": "STEP 2",
            "title": "6대 부동산 플랫폼 교차 데이터 수집 & 네이버부동산 물건종류 재검증",
            "status": "완료",
            "detail": (
                f"물건종류 검증: {prop.property_type} ({prop.naver_land.verification_source or '네이버부동산·단지정보 확인'}) | "
                f"①디스코 {prop.disco.nearby_sold_price_avg // 10000:,}만 · "
                f"②국토부실거래 {prop.molit.similar_area_avg_price // 10000:,}만 · "
                f"③아실 {'재개발포함🔥' if prop.asil.is_redev_zone else '일반구역'} · "
                f"④부동산플래닛 {prop.bdsplanet.building_age_years}년차 · "
                f"⑤공시가×126% 한도 {jeonse_man:,}만 · "
                f"⑥네이버 최저호가 {prop.naver_land.asking_sale_min // 10000:,}만"
            ),
        },
        {
            "step": "STEP 3",
            "title": "4대 핵심 조건 검증 및 매력도 점수 산출",
            "status": (
                "EXCLUDED_SHARE_SALE (원천 제외)"
                if (prop.is_share_sale or prop.is_share_auction)
                else ("매력매물 선정" if prop.is_attractive else "조건 미충족 주의")
            ),
            "detail": (
                f"[EXCLUDED_SHARE_SALE] 지분매각(공유지분) 원천 제외 — 점수 계산·추천 리스트 제외 "
                f"(원 전용면적 {prop.original_exclusive_area_m2 or prop.exclusive_area_m2}㎡ | 사유: {prop.share_sale_reason or prop.share_ratio_note})"
                if (prop.is_share_sale or prop.is_share_auction)
                else (
                    f"종합 매력도 {prop.attractiveness_score}점/100점 — "
                    + (
                        "4대 핵심 조건(임차인無·소유자거주·권리무하자·관리비적정) 모두 통과!"
                        if prop.is_attractive
                        else "주의 사유: " + ", ".join(prop.rejection_reasons)
                    )
                )
            ),
        },
        {
            "step": "STEP 4",
            "title": "유사 낙찰가율 추적 기반 3단계 입찰가 & 안전마진 추천",
            "status": (
                "차단됨 (지분매각)"
                if (prop.is_share_sale or prop.is_share_auction)
                else "완료"
            ),
            "detail": (
                "🚫 지분매각(EXCLUDED_SHARE_SALE) 물건은 일반 주담대·정책대출·전세보증보험(126%) 및 추천 입찰가 시뮬레이션이 차단됩니다."
                if (prop.is_share_sale or prop.is_share_auction)
                else (
                    f"교차 추정시세 {mkt_man:,}만원 → ⭐적정 추천입찰가 {opt_bid_man:,}만원 "
                    f"(예상 낙찰확률 {rec.optimal_win_prob if rec else 0}%, 순안전마진 +{profit_man:,}만원)"
                )
            ),
        },
        {
            "step": "STEP 5",
            "title": "제미나이(Gemini) 등 생성형 AI 심층 토론 프롬프트 생성",
            "status": "완료",
            "detail": "권리/시세/입찰가 산정 근거 및 4대 핵심 토론 질문이 포함된 마크다운 텍스트 생성 완료",
        },
    ]
