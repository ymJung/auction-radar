import logging
import math
import re
from datetime import date
from typing import Any, Dict, List, Optional, Tuple
from app.config import settings
from app.models import (
    FILTER_STATUS_ACTIVE,
    FILTER_STATUS_EXCLUDED_SHARE_SALE,
    AuctionProperty,
    BidRecommendation,
    CountryHouseAuction,
    WinningBidRecord,
)

logger = logging.getLogger(__name__)

# 강남3구·용산구 핵심 프리미엄 구역 (이상치 검증 5억 가드레일 및 핵심단지 경합 보정용)
PRIME_GANGNAM_YONGSAN_DISTRICTS: Tuple[str, ...] = (
    "강남구",
    "서초구",
    "송파구",
    "용산구",
)

# 서울특별시 25개 자치구 법정동코드(앞 5자리 LAWD_CD) 매핑 — 서울 25개 자치구 전역 규제지역(투기과열지구·조정대상지역)
SEOUL_25_LAWD_TO_DISTRICT: Dict[str, str] = {
    "11110": "서울 종로구",
    "11140": "서울 중구",
    "11170": "서울 용산구",
    "11200": "서울 성동구",
    "11215": "서울 광진구",
    "11230": "서울 동대문구",
    "11260": "서울 중랑구",
    "11290": "서울 성북구",
    "11305": "서울 강북구",
    "11320": "서울 도봉구",
    "11350": "서울 노원구",
    "11380": "서울 은평구",
    "11410": "서울 서대문구",
    "11440": "서울 마포구",
    "11470": "서울 양천구",
    "11500": "서울 강서구",
    "11530": "서울 구로구",
    "11545": "서울 금천구",
    "11560": "서울 영등포구",
    "11590": "서울 동작구",
    "11620": "서울 관악구",
    "11650": "서울 서초구",
    "11680": "서울 강남구",
    "11710": "서울 송파구",
    "11740": "서울 강동구",
}

# 타 광역시와 구 명칭이 겹치는 구(중구·강서구)는 '서울' 접두어 또는 법정동코드(11xxx)와 함께 판별
SEOUL_UNIQUE_DISTRICTS: Tuple[str, ...] = (
    "종로구",
    "용산구",
    "성동구",
    "광진구",
    "동대문구",
    "중랑구",
    "성북구",
    "강북구",
    "도봉구",
    "노원구",
    "은평구",
    "서대문구",
    "마포구",
    "양천구",
    "구로구",
    "금천구",
    "영등포구",
    "동작구",
    "관악구",
    "서초구",
    "강남구",
    "송파구",
    "강동구",
)

# 하위 호환용 별칭: 서울 25개 자치구 전역 규제지역
SPECULATIVE_OVERHEATED_DISTRICTS: Tuple[str, ...] = tuple(
    d.replace("서울 ", "") for d in SEOUL_25_LAWD_TO_DISTRICT.values()
)

# 규제지역/비규제지역 LTV 정책 상수
REGULATED_FIRST_TIME_LTV = 0.70
NON_REGULATED_FIRST_TIME_LTV = 0.80
FIRST_TIME_LOAN_CAP_WON = 600_000_000

REGULATED_GENERAL_AUCTION_LTV = 0.40
NON_REGULATED_GENERAL_AUCTION_1ST_LTV = 0.70
NON_REGULATED_GENERAL_AUCTION_MAX_LTV = 0.80

# 2026 수도권·규제지역 주담대 시가 구간별 절대 상한 캡 (원)
REGULATED_TIER1_PRICE_LIMIT_WON = 1_500_000_000  # 15억 이하: 최대 6억
REGULATED_TIER1_LOAN_CAP_WON = 600_000_000
REGULATED_TIER2_PRICE_LIMIT_WON = 2_500_000_000  # 15억 초과 ~ 25억 이하: 최대 4억
REGULATED_TIER2_LOAN_CAP_WON = 400_000_000
REGULATED_TIER3_LOAN_CAP_WON = 200_000_000       # 25억 초과: 최대 2억

# 2026 스트레스 DSR 가산 기준 (수도권·규제지역 +3.0%p)
STRESS_DSR_DEFAULT_BASE_RATE = 0.042
STRESS_DSR_ADDON_RATE = 0.03
STRESS_DSR_DEFAULT_MATURITY_YEARS = 30
STRESS_DSR_RATIO_1ST = 0.40

NEWBORN_SPECIAL_PRICE_CAP_WON = 900_000_000
NEWBORN_SPECIAL_LOAN_CAP_WON = 400_000_000

POLICY_MORTGAGE_PRICE_CAP_WON = 600_000_000

WINTER_HEATING_MONTHS = frozenset({11, 12, 1, 2, 3})


def compute_regulated_mortgage_cap(
    price_basis: int,
    is_regulated: bool,
    is_officetel: bool = False,
) -> Tuple[Optional[int], str]:
    """
    2026년 수도권·규제지역 주택담보대출 시가 구간별 절대 상한 캡을 반환합니다.
    - 15억 이하: 6억 원
    - 15억 초과 ~ 25억 이하: 4억 원
    - 25억 초과: 2억 원
    비규제지역 또는 오피스텔(준주택)은 절대 상한 캡 미적용(None)을 반환합니다.
    """
    if not is_regulated or is_officetel:
        return None, "비규제/오피스텔 (절대 상한 캡 미적용)"
    if price_basis <= REGULATED_TIER1_PRICE_LIMIT_WON:
        return REGULATED_TIER1_LOAN_CAP_WON, "시가 15억 이하 (절대 상한 6억)"
    if price_basis <= REGULATED_TIER2_PRICE_LIMIT_WON:
        return REGULATED_TIER2_LOAN_CAP_WON, "시가 15억 초과~25억 이하 (절대 상한 4억)"
    return REGULATED_TIER3_LOAN_CAP_WON, "시가 25억 초과 (절대 상한 2억)"


def calculate_stress_dsr_loan_limit(
    annual_income_won: Optional[int],
    base_rate: float = STRESS_DSR_DEFAULT_BASE_RATE,
    stress_addon: float = STRESS_DSR_ADDON_RATE,
    maturity_years: int = STRESS_DSR_DEFAULT_MATURITY_YEARS,
    dsr_ratio: float = STRESS_DSR_RATIO_1ST,
) -> Optional[int]:
    """
    스트레스 DSR(+3.0%p 가산금리, 원리금균등분할상환) 기준 최대 대출 가능 한도를 산출합니다.
    annual_income_won이 미입력이거나 0 이하이면 None을 반환합니다.
    """
    if annual_income_won is None or annual_income_won <= 0:
        return None
    stress_rate = max(0.001, float(base_rate) + float(stress_addon))
    monthly_rate = stress_rate / 12.0
    total_months = max(12, int(maturity_years) * 12)
    max_monthly_payment = (float(annual_income_won) * float(dsr_ratio)) / 12.0
    pv = max_monthly_payment * (1.0 - (1.0 + monthly_rate) ** (-total_months)) / monthly_rate
    return max(0, int(round(pv, -4)))


class AuctionParsingSanityError(ValueError):
    """경매 데이터 파싱 이상치 검증(Sanity Check) 실패 시 발생하는 예외"""


def is_prime_gangnam_yongsan_zone(address: str) -> bool:
    """서울 강남3구(강남·서초·송파) 및 용산구 핵심 프리미엄 구역 여부 판별"""
    addr = address or ""
    return any(gu in addr for gu in PRIME_GANGNAM_YONGSAN_DISTRICTS)


def classify_regulation_zone(
    address: str = "",
    lawd_cd: str = "",
    bjdong_cd: str = "",
) -> Dict[str, Any]:
    """
    법정동코드(5자리 LAWD_CD / 10자리 법정동코드) 및 주소 텍스트를 기반으로
    규제지역(투기과열지구·조정대상지역) 여부를 판별합니다.
    - 서울특별시 25개 자치구 전역(법정동코드 11110~11740 / 11xxx)은 규제지역으로 분류합니다.
    """
    addr = (address or "").strip()
    raw_code = re.sub(r"\D", "", str(lawd_cd or bjdong_cd or ""))
    code5 = raw_code[:5] if len(raw_code) >= 5 else ""

    is_regulated = False
    district_name = ""

    if code5 in SEOUL_25_LAWD_TO_DISTRICT:
        is_regulated = True
        district_name = SEOUL_25_LAWD_TO_DISTRICT[code5]
    elif code5.startswith("11"):
        is_regulated = True
        district_name = "서울특별시"
    else:
        is_seoul_prefix = ("서울특별시" in addr) or ("서울시" in addr) or addr.startswith("서울 ")
        if is_seoul_prefix:
            is_regulated = True
            matched_gu = next((gu for gu in SPECULATIVE_OVERHEATED_DISTRICTS if gu in addr), "")
            district_name = f"서울 {matched_gu}".strip() if matched_gu else "서울특별시"
        else:
            matched_unique = next((gu for gu in SEOUL_UNIQUE_DISTRICTS if gu in addr), "")
            if matched_unique:
                is_regulated = True
                district_name = f"서울 {matched_unique}"

    if not district_name:
        m = re.search(r"([가-힣]+(?:특별시|광역시|특별자치시|도)?\s*[가-힣]+(?:시|군|구))", addr)
        district_name = m.group(1).strip() if m else (addr[:16] if addr else "미확인 지역")

    is_prime = is_prime_gangnam_yongsan_zone(addr) or code5 in ("11680", "11650", "11710", "11170")

    return {
        "is_regulated": is_regulated,
        "is_prime_gangnam_yongsan": is_prime,
        "zone_label": "규제지역(투기과열지구·조정대상지역)" if is_regulated else "비규제지역",
        "short_zone_label": "규제지역" if is_regulated else "비규제지역",
        "district_name": district_name,
        "lawd_cd": code5,
        "first_time_ltv": REGULATED_FIRST_TIME_LTV if is_regulated else NON_REGULATED_FIRST_TIME_LTV,
        "general_auction_ltv": REGULATED_GENERAL_AUCTION_LTV if is_regulated else NON_REGULATED_GENERAL_AUCTION_1ST_LTV,
    }


def is_speculative_overheated_zone(
    address: str,
    lawd_cd: str = "",
    bjdong_cd: str = "",
) -> bool:
    """서울 25개 자치구 전역 규제지역(투기과열지구·조정대상지역) 여부 판별"""
    return bool(classify_regulation_zone(address=address, lawd_cd=lawd_cd, bjdong_cd=bjdong_cd)["is_regulated"])


def check_auction_date_expiry(
    prop: AuctionProperty,
    reference_date: Optional[date] = None,
) -> Dict[str, Any]:
    """
    매각기일 < 기준일(오늘) 여부를 검증하여 기일이 이미 경과한 물건이 '진행중' 매력 매물로
    잘못 노출되지 않도록 경고 및 상태 갱신 필요 여부를 반환합니다.
    """
    today = reference_date or date.today()
    today_str = today.isoformat()
    raw_dt = (prop.auction_date or "").strip()
    status_str = (prop.status or "").strip()

    already_closed = bool(
        (prop.winning_bid_price and prop.winning_bid_price > 0)
        or any(k in status_str for k in ("낙찰", "매각", "종료", "취하", "기각", "취소", "변경", "연기"))
    )

    parsed_dt: Optional[date] = None
    if len(raw_dt) >= 10:
        try:
            parsed_dt = date.fromisoformat(raw_dt[:10])
        except ValueError:
            parsed_dt = None

    is_expired = bool(parsed_dt is not None and parsed_dt < today)
    days_elapsed = (today - parsed_dt).days if (is_expired and parsed_dt is not None) else 0
    needs_status_sync = bool(is_expired and not already_closed)
    recommended_status = "기일경과(최신결과 확인필요)" if needs_status_sync else (status_str or "진행중")

    warning_msg = ""
    if is_expired:
        if already_closed:
            warning_msg = (
                f"⏰ [종료/기일경과 물건] 매각기일({raw_dt})이 기준일({today_str})보다 {days_elapsed}일 경과했고 "
                f"현재 상태는 '{status_str}'입니다."
            )
        else:
            warning_msg = (
                f"⏰ [매각기일 경과 경고] 매각기일({raw_dt})이 기준일({today_str})보다 {days_elapsed}일 경과하여 "
                f"'진행중' 매력 매물 선정에서 자동 제외되었습니다. 대법원 법원경매정보에서 최신 진행 결과"
                f"(낙찰/유찰/연기/변경/취하/재매각)를 재조회해 상태를 갱신하십시오."
            )

    return {
        "is_expired": is_expired,
        "days_elapsed": days_elapsed,
        "auction_date": raw_dt,
        "reference_date": today_str,
        "already_closed": already_closed,
        "needs_status_sync": needs_status_sync,
        "recommended_status": recommended_status,
        "warning_message": warning_msg,
    }


def estimate_unpaid_mgmt_fee_accrual(
    unpaid_mgmt_fee: int,
    unpaid_mgmt_months: int = 0,
    exclusive_area_m2: float = 0.0,
    auction_date: str = "",
    reference_date: Optional[date] = None,
    settlement_months_min: int = 2,
    settlement_months_max: int = 3,
) -> Dict[str, Any]:
    """
    현황조사 시점의 미납관리비에서 단순 75%만 차감해 과소 추정되는 문제를 보완하여:
    1) 월평균 관리비 = 총 미납관리비 / 연체 개월 수 산출
    2) 잔금 납부 및 명도 예상 기간(기본 2~3개월) 추가 누적액 산출
    3) 동절기(11~3월) 포함 여부 판별 및 난방비 할증(+20%) 안내·유동성 버퍼 반영
    4) 공용부분(75% 대법원 판례 기준) 최종 인수 추산액 및 유동성 버퍼를 반환합니다.
    """
    base_fee = max(0, int(unpaid_mgmt_fee or 0))
    ratio = settings.COMMON_MGMT_FEE_ASSUMPTION_RATIO
    base_common_75 = int(round(base_fee * ratio, -4)) if base_fee > 0 else 0

    if base_fee <= 0:
        return {
            "base_unpaid_fee": 0,
            "base_unpaid_months": 0,
            "monthly_avg_fee": 0,
            "settlement_months_min": settlement_months_min,
            "settlement_months_max": settlement_months_max,
            "additional_accrual_min": 0,
            "additional_accrual_max": 0,
            "includes_winter": False,
            "winter_surcharge_estimate": 0,
            "winter_note": "",
            "base_common_75": 0,
            "projected_total_min": 0,
            "projected_total_max": 0,
            "projected_common_min": 0,
            "projected_common_max": 0,
            "assumed_common_fee": 0,
            "liquidity_buffer_common_fee": 0,
            "summary_note": "확인된 미납관리비 없음 (입찰 전 관리사무소 최종 확인 권장)",
        }

    months = int(unpaid_mgmt_months or 0)
    if months > 0:
        monthly_avg = int(round(base_fee / months, -3))
    else:
        default_unit = 300_000 if exclusive_area_m2 >= 100.0 else 170_000
        months = max(1, int(round(base_fee / default_unit)))
        monthly_avg = int(round(base_fee / months, -3))

    add_min = int(round(monthly_avg * settlement_months_min, -4))
    add_max = int(round(monthly_avg * settlement_months_max, -4))

    # 잔금·명도 진행 구간(기준일 또는 매각기일~+3개월)에 동절기(11~3월)가 포함되는지 판별
    today = reference_date or date.today()
    anchor = today
    if auction_date and len(auction_date) >= 10:
        try:
            a_dt = date.fromisoformat(auction_date[:10])
            if a_dt > today:
                anchor = a_dt
        except ValueError:
            pass

    window_months = set()
    for offset in range(0, settlement_months_max + 1):
        m_num = ((anchor.month - 1 + offset) % 12) + 1
        window_months.add(m_num)
    includes_winter = bool(window_months & WINTER_HEATING_MONTHS)
    winter_surcharge = int(round(add_max * 0.20, -4)) if includes_winter else 0
    winter_note = (
        f"❄️ 동절기(11~3월) 포함 구간으로 난방비·급탕비 할증(+20~30%, 약 +{_fmt_man(winter_surcharge)}) 가능성 반영"
        if includes_winter
        else ""
    )

    projected_total_min = base_fee + add_min
    projected_total_max = base_fee + add_max
    projected_total_with_winter = projected_total_max + winter_surcharge

    projected_common_min = int(round(projected_total_min * ratio, -4))
    projected_common_max = int(round(projected_total_max * ratio, -4))
    liquidity_buffer_common = int(round(projected_total_with_winter * ratio, -4))

    summary_note = (
        f"현황조사 시점 {_fmt_man(base_fee)}({months}개월분, 월평균 {_fmt_man(monthly_avg)}) + "
        f"잔금·명도({settlement_months_min}~{settlement_months_max}개월) 추가 누적 {_fmt_man(add_min)}~{_fmt_man(add_max)} "
        f"→ 잔금시점 총 예상 {_fmt_man(projected_total_min)}~{_fmt_man(projected_total_max)} "
        f"(공용부분 75% 인수 추산 {_fmt_man(projected_common_min)}~{_fmt_man(projected_common_max)}"
        + (
            f", 동절기 난방비 할증 버퍼 포함 {_fmt_man(liquidity_buffer_common)})"
            if includes_winter
            else ")"
        )
    )

    return {
        "base_unpaid_fee": base_fee,
        "base_unpaid_months": months,
        "monthly_avg_fee": monthly_avg,
        "settlement_months_min": settlement_months_min,
        "settlement_months_max": settlement_months_max,
        "additional_accrual_min": add_min,
        "additional_accrual_max": add_max,
        "includes_winter": includes_winter,
        "winter_surcharge_estimate": winter_surcharge,
        "winter_note": winter_note,
        "base_common_75": base_common_75,
        "projected_total_min": projected_total_min,
        "projected_total_max": projected_total_max,
        "projected_total_with_winter": projected_total_with_winter,
        "projected_common_min": projected_common_min,
        "projected_common_max": projected_common_max,
        "assumed_common_fee": projected_common_max,
        "liquidity_buffer_common_fee": liquidity_buffer_common,
        "summary_note": summary_note,
    }


def validate_property_sanity(
    address: str | AuctionProperty,
    property_type: str = "",
    exclusive_area_m2: float = 0.0,
    appraisal_price: int = 0,
    min_bid_price: int = 0,
    base_right_info: str = "",
    failed_count: Optional[int] = None,
    raise_on_error: bool = False,
    raise_on_failure: bool = False,
    estimated_market_value: int = 0,
    market_is_verified: bool = False,
    max_market_gap_ratio: float = 0.40,
) -> Tuple[bool, List[str]]:
    """
    Rule-based Validation (이상치 검증 가드레일):
    1) 서울 강남3구(강남·서초·송파)·용산구 소재 전용 59㎡ 이상 아파트(지분경매 제외)의 감정가가
       5억 원 미만으로 파싱될 경우, 입찰보증금(10~20%) 또는 유찰 차감액이 감정가로 잘못 덮어써진
       치명적 파싱 오류로 판정하여 경고를 띄우고 파이프라인 중단/재검증 플래그를 반환합니다.
    2) 최저매각가격이 감정평가액보다 큰 역전 현상을 감지합니다.
    3) 유찰 1~3회 물건의 최저매각가격이 감정가의 20% 미만으로 비정상 급락한 경우(파싱 오류 또는 극소 지분)를 감지합니다.
    4) 전용면적 대비 감정가 평당 단가가 비현실적으로 높은 상한 이상치(비강남·용산 1.2억/평 초과, 강남·용산 2.5억/평 초과)를 감지합니다.
    5) 검증된 교차 시세와 법원 감정가의 괴리율이 임계치(기본 ±40%)를 초과하면 리포트 산출 차단 및 재검증 플래그를 반환합니다.
    """
    explicit_share = False
    if isinstance(address, AuctionProperty):
        prop_obj = address
        addr = (prop_obj.address or "").strip()
        ptype = (prop_obj.property_type or "").strip()
        exclusive_area_m2 = prop_obj.exclusive_area_m2
        appraisal_price = prop_obj.appraisal_price
        min_bid_price = prop_obj.min_bid_price
        base_right_info = prop_obj.base_right_info or ""
        failed_count = prop_obj.failed_count
        explicit_share = bool(prop_obj.is_share_auction)
    else:
        addr = (address or "").strip()
        ptype = (property_type or "").strip()

    should_raise = raise_on_error or raise_on_failure
    warnings: List[str] = []
    cleaned_share_check = f"{addr} {base_right_info or ''}".replace("대지지분", "").replace("대지권지분", "")
    is_share_auction = explicit_share or ("지분" in cleaned_share_check)

    if (
        is_prime_gangnam_yongsan_zone(addr)
        and "아파트" in ptype
        and exclusive_area_m2 >= 59.0
        and not is_share_auction
        and appraisal_price < 500_000_000
    ):
        msg = (
            f"🚨 [파싱 오류 경고 · 이상치 검증(Sanity Check) 실패] 서울 강남3구(강남·서초·송파)·용산구 소재 "
            f"전용 {exclusive_area_m2}㎡ 아파트(비지분)의 감정가가 {appraisal_price:,}원(5억 원 미만)으로 비정상 파싱되었습니다. "
            f"입찰보증금(20%) 또는 유찰 차감액이 감정가로 오매핑되었을 가능성이 높으므로 재검증이 필요합니다."
        )
        warnings.append(msg)
        if should_raise:
            raise AuctionParsingSanityError(msg)

    if appraisal_price > 0 and min_bid_price > appraisal_price:
        msg = (
            f"🚨 [파싱 오류 경고] 최저매각가격({min_bid_price:,}원)이 감정평가액({appraisal_price:,}원)을 초과하여 재검증이 필요합니다."
        )
        warnings.append(msg)
        if should_raise:
            raise AuctionParsingSanityError(msg)

    if (
        appraisal_price > 0
        and min_bid_price > 0
        and failed_count is not None
        and failed_count <= 3
        and (min_bid_price / appraisal_price) < 0.20
    ):
        ratio_pct = round((min_bid_price / appraisal_price) * 100, 1)
        msg = (
            f"🚨 [파싱/지분 이상치 경고] {failed_count}회 유찰 물건의 최저매각가격({min_bid_price:,}원)이 "
            f"감정가({appraisal_price:,}원) 대비 {ratio_pct}%(20% 미만)로 비정상적으로 낮습니다. "
            f"최저가 오파싱(보증금·부분금액 혼입) 또는 극소 지분매각 가능성이 높으므로 매각물건명세서 재검증이 필수입니다."
        )
        warnings.append(msg)
        if should_raise:
            raise AuctionParsingSanityError(msg)

    # 4) 평당 감정가 상한 이상치 감지 (예: 성동구 59.8㎡ 48억 = 평당 2.65억/평 등 타 물건/광고 혼입 차단)
    if (
        appraisal_price > 0
        and exclusive_area_m2 >= 15.0
        and not is_share_auction
    ):
        pyeong = exclusive_area_m2 / 3.3058
        price_per_pyeong = appraisal_price / pyeong
        upper_cap_per_pyeong = (
            250_000_000 if is_prime_gangnam_yongsan_zone(addr) else 120_000_000
        )
        if price_per_pyeong > upper_cap_per_pyeong:
            msg = (
                f"🚨 [평당 감정가 상한 이상치 경고 · Sanity Check 실패] 전용 {exclusive_area_m2}㎡(약 {pyeong:.1f}평) 대비 "
                f"감정가({appraisal_price:,}원)가 평당 약 {int(price_per_pyeong // 10000):,}만원/평으로 "
                f"지역 허용 상한({upper_cap_per_pyeong // 10000:,}만원/평)을 초과합니다. "
                f"타 물건 금액 혼입 또는 단위 변환 오류 가능성이 높으므로 리포트 산출을 차단하고 재검증이 필수입니다."
            )
            warnings.append(msg)
            if should_raise:
                raise AuctionParsingSanityError(msg)

    # 5) 검증된 교차 시세와 법원 감정가 괴리율(±40% 초과) 이상치 감지
    if (
        appraisal_price > 0
        and estimated_market_value > 0
        and market_is_verified
        and not is_share_auction
    ):
        gap_ratio = abs(estimated_market_value - appraisal_price) / appraisal_price
        if gap_ratio > max_market_gap_ratio:
            gap_pct = round(gap_ratio * 100, 1)
            threshold_pct = int(round(max_market_gap_ratio * 100))
            msg = (
                f"🚨 [시세-감정가 괴리율 이상치 경고 · Sanity Check 실패] "
                f"교차 조회 시세({estimated_market_value:,}원)와 법원 감정가({appraisal_price:,}원)의 괴리율이 "
                f"{gap_pct}%(허용 임계치 ±{threshold_pct}% 초과)입니다. "
                f"타 단지/타 면적 시세 혼입 또는 단위 변환 오류 가능성이 높으므로 리포트 산출을 차단하고 재검증이 필요합니다."
            )
            warnings.append(msg)
            if should_raise:
                raise AuctionParsingSanityError(msg)

    return (len(warnings) == 0), warnings


def calculate_acquisition_tax_and_eviction(
    bid_or_price: int,
    property_type: str,
    exclusive_area_m2: float,
    occupant_type: str = "소유자",
) -> Tuple[int, int, float, str]:
    """
    낙찰가(또는 기준금액), 물건종류, 전용면적에 따른 실전 취득세(지방교육세·농특세 포함) 및 명도비를 산출합니다.
    - 오피스텔(준주택): 4.6% (취득세 4% + 지방교육세 0.4% + 농어촌특별세 0.2%)
    - 주택(1~3주택 기본):
      * 6억 이하: 1.1% (85㎡ 초과 시 1.3%)
      * 6억 초과 ~ 9억 이하: 세율 = (취득가액(억원) × 2/3 - 3)% + 지방교육세(본세의 10%) [+ 85㎡ 초과 시 농특세 0.2%]
      * 9억 초과: 3.3% (취득세 3.0% + 지방교육세 0.3%, 85㎡ 초과 시 농특세 0.2% 추가 -> 3.5%)
    Returns:
      (total_ancillary_cost, acquisition_tax_amount, effective_tax_rate_pct, tax_breakdown_note)
    """
    eviction_fee = 2_500_000 if occupant_type == "소유자" else 4_000_000
    is_officetel = "오피스텔" in (property_type or "")
    over_85 = exclusive_area_m2 > 85.0

    if is_officetel:
        rate_pct = 4.6
        tax_note = "오피스텔 4.6%"
    elif bid_or_price <= 600_000_000:
        rate_pct = 1.3 if over_85 else 1.1
        tax_note = f"6억이하 주택 {rate_pct:.1f}%"
    elif bid_or_price <= 900_000_000:
        eok = bid_or_price / 100_000_000.0
        base_tax_pct = max(1.0, min(3.0, (eok * 2.0 / 3.0) - 3.0))
        edu_tax_pct = base_tax_pct * 0.10
        rural_tax_pct = 0.2 if over_85 else 0.0
        rate_pct = round(base_tax_pct + edu_tax_pct + rural_tax_pct, 2)
        tax_note = f"6~9억 구간 누진 {rate_pct:.2f}%"
    else:
        rate_pct = 3.5 if over_85 else 3.3
        tax_note = f"9억초과 주택 {rate_pct:.1f}% (취득세3%+교육세0.3%)"

    # 등기/법무 부대비용 약 0.15% 가산 후 만원 단위 반올림
    acq_tax = int(round(bid_or_price * ((rate_pct + 0.15) / 100.0), -4))
    total_cost = eviction_fee + acq_tax
    return total_cost, acq_tax, rate_pct, tax_note


def get_effective_jeonse_leverage_cap(prop: AuctionProperty) -> Tuple[int, int, int, str]:
    """
    전세보증보험 한도(공시가 × 126%)와 실제 네이버부동산 시장 전세 호가를 비교하여
    실제 시장에서 세입자를 맞출 수 있는 '실효 전세 레버리지 상한선'을 반환합니다.
    (지분매각 물건은 전세보증보험 126% 시뮬레이션을 원천 차단하여 0을 반환합니다.)

    Returns:
      (effective_jeonse_cap, insurance_126_limit, market_jeonse_avg, cap_reason_note)
    """
    if prop.is_share_sale or prop.is_share_auction:
        return (
            0,
            0,
            0,
            "🚫 지분매각(EXCLUDED_SHARE_SALE) — 전세보증보험(126%) 및 전세 레버리지 시뮬레이션 원천 차단",
        )
    ins_limit = int(round(prop.official_price.official_price * settings.JEONSE_INSURANCE_RATIO, -4))
    market_jeonse = prop.naver_land.asking_jeonse_avg
    if market_jeonse > 0 and market_jeonse < ins_limit:
        return (
            market_jeonse,
            ins_limit,
            market_jeonse,
            f"시장 전세시세({_fmt_man(market_jeonse)}) 캡 적용 (보증보험 126% 한도 {_fmt_man(ins_limit)}보다 시장 전세가가 낮음)",
        )
    return (
        ins_limit,
        ins_limit,
        market_jeonse,
        f"공시가×126% 보증보험 한도({_fmt_man(ins_limit)}) 적용",
    )


def detect_abnormal_discount_and_resale_risk(prop: AuctionProperty) -> Dict[str, Any]:
    """
    감정가 대비 최저매각가격 비율(저감률)의 이상 징후(대금미납 재매각, 선순위 임차인 배당배제, 유치권 신고 등)를 감지하고,
    재매각 사건일 경우 '특별매각조건'에 따른 입찰보증금 상향(최저가의 20%~30%) 필요 현금을 산출합니다.
    (예: 수원지법 성남지원 회당 저감률 20~30% 기준 2회 유찰 시 정상 최저가는 49~64%이나, 25.6%까지 급락한 경우)
    """
    min_bid_ratio_pct = round((prop.min_bid_price / max(prop.appraisal_price, 1)) * 100.0, 1)
    dep_10 = int(round(prop.min_bid_price * 0.10, -4))
    dep_20 = int(round(prop.min_bid_price * 0.20, -4))
    dep_30 = int(round(prop.min_bid_price * 0.30, -4))

    # 감정가 대비 최저가가 45% 이하이거나, 표기된 유찰횟수(1~2회) 대비 비정상적으로 급락한 경우
    # + 사건 상태/비고/명세서에 '재매각' 또는 대금미납이 명시된 경우 자동 보증금 상향(20~30%)
    resale_text = " ".join(
        [
            prop.status or "",
            prop.base_right_info or "",
            prop.occupancy_detail or "",
            (prop.asil.asil_case_summary if prop.asil else "") or "",
        ]
    )
    is_resale_auction = any(
        kw in resale_text for kw in ("재매각", "대금미납", "잔금미납", "보증금 20%", "보증금 30%")
    )
    is_abnormal = bool(
        is_resale_auction
        or min_bid_ratio_pct <= 45.0
        or (prop.failed_count <= 2 and min_bid_ratio_pct < 48.0)
    )
    if is_resale_auction:
        if "30%" in resale_text or "3할" in resale_text:
            required_deposit_ratio = 0.30
            required_deposit_amount = dep_30
        else:
            required_deposit_ratio = 0.20
            required_deposit_amount = dep_20
    else:
        required_deposit_ratio = 0.10
        required_deposit_amount = dep_10

    warning_msg = ""
    if is_resale_auction:
        pct_lbl = int(round(required_deposit_ratio * 100))
        warning_msg = (
            f"🚨 [재매각 특별매각조건 · 입찰보증금 {pct_lbl}% 상향 필수] 이전 낙찰자 대금 미납에 따른 재매각 사건으로 "
            f"입찰보증금이 일반 10%({_fmt_man(dep_10)})가 아닌 최저가의 {pct_lbl}%({_fmt_man(required_deposit_amount)}, "
            f"법원별 20~30%: {_fmt_man(dep_20)}~{_fmt_man(dep_30)})로 상향 반영되었습니다. "
            f"입찰 당일 보증금 부족 시 입찰 무효 처리되므로 매각물건명세서 특별매각조건을 반드시 확인하십시오."
        )
    elif is_abnormal:
        warning_msg = (
            f"⚠️ [유찰 저감률 이상 징후 · 재매각/특수조건 확인 필수] 감정가({_fmt_man(prop.appraisal_price)}) 대비 최저가가 "
            f"{_fmt_man(prop.min_bid_price)}({min_bid_ratio_pct}%)로 통상 1~2회 유찰(49~64%) 수준보다 비정상적으로 낮습니다. "
            f"과거 낙찰 후 대금 미납(재매각) 또는 선순위 대항력 임차인·유치권 신고 이력이 있었을 확률이 높으며, "
            f"재매각 사건인 경우 특별매각조건으로 입찰보증금이 최저가의 10%({_fmt_man(dep_10)})가 아닌 "
            f"20%~30%({_fmt_man(dep_20)} ~ {_fmt_man(dep_30)})로 상향되므로 당일 입찰 무효 방지를 위해 매각물건명세서를 반드시 확인하십시오."
        )

    return {
        "is_resale_auction": is_resale_auction,
        "is_abnormal_low_min_bid": is_abnormal,
        "min_bid_ratio_pct": min_bid_ratio_pct,
        "required_deposit_ratio": required_deposit_ratio,
        "required_deposit_pct": int(round(required_deposit_ratio * 100)),
        "required_deposit_amount": required_deposit_amount,
        "deposit_10pct": dep_10,
        "deposit_20pct": dep_20,
        "deposit_30pct": dep_30,
        "bid_deposit_10pct": dep_10,
        "bid_deposit_20pct": dep_20,
        "bid_deposit_30pct": dep_30,
        "warning_message": warning_msg,
        "resale_deposit_warning": warning_msg,
    }


def build_hidden_risk_checklist(prop: AuctionProperty) -> List[str]:
    """
    표면적인 등기부상 인수 권리 외에 입찰 전 법원 매각물건명세서 및 현장에서 반드시 확인해야 할 3대 숨은 리스크 체크리스트를 생성합니다.
    """
    pyeong = round(prop.exclusive_area_m2 / 3.3058, 1)
    abn = detect_abnormal_discount_and_resale_risk(prop)
    checklist: List[str] = []

    if prop.is_share_auction:
        checklist.append(
            f"🚨 [최우선 확인 · 지분매각(공유지분 경매)] {prop.share_ratio_note or '전체 소유권이 아닌 일부 지분만 매각되는 특수물건입니다.'} "
            "① 매각물건명세서에서 정확한 매각 지분 비율(예: 1/2, 1/4) 확인, ② 타 공유자의 '공유자 우선매수신고권' 행사 가능성 확인, "
            "③ 일반 주담대·정책대출·전세 세팅 불가에 따른 100% 현금 조달 여부, ④ 낙찰 후 지분 협상 결렬 시 공유물분할청구소송 및 부당이득반환청구 소요 기간(1~2년) 검토 필수."
        )

    if abn["is_abnormal_low_min_bid"]:
        checklist.append(
            f"매각물건명세서 '특별매각조건(재매각)' 확인: 최저가가 감정가의 {abn['min_bid_ratio_pct']}%까지 떨어진 사유가 과거 대금 미납(재매각) 때문인지 확인 필수. "
            f"재매각이면 입찰보증금이 최저가의 10%({_fmt_man(abn['deposit_10pct'])})가 아닌 20%~30%({_fmt_man(abn['deposit_20pct'])}~{_fmt_man(abn['deposit_30pct'])})로 상향됩니다."
        )
    else:
        checklist.append(
            f"매각물건명세서 '특별매각조건' 확인: 재매각 이력 유무 및 입찰보증금 비율(일반 10% = {_fmt_man(abn['deposit_10pct'])}, 재매각 시 20~30%) 사전 확인 필수."
        )

    if prop.bdsplanet.built_year >= 2018:
        checklist.append(
            f"대지권 미등기 및 토지별도등기 확인: {prop.bdsplanet.built_year}년 준공 신축급 단지는 대지권 등기가 완료되었더라도 시행사 신탁 해지 지연 등으로 인한 "
            f"'토지별도등기'가 남아있는 경우가 있으므로 매각물건명세서 비고란 확인 필수."
        )
    else:
        checklist.append(
            "대지권 등기 및 토지별도등기 확인: 등기부등본 및 매각물건명세서 비고란의 대지권 미등기/토지별도등기 인수 조건 유무 확인."
        )

    if prop.exclusive_area_m2 >= 100.0:
        checklist.append(
            f"미납관리비 눈덩이 효과 주의 (대형 {pyeong}평형): 현재 파악된 미납관리비({_fmt_man(prop.unpaid_mgmt_fee)})는 현황조사 시점 또는 기본관리비 기준일 수 있습니다. "
            f"전용 {prop.exclusive_area_m2}㎡ 대형 평형의 동절기 난방비·커뮤니티 비용 포함 시 잔금 시점(낙찰 후 2~3개월 뒤)에는 300만~500만원 이상으로 불어날 수 있으므로, "
            f"관리사무소에 전화해 '현재 시점 공용부분 원금 기준 총 미납액(연체료 제외)'과 '소유자 입주자카드/차량등록 정지 여부'를 직접 확인하십시오."
        )
    else:
        checklist.append(
            f"미납관리비 잔금 시점 누적액 확인: 현황조사 시점 미납액({_fmt_man(prop.unpaid_mgmt_fee)}) 외에 잔금 납부일(2~3개월 뒤)까지 추가 누적될 공용부분 원금 미납액(연체료는 인수 제외) 및 단전·단수/차량등록 정지 여부를 관리사무소에 직접 탐문 필수."
        )

    return checklist


def evaluate_and_recommend(
    prop: AuctionProperty,
    history: List[WinningBidRecord],
    reference_date: Optional[date] = None,
) -> AuctionProperty:
    """
    1. 핵심 조건(임차인 없음 + 소유자 거주 중 + 권리상 하자 없음 + 지분매각 아님 + 미납관리비 리스크 체크)으로 매력 매물 필터링
    2. 6대 부동산 사이트(디스코, 국토부실거래, 아실, 부동산플래닛, 공시가격알리미 126%, 네이버부동산) 교차 가치 산정
    3. 과거 유사 물건 낙찰 추적 데이터를 기반으로 입찰가 3단계(보수/적정/공격) 및 낙찰 확률 추천
    """
    from shared.auction_utils import analyze_share_sale

    rejection_reasons: List[str] = []

    # 6대 사이트 교차 시세 산출 (Estimated Market Value) — 지분매각 괴리 판별을 위해 먼저 계산
    # ① 디스코 인근 실제 매각가 (30%) + ② 국토부 동네 실거래 평균 (40%) + ⑥ 네이버부동산 최저호가×0.96 (30%)
    disco_val = prop.disco.nearby_sold_price_avg
    molit_val = prop.molit.similar_area_avg_price
    naver_effective_val = int(prop.naver_land.asking_sale_min * 0.96)

    estimated_market_value = int(
        round((molit_val * 0.40 + disco_val * 0.30 + naver_effective_val * 0.30), -5)
    )

    # 원 전용면적 보존 (등기/건축물대장상 전체 전유부분 면적 기준)
    if prop.original_exclusive_area_m2 <= 0 and prop.exclusive_area_m2 > 0:
        prop.original_exclusive_area_m2 = prop.exclusive_area_m2

    # 조건 0 (Hard Filter): 지분매각(공유지분 경매) 원천 제외 — 점수 계산·추천 리스트·126% 시뮬레이션 즉시 차단
    share_info = analyze_share_sale(
        text=" ".join(
            [
                prop.base_right_info or "",
                prop.occupancy_detail or "",
                prop.asil.asil_case_summary or "",
                prop.share_ratio_note or "",
                prop.share_sale_snippet or "",
            ]
        ),
        address=prop.address,
        property_type=prop.property_type,
        exclusive_area_m2=prop.original_exclusive_area_m2 or prop.exclusive_area_m2,
        appraisal_price=prop.appraisal_price,
        reference_market_value=estimated_market_value,
    )
    if prop.is_share_sale or prop.is_share_auction or share_info["is_share_sale"]:
        prop.is_share_sale = True
        prop.is_share_auction = True
        prop.filter_status = FILTER_STATUS_EXCLUDED_SHARE_SALE
        reason = (
            prop.share_sale_reason
            or prop.share_ratio_note
            or str(share_info["reason"])
            or "지분매각(공유지분 경매) 물건 — 공유자 우선매수신고권 및 일반 대출·전세 불가 주의"
        )
        snippet = prop.share_sale_snippet or str(share_info["snippet"]) or (prop.base_right_info or prop.address)[:120]
        prop.share_ratio_note = prop.share_ratio_note or reason
        prop.share_sale_reason = reason
        prop.share_sale_snippet = snippet
        prop.has_rights_defect = True
        if "지분" not in (prop.base_right_info or ""):
            prop.base_right_info = f"🚨 지분매각(공유지분 경매) — {prop.share_ratio_note}"

        # 시세 매칭 보호: 일반 주담대·정책대출·전세보증보험(126%) 시뮬레이션 차단
        prop.official_price.jeonse_insurance_limit = 0
        prop.official_price.can_zero_gap_invest = False

        # Hard Filter: 점수 계산 및 추천 입찰가 생성 없이 즉시 EXCLUDED_SHARE_SALE 제외
        prop.is_attractive = False
        prop.attractiveness_score = 0
        prop.recommendation = None
        prop.rejection_reasons = [
            f"[{FILTER_STATUS_EXCLUDED_SHARE_SALE}] 지분매각(공유지분 경매) 원천 제외 ({reason})"
        ]

        logger.warning(
            "[%s] case_no=%s item_no=%s original_exclusive_area_m2=%.2f address=%s reason=%s snippet=%r",
            FILTER_STATUS_EXCLUDED_SHARE_SALE,
            prop.case_no,
            prop.item_no,
            prop.original_exclusive_area_m2 or prop.exclusive_area_m2,
            prop.address,
            prop.share_sale_reason,
            prop.share_sale_snippet,
        )
        return prop

    prop.filter_status = FILTER_STATUS_ACTIVE

    # 조건 0-B: 매각기일 경과 검증 (매각기일 < 오늘 날짜이면 '진행중' 매력 매물 선정에서 자동 제외 및 상태 갱신)
    expiry_info = check_auction_date_expiry(prop, reference_date=reference_date)
    if not prop.sanity_check_passed:
        lines.extend(
            [
                "> **🚨 [이상치 검증(Sanity Check) 실패 — 리포트 입찰 추천 차단 · 재검증 필수]**",
                "> 아래 데이터 이상치가 감지되어 입찰가 추천 및 매력도 산출이 자동 차단되었습니다. 법원 매각물건명세서 및 공식 실거래가를 재검증한 후 다시 분석해 주세요.",
            ]
        )
        for sw in prop.sanity_warnings:
            lines.append(f"> - {sw}")
        lines.append("")

    if expiry_info["is_expired"]:
        if expiry_info["needs_status_sync"]:
            prop.status = expiry_info["recommended_status"]
        rejection_reasons.append(expiry_info["warning_message"])

    # 재매각 건일 경우 입찰보증금을 20~30%로 자동 상향 반영
    resale_check_pre = detect_abnormal_discount_and_resale_risk(prop)
    if resale_check_pre["is_resale_auction"]:
        prop.bid_deposit = resale_check_pre["required_deposit_amount"]

    # 조건 1: 임차인 없음
    if prop.has_tenant:
        rejection_reasons.append("임차인 존재 (대항력/보증금 또는 명도 복잡성 리스크)")

    # 조건 2: 소유자 거주 중
    if prop.occupant_type != "소유자":
        rejection_reasons.append(f"소유자 거주 조건 미충족 (현재 점유: {prop.occupant_type})")

    # 조건 3: 권리상 하자 없음
    if (prop.has_rights_defect or prop.assumed_rights_amount > 0) and not prop.is_share_auction:
        rejection_reasons.append(
            f"권리상 인수 하자 존재 ({prop.base_right_info}, 인수금 {prop.assumed_rights_amount // 10000:,}만원)"
        )

    # 조건 4: 미납 관리비 과다 여부 확인
    if prop.unpaid_mgmt_fee > settings.MAX_ACCEPTABLE_UNPAID_MGMT_FEE:
        rejection_reasons.append(
            f"미납 관리비 과다 ({prop.unpaid_mgmt_fee // 10000:,}만원 > 허용기준 {settings.MAX_ACCEPTABLE_UNPAID_MGMT_FEE // 10000:,}만원)"
        )

    # 조건 5: 이상치 검증(Sanity Check) 가드레일 (강남3구/용산 저가 오파싱, 평당가 상한 초과, 검증 시세-감정가 ±40% 괴리 차단)
    molit_is_real = bool(
        prop.molit
        and prop.molit.total_tx_count > 0
        and "실거래 API 미연동" not in (prop.molit.recent_trend or "")
        and not (
            prop.molit.transactions
            and "감정가기준추정" in (prop.molit.transactions[0].building_name or "")
        )
    )
    naver_is_real = bool(
        prop.naver_land
        and prop.naver_land.active_listing_count > 0
        and prop.naver_land.asking_sale_min > 0
    )
    has_verified_market = molit_is_real or naver_is_real

    sanity_ok, sanity_warns = validate_property_sanity(
        address=prop.address,
        property_type=prop.property_type,
        exclusive_area_m2=prop.exclusive_area_m2,
        appraisal_price=prop.appraisal_price,
        min_bid_price=prop.min_bid_price,
        base_right_info=prop.base_right_info,
        failed_count=prop.failed_count,
        raise_on_error=False,
        estimated_market_value=estimated_market_value,
        market_is_verified=has_verified_market,
    )
    prop.sanity_check_passed = sanity_ok
    prop.sanity_warnings = sanity_warns
    if not sanity_ok:
        for sw in sanity_warns:
            rejection_reasons.append(sw)
        prop.is_attractive = False
        prop.attractiveness_score = 0
        prop.recommendation = None
        prop.rejection_reasons = rejection_reasons
        logger.warning(
            "[SANITY_CHECK_FAILED] case_no=%s item_no=%s address=%s appraisal=%s est_market=%s warnings=%s",
            prop.case_no,
            prop.item_no,
            prop.address,
            prop.appraisal_price,
            estimated_market_value,
            sanity_warns,
        )
        return prop

    # 미납 관리비 잔금·명도 시점(2~3개월) 추가 누적액 및 동절기(11~3월) 난방비 할증 버퍼 반영 (공용부분 75% 기준)
    mgmt_accrual = estimate_unpaid_mgmt_fee_accrual(
        unpaid_mgmt_fee=prop.unpaid_mgmt_fee,
        unpaid_mgmt_months=prop.unpaid_mgmt_months,
        exclusive_area_m2=prop.exclusive_area_m2,
        auction_date=prop.auction_date,
        reference_date=reference_date,
    )
    assumed_unpaid_mgmt = mgmt_accrual["liquidity_buffer_common_fee"]

    # 과거 유사 낙찰 사례 필터링 (동일 물건종류 & 무하자 중심)
    similar_cases = [
        h
        for h in history
        if h.property_type == prop.property_type and not h.has_rights_defect
    ]
    if not similar_cases:
        similar_cases = history

    if similar_cases:
        avg_market_ratio = sum(h.winning_bid_ratio_market for h in similar_cases) / len(
            similar_cases
        )
    else:
        avg_market_ratio = 84.5  # 기본 시세 대비 낙찰가율(%)

    # ③ 아실 재개발 구역도 & ④ 부동산플래닛 건물 연식 & 투기과열지구 핵심 대단지 / 고가주택 DSR 경쟁률 보정
    age_years = prop.bdsplanet.building_age_years
    # [팩트체크 방어]: 준공 20년 미만 아파트 또는 15년 미만 신축급 건물이 인접 구역 경계선/키워드 중첩으로
    # 재개발 구역(is_redev_zone=True)으로 오매핑된 경우 즉시 해제하고 비서울 지역의 서울시 전용 명칭도 교정
    is_seoul_addr = ("서울특별시" in prop.address) or prop.address.strip().startswith("서울")
    if prop.asil.is_redev_zone and (
        ("아파트" in prop.property_type and 0 < age_years < 20)
        or (0 < age_years < 15)
    ):
        prop.asil.is_redev_zone = False
        prop.asil.redev_zone_name = f"정비구역 비해당 ({prop.bdsplanet.built_year}년 준공 {age_years}년차 단지)"
        prop.asil.redev_stage = "비해당 (인접 구역 경계 중첩 배제)"
        prop.asil.asil_case_summary = (
            f"아실 지도 경계선 인접 여부와 무관하게 {prop.bdsplanet.built_year}년 준공({age_years}년차) 신축/준신축 단지로 "
            "재개발·소규모정비구역 대상이 아님 (정비구역 가산점 +2.5%p 배제)"
        )
    elif not is_seoul_addr and any(k in (prop.asil.redev_zone_name or "") for k in ("신속통합기획", "모아타운")):
        prop.asil.redev_zone_name = (
            prop.asil.redev_zone_name.replace("신속통합기획/모아타운", "정비구역")
            .replace("신속통합기획", "정비구역")
            .replace("모아타운", "소규모주택정비")
        )

    redev_adjustment = 0.0
    age_adjustment = 0.0
    prime_zone_adjustment = 0.0
    high_value_dsr_adjustment = 0.0

    if prop.asil.is_redev_zone:
        # 재개발 구역 포함 시 응찰 경쟁률 상승 반영 (+2.5%p)
        redev_adjustment = 2.5
    else:
        if age_years <= 10:
            age_adjustment = 1.5  # 신축/준신축 선호 (10년차 이내)
        elif age_years >= 20:
            age_adjustment = -2.0  # 비재개발 노후 건물 감가

    if is_prime_gangnam_yongsan_zone(prop.address) and prop.property_type == "아파트":
        # 강남3구·용산구 핵심 아파트는 실수요·현금 매수세 유입으로 시세 대비 낙찰가율이 평균보다 +3.0%p 높게 형성됨
        prime_zone_adjustment = 3.0
    elif (
        not is_prime_gangnam_yongsan_zone(prop.address)
        and prop.property_type == "아파트"
        and estimated_market_value >= 1_500_000_000
    ):
        # 비규제 고가(15억 이상)·대형 주택은 경락잔금대출 스트레스 DSR 한도 제약 및 3.3~3.5% 고율 취득세 원가 부담으로
        # 응찰자 수가 제한적(3~6명 내외)이므로 총매입원가를 낮춰 안전마진을 확보하도록 목표 낙찰가율 하향 보정
        high_value_dsr_adjustment = -1.8 if prop.exclusive_area_m2 >= 100.0 else -1.2

    target_market_ratio = (
        avg_market_ratio
        + redev_adjustment
        + age_adjustment
        + prime_zone_adjustment
        + high_value_dsr_adjustment
    )

    # 적정 입찰가 계산 (시세 × 목표 낙찰가율 - 인수 예상 미납관리비)
    raw_optimal_bid = int(estimated_market_value * (target_market_ratio / 100.0)) - assumed_unpaid_mgmt
    # 최저매각가격의 101.5% 이상이어야 유효 입찰 및 경쟁력 확보
    floor_bid = int(prop.min_bid_price * 1.015)
    optimal_bid = int(round(max(raw_optimal_bid, floor_bid), -5))

    # 보수적(안정 마진형) 입찰가 & 공격적(낙찰 최우선형) 입찰가
    conservative_bid = int(round(max(prop.min_bid_price * 1.005, optimal_bid * 0.955), -5))
    aggressive_bid = int(round(optimal_bid * 1.045, -5))

    # 소유자 명도 협의금(이사비) + 낙찰가 구간별 실전 취득세(1.1% ~ 3.3%/3.5%, 오피스텔 4.6%) 산출
    total_ancillary_cost, acquisition_tax_est, eff_tax_rate, tax_note = (
        calculate_acquisition_tax_and_eviction(
            bid_or_price=optimal_bid,
            property_type=prop.property_type,
            exclusive_area_m2=prop.exclusive_area_m2,
            occupant_type=prop.occupant_type,
        )
    )

    # ⑤ 공시가격알리미 전세보증보험 한도 (공시가 × 126%) 및 ⑥ 네이버 시장 전세가 비교 (실효 전세 상한선)
    effective_jeonse_cap, jeonse_limit, market_jeonse_avg, jeonse_cap_note = (
        get_effective_jeonse_leverage_cap(prop)
    )
    prop.official_price.jeonse_insurance_limit = jeonse_limit
    # 실제 무피 투자 가능 여부는 '보증보험 126% 한도'와 '시장 전세 시세' 둘 다 적정 입찰가 이상이어야 성립 (지분매각은 단독 임대 불가이므로 무조건 False)
    prop.official_price.can_zero_gap_invest = (
        (not prop.is_share_auction) and (optimal_bid <= effective_jeonse_cap)
    )

    # 예상 순수익(안전마진) = 추정 시세 - 적정 입찰가 - 인수 미납관리비 - 명도/취득세 비용
    expected_net_profit = (
        estimated_market_value - optimal_bid - assumed_unpaid_mgmt - total_ancillary_cost
    )

    if expected_net_profit < 15_000_000 and not prop.asil.is_redev_zone:
        rejection_reasons.append(
            f"실익 부족 (미납관리비·명도비·취득세 차감 후 안전마진 {expected_net_profit // 10000:,}만원)"
        )

    prop.is_attractive = len(rejection_reasons) == 0
    prop.rejection_reasons = rejection_reasons

    # 미납관리비 누적 추산 및 동절기 난방비 할증 안내 보강
    if prop.unpaid_mgmt_fee > 0 and "월평균" not in (prop.unpaid_mgmt_note or ""):
        winter_suffix = f" · {mgmt_accrual['winter_note']}" if mgmt_accrual["includes_winter"] else ""
        prop.unpaid_mgmt_note = (
            f"{prop.unpaid_mgmt_note} "
            f"[잔금·명도 누적 추산: {mgmt_accrual['summary_note']}{winter_suffix}]"
        ).strip()
    # 대형 평형(전용 100㎡ 이상) 미납관리비 눈덩이 효과 안내 보강
    if prop.exclusive_area_m2 >= 100.0 and "눈덩이" not in (prop.unpaid_mgmt_note or ""):
        prop.unpaid_mgmt_note = (
            f"{prop.unpaid_mgmt_note} "
            f"[⚠️ 대형 평형 관리비 눈덩이 주의: 현황조사 시점 미납액 외 동절기 난방비·커뮤니티 비용·연체료 누적 시 "
            f"잔금 시점(낙찰 후 2~3개월 뒤) 300만~500만원 이상으로 불어날 수 있으므로 입찰 전 관리사무소에 '공용부분 원금 기준 총 미납액' 및 '입주자카드/차량등록 정지 여부' 필수 확인]"
        ).strip()

    # 입찰가 산정 근거 요약 생성
    total_adj = (
        redev_adjustment + age_adjustment + prime_zone_adjustment + high_value_dsr_adjustment
    )
    zone_tag = " · 규제지역(강남3구/용산) 핵심단지 경합(+3.0%p)" if prime_zone_adjustment > 0 else ""
    dsr_tag = (
        f" · 고가·대형주택 경락대출 DSR 한도 및 취득세(3.3~3.5%) 원가 부담 반영({high_value_dsr_adjustment:+.1f}%p)"
        if high_value_dsr_adjustment < 0
        else ""
    )
    total_acquisition_cost = optimal_bid + assumed_unpaid_mgmt + total_ancillary_cost
    rationale = [
        f"① 디스코 인근 실매각가({disco_val // 10000:,}만) · ② 국토부 동네 실거래 평균({molit_val // 10000:,}만) · ⑥ 네이버 최저호가({prop.naver_land.asking_sale_min // 10000:,}만) 교차 분석 → 기준 시세 {estimated_market_value // 10000:,}만원 산출",
        f"과거 유사 조건({prop.property_type}·소유자점유·무하자) {len(similar_cases)}건 평균 시세대비 낙찰가율 {avg_market_ratio:.1f}% 적용",
        f"④ 부동산플래닛 건물 연식 {age_years}년차({prop.bdsplanet.age_condition_grade}) · ③ 아실 정비구역({prop.asil.redev_zone_name}){zone_tag}{dsr_tag} 보정 ({total_adj:+.1f}%p → 시세 대비 목표 낙찰가율 { round((optimal_bid / max(estimated_market_value, 1)) * 100, 1) }%)",
        f"미납 관리비 공용분 인수 추산액 {assumed_unpaid_mgmt // 10000:,}만원 + 취득세·법무·명도비 {total_ancillary_cost // 10000:,}만원({tax_note} 기준 취득세·법무 약 {acquisition_tax_est // 10000:,}만 + 명도비) 선제 차감 → 총매입원가 약 {total_acquisition_cost // 10000:,}만원 (순안전마진 +{expected_net_profit // 10000:,}만원)",
    ]

    abnormal_info = detect_abnormal_discount_and_resale_risk(prop)
    if abnormal_info["is_abnormal_low_min_bid"]:
        rationale.append(abnormal_info["resale_deposit_warning"])
    if not prop.sanity_check_passed:
        lines.extend(
            [
                "> **🚨 [이상치 검증(Sanity Check) 실패 — 리포트 입찰 추천 차단 · 재검증 필수]**",
                "> 아래 데이터 이상치가 감지되어 입찰가 추천 및 매력도 산출이 자동 차단되었습니다. 법원 매각물건명세서 및 공식 실거래가를 재검증한 후 다시 분석해 주세요.",
            ]
        )
        for sw in prop.sanity_warnings:
            lines.append(f"> - {sw}")
        lines.append("")

    if expiry_info["is_expired"]:
        rationale.insert(0, expiry_info["warning_message"])
    if prop.is_share_auction:
        rationale.insert(
            0,
            f"🚨 [지분매각(공유지분 경매) 경고] {prop.share_ratio_note} — "
            "전체(100%) 소유권 매각이 아니므로 감정가·최저가가 낮다고 '초저가 급매물'로 오인해서는 안 됩니다. "
            "일반 주담대·정책대출·전세 세팅이 원천 불가하며, 공유자 우선매수신고권 및 공유물분할소송 할인율(지분 환산가 대비 추가 15~30% 할인)을 반드시 반영해야 합니다.",
        )
    if not prop.sanity_check_passed:
        for sw in prop.sanity_warnings:
            rationale.insert(0, sw)

    if prop.is_share_auction:
        rationale.append(
            "🚫 [지분매각 전세 세팅 불가] 단독 사용·수익권이 없는 공유지분 물건이므로 전세 임대 및 공시가×126% 전세보증보험 무피 레버리지 세팅은 원천 불가능합니다."
        )
    elif prop.official_price.can_zero_gap_invest:
        rationale.append(
            f"⑤ 공시가×126% 보증보험 한도({jeonse_limit // 10000:,}만원) 및 시장 전세호가({market_jeonse_avg // 10000:,}만원) 기준 실효 전세상한({effective_jeonse_cap // 10000:,}만원) 이내 입찰가로 전세 레버리지 무피/초소액 세팅 가능!"
        )
    else:
        gap = max(0, optimal_bid + assumed_unpaid_mgmt + total_ancillary_cost - effective_jeonse_cap) // 10000
        if market_jeonse_avg > 0 and market_jeonse_avg < jeonse_limit:
            rationale.append(
                f"⑤ 공시가×126% 보증보험 상한은 {jeonse_limit // 10000:,}만원이나 실제 시장 전세시세({market_jeonse_avg // 10000:,}만원)가 더 낮으므로, 실효 전세 레버리지 상한({effective_jeonse_cap // 10000:,}만원) 적용 시 부대비용 포함 실투입 갭 약 {gap:,}만원 필요"
            )
        else:
            rationale.append(
                f"⑤ 전세보증보험 한도(공시가×126% = {jeonse_limit // 10000:,}만원) 대비 부대비용 포함 실투입 갭 약 {gap:,}만원 예상"
            )

    optimal_ratio_appraisal = round((optimal_bid / prop.appraisal_price) * 100, 1)
    optimal_ratio_market = round((optimal_bid / estimated_market_value) * 100, 1)

    prop.recommendation = BidRecommendation(
        conservative_bid=conservative_bid,
        conservative_win_prob=42.0,
        optimal_bid=optimal_bid,
        optimal_win_prob=73.5,
        optimal_ratio_to_appraisal=optimal_ratio_appraisal,
        optimal_ratio_to_market=optimal_ratio_market,
        aggressive_bid=aggressive_bid,
        aggressive_win_prob=89.0,
        estimated_market_value=estimated_market_value,
        assumed_unpaid_mgmt_fee=assumed_unpaid_mgmt,
        estimated_eviction_and_tax=total_ancillary_cost,
        expected_net_profit=expected_net_profit,
        similar_cases_count=len(similar_cases),
        rationale=rationale,
    )

    # 종합 매력도 점수 (0~100점) 계산
    score = 50
    if not prop.has_tenant and prop.occupant_type == "소유자":
        score += 18  # 소유자 직접 거주 & 임차인 없음 (명도 깔끔)
    else:
        score -= 25

    if not prop.has_rights_defect and prop.assumed_rights_amount == 0:
        score += 15  # 권리상 하자 없음
    else:
        score -= 30

    if prop.unpaid_mgmt_fee <= 1_500_000:
        score += 5
    elif prop.unpaid_mgmt_fee > 5_000_000:
        score -= 10

    if prop.asil.is_redev_zone:
        score += 7  # 재개발 구역 호재
    if prop.official_price.can_zero_gap_invest:
        score += 6  # 전세보증보험 126% 한도 내 레버리지 매력
    if expected_net_profit >= 50_000_000:
        score += 6
    elif expected_net_profit >= 30_000_000:
        score += 4

    if prop.is_share_auction:
        score = min(score - 35, 30)
    if not prop.sanity_check_passed:
        score = min(score - 30, 35)

    prop.attractiveness_score = max(5, min(99, score))
    return prop


def simulate_bid_for_property(
    prop: AuctionProperty,
    bid_amount: int,
) -> Dict[str, Any]:
    """사용자 지정 입찰가에 대한 예상 낙찰 확률 및 순마진 시뮬레이션 (지분매각 물건은 시뮬레이션 원천 차단)"""
    if prop.is_share_sale or prop.is_share_auction:
        return {
            "case_no": prop.case_no,
            "bid_amount": bid_amount,
            "excluded": True,
            "simulation_blocked": True,
            "filter_status": FILTER_STATUS_EXCLUDED_SHARE_SALE,
            "is_share_sale": True,
            "jeonse_insurance_limit_126": 0,
            "self_capital_with_jeonse_leverage": bid_amount,
            "share_sale_reason": prop.share_sale_reason or prop.share_ratio_note,
            "share_sale_snippet": prop.share_sale_snippet,
            "verdict": "🚫 [EXCLUDED_SHARE_SALE] 지분매각 물건은 일반 입찰·대출·전세보증보험(126%) 시뮬레이션이 차단됩니다.",
        }

    rec = prop.recommendation
    if not rec:
        return {}

    # 로지스틱 곡선 기반 낙찰 확률 추정 (optimal_bid에서 ~73.5%)
    diff_ratio = (bid_amount - rec.optimal_bid) / max(rec.estimated_market_value, 1)
    # diff_ratio가 +4.5%일 때 ~89%, -4.5%일 때 ~42%
    k = 26.0
    x0 = -0.038
    win_prob = 100.0 / (1.0 + math.exp(-k * (diff_ratio - x0)))
    win_prob = round(max(3.0, min(98.5, win_prob)), 1)

    sim_ancillary_cost, _, _, _ = calculate_acquisition_tax_and_eviction(
        bid_or_price=bid_amount,
        property_type=prop.property_type,
        exclusive_area_m2=prop.exclusive_area_m2,
        occupant_type=prop.occupant_type,
    )
    net_profit = (
        rec.estimated_market_value
        - bid_amount
        - rec.assumed_unpaid_mgmt_fee
        - sim_ancillary_cost
    )
    effective_jeonse_cap, jeonse_limit, market_jeonse_avg, _ = get_effective_jeonse_leverage_cap(prop)
    self_capital_needed = max(
        0,
        bid_amount + rec.assumed_unpaid_mgmt_fee + sim_ancillary_cost - effective_jeonse_cap,
    )

    if win_prob >= 80 and net_profit > 20_000_000:
        verdict = "낙찰 유력 & 안전마진 확보 (적극 추천 구간)"
    elif win_prob >= 60 and net_profit >= 30_000_000:
        verdict = "최적 균형 구간 (수익률·낙찰확률 동시 충족)"
    elif net_profit < 10_000_000:
        verdict = "고가 입찰 주의 (미납관리비·명도비 차감 후 실익 낮음)"
    else:
        verdict = "보수적 입찰 (수익률은 높으나 패찰 가능성 존재)"

    return {
        "case_no": prop.case_no,
        "bid_amount": bid_amount,
        "ratio_to_appraisal": round((bid_amount / prop.appraisal_price) * 100, 1),
        "ratio_to_market": round((bid_amount / rec.estimated_market_value) * 100, 1),
        "estimated_win_probability": win_prob,
        "expected_net_profit": net_profit,
        "assumed_unpaid_mgmt_fee": rec.assumed_unpaid_mgmt_fee,
        "jeonse_insurance_limit_126": jeonse_limit,
        "self_capital_with_jeonse_leverage": self_capital_needed,
        "verdict": verdict,
    }


def _fmt_man(amount_won: int) -> str:
    """만원/억 단위 간단 포맷 헬퍼"""
    sign = "-" if amount_won < 0 else ""
    val = abs(amount_won)
    man = val // 10_000
    eok = man // 10_000
    rem = man % 10_000
    if eok > 0 and rem > 0:
        return f"{sign}{eok}억 {rem:,}만원"
    if eok > 0:
        return f"{sign}{eok}억원"
    return f"{sign}{man:,}만원"


def simulate_historical_winning_record(
    record: WinningBidRecord,
    history: List[WinningBidRecord],
) -> WinningBidRecord:
    """
    과거 낙찰 완료된 매물에 대해:
    1. 당시 기준 시스템이 제시한 추천 입찰가(보수 / 적정 / 공격) 산출
    2. 제시된 입찰가로 만약 낙찰되었다면 얼마나 이득(순수익)이었는지 & 실제 1등 낙찰자의 순수익은 얼마였는지 계산
    3. 실제 2등(차순위 입찰자)과의 가격 차이(1등 vs 2등, 제시가 vs 2등, 제시가 vs 1등)를 시뮬레이션
    """
    # 1. 공용 미납관리비 인수액 및 명도/취득세 부대비용 산출
    assumed_unpaid_mgmt = int(
        round(record.unpaid_mgmt_fee * settings.COMMON_MGMT_FEE_ASSUMPTION_RATIO, -4)
    )
    eviction_fee = 2_500_000 if record.occupant_type == "소유자" else 4_000_000
    acquisition_tax_est = int(round(record.min_bid_price * 0.013, -4))
    total_ancillary_cost = eviction_fee + acquisition_tax_est

    # 2. 차순위(2등) 입찰가가 미입력(0)인 경우 합리적 기본값 보정
    if record.second_bid_price <= 0:
        est_second = int(round(record.winning_bid_price * 0.976, -5))
        record.second_bid_price = max(record.min_bid_price + 1_000_000, est_second)

    # 3. 당시 유사 사례(자기 자신 제외 leave-one-out) 평균 시세대비 낙찰가율 산출
    similar_peers = [
        h
        for h in history
        if h.case_no != record.case_no
        and h.property_type == record.property_type
        and not h.has_rights_defect
    ]
    if not similar_peers:
        similar_peers = [h for h in history if h.case_no != record.case_no]

    if similar_peers:
        avg_market_ratio = sum(h.winning_bid_ratio_market for h in similar_peers) / len(
            similar_peers
        )
    else:
        avg_market_ratio = 85.5

    # 아실 재개발 구역 & 부동산플래닛 연식 보정
    redev_adj = 2.5 if record.is_redev_zone else 0.0
    age_adj = 0.0
    if not record.is_redev_zone:
        if record.building_age_years <= 7:
            age_adj = 1.5
        elif record.building_age_years >= 20:
            age_adj = -2.0

    target_market_ratio = avg_market_ratio + redev_adj + age_adj

    raw_optimal_bid = (
        int(record.market_value_at_bid * (target_market_ratio / 100.0))
        - assumed_unpaid_mgmt
    )
    floor_bid = int(record.min_bid_price * 1.015)
    suggested_optimal = int(round(max(raw_optimal_bid, floor_bid), -5))
    suggested_conservative = int(
        round(max(record.min_bid_price * 1.005, suggested_optimal * 0.955), -5)
    )
    suggested_aggressive = int(round(suggested_optimal * 1.045, -5))

    # 4. 순수익(얼마나 이득이었는지) 계산: 시세 - 입찰가 - 인수관리비 - 명도/취득세
    net_cost_deduction = assumed_unpaid_mgmt + total_ancillary_cost
    suggested_opt_profit = (
        record.market_value_at_bid - suggested_optimal - net_cost_deduction
    )
    suggested_cons_profit = (
        record.market_value_at_bid - suggested_conservative - net_cost_deduction
    )
    suggested_agg_profit = (
        record.market_value_at_bid - suggested_aggressive - net_cost_deduction
    )
    actual_winner_profit = (
        record.market_value_at_bid - record.winning_bid_price - net_cost_deduction
    )
    profit_diff_vs_actual = suggested_opt_profit - actual_winner_profit

    # 5. 2등(차순위) 및 1등과의 격차 계산
    gap_1st_2nd = record.winning_bid_price - record.second_bid_price
    gap_1st_2nd_ratio = round(
        (gap_1st_2nd / max(record.appraisal_price, 1)) * 100, 1
    )
    gap_sugg_1st = suggested_optimal - record.winning_bid_price
    gap_sugg_2nd = suggested_optimal - record.second_bid_price

    win_opt = suggested_optimal >= record.winning_bid_price
    beat_2nd_opt = suggested_optimal >= record.second_bid_price
    win_agg = suggested_aggressive >= record.winning_bid_price

    if win_opt:
        badge = "🎯 제시 적정가로 1등 낙찰 성공"
        verdict = (
            f"제시 적정가({_fmt_man(suggested_optimal)})가 실제 1등({_fmt_man(record.winning_bid_price)})보다 "
            f"+{_fmt_man(gap_sugg_1st)} 높아 1등 낙찰! 낙찰 시 순수익 +{_fmt_man(suggested_opt_profit)} 이득 "
            f"(2등 {_fmt_man(record.second_bid_price)}과는 +{_fmt_man(gap_sugg_2nd)} 차이)"
        )
    elif beat_2nd_opt:
        badge = "⚡ 2등 제침 · 1등과 근소차 (공격형 1등)"
        verdict = (
            f"제시 적정가({_fmt_man(suggested_optimal)})로 만약 낙찰되었다면 순수익 +{_fmt_man(suggested_opt_profit)} 이득 "
            f"(실제 1등보다 +{_fmt_man(profit_diff_vs_actual)} 더 이득). 실제 2등({_fmt_man(record.second_bid_price)})은 "
            f"+{_fmt_man(gap_sugg_2nd)} 차이로 이겼고, 1등({_fmt_man(record.winning_bid_price)})이 2등보다 "
            f"{_fmt_man(gap_1st_2nd)} 더 써서 낙찰됨 (제시 공격형 {_fmt_man(suggested_aggressive)} 입찰 시 1등 낙찰, 순수익 +{_fmt_man(suggested_agg_profit)})"
        )
    elif win_agg:
        badge = "🔥 공격형 제시가로 1등 낙찰 구간"
        verdict = (
            f"제시 적정가({_fmt_man(suggested_optimal)}) 낙찰 가정 시 순수익 +{_fmt_man(suggested_opt_profit)} 이득. "
            f"실제 현장 경합(응찰 {record.bidders_count}명)으로 2등({_fmt_man(record.second_bid_price)})과 "
            f"{_fmt_man(abs(gap_sugg_2nd))} 차이였으며, 1등은 2등보다 {_fmt_man(gap_1st_2nd)} 높게 써서 낙찰 "
            f"(공격형 제시가 {_fmt_man(suggested_aggressive)} 투입 시 1등 낙찰)"
        )
    else:
        badge = "🛡 과열 입찰 방어 (고가낙찰 주의)"
        verdict = (
            f"제시 적정가({_fmt_man(suggested_optimal)}) 낙찰 가정 시 순수익 +{_fmt_man(suggested_opt_profit)} 이득이나, "
            f"실제 1등({_fmt_man(record.winning_bid_price)})이 과열 입찰하여 실익이 +{_fmt_man(actual_winner_profit)}으로 축소됨 "
            f"(1등과 2등 차이 {_fmt_man(gap_1st_2nd)})"
        )

    record.suggested_conservative_bid = suggested_conservative
    record.suggested_optimal_bid = suggested_optimal
    record.suggested_aggressive_bid = suggested_aggressive
    record.suggested_optimal_ratio_appraisal = round(
        (suggested_optimal / max(record.appraisal_price, 1)) * 100, 1
    )
    record.suggested_optimal_ratio_market = round(
        (suggested_optimal / max(record.market_value_at_bid, 1)) * 100, 1
    )
    record.assumed_unpaid_mgmt_fee = assumed_unpaid_mgmt
    record.estimated_eviction_and_tax = total_ancillary_cost
    record.suggested_optimal_net_profit = suggested_opt_profit
    record.suggested_conservative_net_profit = suggested_cons_profit
    record.suggested_aggressive_net_profit = suggested_agg_profit
    record.actual_winner_net_profit = actual_winner_profit
    record.profit_diff_vs_actual = profit_diff_vs_actual
    record.gap_1st_to_2nd_price = gap_1st_2nd
    record.gap_1st_to_2nd_ratio = gap_1st_2nd_ratio
    record.gap_suggested_to_1st = gap_sugg_1st
    record.gap_suggested_to_2nd = gap_sugg_2nd
    record.would_win_with_optimal = win_opt
    record.would_beat_2nd_with_optimal = beat_2nd_opt
    record.would_win_with_aggressive = win_agg
    record.simulation_badge = badge
    record.simulation_verdict = verdict
    return record


def enrich_winning_history_with_simulations(
    history: List[WinningBidRecord],
) -> List[WinningBidRecord]:
    """전체 과거 낙찰 히스토리 리스트에 대해 제시 낙찰가·이득·2등 격차 시뮬레이션을 일괄 수행"""
    return [simulate_historical_winning_record(h, history) for h in history]


def simulate_custom_bid_on_history(
    record: WinningBidRecord,
    bid_amount: int,
    history: List[WinningBidRecord] | None = None,
) -> Dict[str, int | float | str | bool]:
    """
    과거 낙찰 매물에 대해 특정 입찰가(제시 적정가 또는 사용자 지정 금액)로 입찰했을 때:
    - 낙찰되었을지 여부 (1등 낙찰 / 2등 차순위 패찰 / 3등 이하 패찰)
    - 만약 이 금액으로 낙찰되었다면 얼마나 이득(순수익)이었는지
    - 당시 1등 낙찰가 및 2등(차순위) 입찰가와 각각 얼마 차이가 났는지 시뮬레이션
    """
    if record.suggested_optimal_bid == 0:
        record = simulate_historical_winning_record(record, history or [record])

    net_deduction = record.assumed_unpaid_mgmt_fee + record.estimated_eviction_and_tax
    simulated_net_profit = record.market_value_at_bid - bid_amount - net_deduction

    gap_vs_1st = bid_amount - record.winning_bid_price
    gap_vs_2nd = bid_amount - record.second_bid_price

    if bid_amount >= record.winning_bid_price:
        simulated_rank = 1
        is_winner = True
        rank_label = "🏆 1등 낙찰 성공! (실제 1등·2등 모두 제침)"
        detail_msg = (
            f"투입가 {_fmt_man(bid_amount)}으로 입찰 시 실제 1등({_fmt_man(record.winning_bid_price)})을 "
            f"+{_fmt_man(gap_vs_1st)} 차이로 누르고 단독 1등 낙찰! "
            f"실제 2등({_fmt_man(record.second_bid_price)})과는 +{_fmt_man(gap_vs_2nd)} 차이이며, "
            f"모든 비용 차감 후 순수익(이득)은 +{_fmt_man(simulated_net_profit)}입니다."
        )
    elif bid_amount >= record.second_bid_price:
        simulated_rank = 2
        is_winner = False
        rank_label = "🥈 아깝게 2등(차순위) 패찰 (기존 2등은 제침)"
        detail_msg = (
            f"투입가 {_fmt_man(bid_amount)}은 실제 2등({_fmt_man(record.second_bid_price)})보다 "
            f"+{_fmt_man(gap_vs_2nd)} 높았으나, 실제 1등({_fmt_man(record.winning_bid_price)})보다 "
            f"{_fmt_man(abs(gap_vs_1st))} 부족해 아깝게 2등 기록. "
            f"만약 이 금액에 낙찰되었다면 순수익(이득)은 +{_fmt_man(simulated_net_profit)}이었을 물건입니다."
        )
    else:
        simulated_rank = 3
        is_winner = False
        rank_label = "🛡 3등 이하 보수적 패찰 (안전마진 우선)"
        detail_msg = (
            f"투입가 {_fmt_man(bid_amount)}은 실제 2등({_fmt_man(record.second_bid_price)})보다 "
            f"{_fmt_man(abs(gap_vs_2nd))} 낮고, 1등({_fmt_man(record.winning_bid_price)})보다는 "
            f"{_fmt_man(abs(gap_vs_1st))} 낮아 패찰. "
            f"만약 이 금액에 낙찰되었다면 순수익(이득)은 +{_fmt_man(simulated_net_profit)}이었습니다."
        )

    return {
        "case_no": record.case_no,
        "region_name": record.region_name,
        "property_type": record.property_type,
        "bid_amount": bid_amount,
        "ratio_to_appraisal": round(
            (bid_amount / max(record.appraisal_price, 1)) * 100, 1
        ),
        "ratio_to_market": round(
            (bid_amount / max(record.market_value_at_bid, 1)) * 100, 1
        ),
        "is_winner": is_winner,
        "simulated_rank": simulated_rank,
        "rank_label": rank_label,
        "simulated_net_profit": simulated_net_profit,
        "suggested_optimal_bid": record.suggested_optimal_bid,
        "suggested_optimal_net_profit": record.suggested_optimal_net_profit,
        "actual_winning_bid_price": record.winning_bid_price,
        "actual_winner_net_profit": record.actual_winner_net_profit,
        "second_bid_price": record.second_bid_price,
        "gap_1st_to_2nd_price": record.gap_1st_to_2nd_price,
        "gap_1st_to_2nd_ratio": record.gap_1st_to_2nd_ratio,
        "gap_vs_1st": gap_vs_1st,
        "gap_vs_2nd": gap_vs_2nd,
        "assumed_unpaid_mgmt_fee": record.assumed_unpaid_mgmt_fee,
        "estimated_eviction_and_tax": record.estimated_eviction_and_tax,
        "detail_message": detail_msg,
    }


FUNDING_STRATEGY_CATALOG: Dict[str, Dict[str, Any]] = {
    "newborn_special": {
        "id": "newborn_special",
        "name": "👶 신생아 특례 디딤돌 대출",
        "short_name": "신생아특례대출",
        "category": "정책·실거주",
        "summary": "2년 내 출산·입양 가구 대상 저금리(1~3%대) 정책모기지 (낙찰예상가·KB/부동산원 시세 모두 9억 이하 · 전용 85㎡ 이하 · 최대 4억 한도 · 소득/순자산 요건 필수)",
    },
    "first_time_buyer": {
        "id": "first_time_buyer",
        "name": "🏡 생애최초 주택구입 대출 (규제 70% · 비규제 80%)",
        "short_name": "생애최초대출",
        "category": "정책·실거주",
        "summary": "세대원 전원 무주택 생애최초 구입자 LTV 우대 (규제지역 70% / 비규제 80% · 최대 6억 캡) 및 생애최초 취득세 감면(최대 200~300만원)",
    },
    "auction_balance_loan": {
        "id": "auction_balance_loan",
        "name": "⚖️ 경매 경락잔금대출 (규제 40% · 비규제 70~80%)",
        "short_name": "경락잔금대출",
        "category": "경매전용·레버리지",
        "summary": "경매 낙찰자 전용 잔금대출 (규제지역 무주택·1주택처분조건 LTV 40% / 비규제 70~80%, 소유권 이전과 동시 실행)",
    },
    "jeonse_126_leverage": {
        "id": "jeonse_126_leverage",
        "name": "💎 전세보증보험(126%) 세팅 무피·초소액 갭투자",
        "short_name": "전세126%레버리지",
        "category": "임대·레버리지",
        "summary": "공시가격 × 126% 전세보증보험 가입 한도에 맞춘 임차인 전세금으로 낙찰 잔금을 상환하는 유동성 극대화 전략",
    },
    "policy_mortgage": {
        "id": "policy_mortgage",
        "name": "🏛️ 특례보금자리론 · 일반 디딤돌 정책모기지",
        "short_name": "보금자리론·디딤돌",
        "category": "정책·실거주",
        "summary": "무주택·1주택 실수요자 대상 장기 고정금리 정책금융 (보금자리론 6억 이하·LTV 70%, 디딤돌 5~6억 이하·전용 85㎡ 이하)",
    },
    "short_term_flipping": {
        "id": "short_term_flipping",
        "name": "🔄 단기 매도(플리핑) · 매매사업자 유동성 회수",
        "short_name": "단기매도·사업자",
        "category": "단기차익·사업자",
        "summary": "단기 경락잔금 레버리지 + 빠른 명도·상품화 후 3~6개월 내 시세 매도로 자금 회전율을 극대화하는 전략",
    },
}

DEFAULT_FUNDING_STRATEGIES: List[str] = [
    "newborn_special",
    "first_time_buyer",
    "auction_balance_loan",
    "jeonse_126_leverage",
]


def parse_strategy_list(strategies_raw: Optional[Any]) -> List[str]:
    """
    클라이언트/API에서 전달된 전략 목록(리스트 또는 쉼표 구분 문자열)을 정규화합니다.
    - None 이면 기본 핵심 전략(신생아특례, 생애최초, 경락잔금대출, 전세126%레버리지)을 반환합니다.
    - 'none' 또는 빈 리스트가 명시되면 빈 리스트를 반환합니다.
    - 'all' 이면 전체 전략을 반환합니다.
    """
    if strategies_raw is None:
        return list(DEFAULT_FUNDING_STRATEGIES)
    if isinstance(strategies_raw, str):
        cleaned = strategies_raw.strip()
        if not cleaned:
            return list(DEFAULT_FUNDING_STRATEGIES)
        if cleaned.lower() == "none":
            return []
        if cleaned.lower() == "all":
            return list(FUNDING_STRATEGY_CATALOG.keys())
        items = [s.strip() for s in cleaned.split(",") if s.strip()]
    elif isinstance(strategies_raw, (list, tuple, set)):
        items = [str(s).strip() for s in strategies_raw if str(s).strip()]
        if not items:
            return []
        if "all" in [i.lower() for i in items]:
            return list(FUNDING_STRATEGY_CATALOG.keys())
        if "none" in [i.lower() for i in items]:
            return []
    else:
        return list(DEFAULT_FUNDING_STRATEGIES)

    valid = [k for k in items if k in FUNDING_STRATEGY_CATALOG]
    return valid


def evaluate_funding_strategies(
    prop: AuctionProperty,
    strategies: Optional[Any] = None,
    available_cash: Optional[int] = None,
    reference_date: Optional[date] = None,
    annual_income: Optional[int] = None,
) -> Dict[str, Any]:
    """
    특정 경매 매물에 대해 선택된 자금 조달/대출/레버리지 전략별 적용 가능 여부,
    예상 최대 조달 한도, 필요 실투입 자기자본(현금 유동성), 가용 현금 대비 충족 여부를 산출합니다.
    """
    selected_keys = parse_strategy_list(strategies)
    rec = prop.recommendation
    target_bid = rec.optimal_bid if rec else prop.min_bid_price
    market_val = rec.estimated_market_value if rec else prop.appraisal_price

    # 미납관리비 잔금·명도 시점 누적 추산 (월평균 × 2~3개월 + 동절기 난방비 할증 버퍼)
    mgmt_accrual = estimate_unpaid_mgmt_fee_accrual(
        unpaid_mgmt_fee=prop.unpaid_mgmt_fee,
        unpaid_mgmt_months=prop.unpaid_mgmt_months,
        exclusive_area_m2=prop.exclusive_area_m2,
        auction_date=prop.auction_date,
        reference_date=reference_date,
    )
    eviction_and_tax = (
        rec.estimated_eviction_and_tax
        if rec
        else calculate_acquisition_tax_and_eviction(
            target_bid, prop.property_type, prop.exclusive_area_m2, prop.occupant_type
        )[0]
    )
    assumed_mgmt_for_funds = max(
        rec.assumed_unpaid_mgmt_fee if rec else 0,
        mgmt_accrual["liquidity_buffer_common_fee"],
    )
    add_costs = assumed_mgmt_for_funds + eviction_and_tax + prop.assumed_rights_amount
    total_required_funds = target_bid + add_costs

    expiry_info = check_auction_date_expiry(prop, reference_date=reference_date)
    abnormal_discount_info = detect_abnormal_discount_and_resale_risk(prop)
    is_resale_auction = bool(abnormal_discount_info["is_resale_auction"])
    is_abnormal_low_min_bid = bool(abnormal_discount_info["is_abnormal_low_min_bid"])
    bid_deposit_10pct = int(abnormal_discount_info["bid_deposit_10pct"])
    bid_deposit_20pct = int(abnormal_discount_info["bid_deposit_20pct"])
    bid_deposit_30pct = int(abnormal_discount_info["bid_deposit_30pct"])
    required_bid_deposit = int(abnormal_discount_info["required_deposit_amount"])
    required_deposit_pct = int(abnormal_discount_info["required_deposit_pct"])

    is_officetel = "오피스텔" in prop.property_type
    reg_info = classify_regulation_zone(
        address=prop.address,
        lawd_cd=prop.molit.lawd_cd if prop.molit else "",
        bjdong_cd=prop.molit.bjdong_cd if prop.molit else "",
    )
    is_regulated_zone = bool(reg_info["is_regulated"])
    zone_label = reg_info["zone_label"]
    district_name = reg_info["district_name"]

    # 2026 규제지역 시가 구간별 절대 상한 캡(15억 이하 6억 / 15~25억 4억 / 25억 초과 2억) 및 스트레스 DSR(+3.0%p) 산출
    price_basis_for_cap = max(market_val, prop.appraisal_price, target_bid)
    regulated_abs_cap, regulated_cap_label = compute_regulated_mortgage_cap(
        price_basis=price_basis_for_cap,
        is_regulated=is_regulated_zone,
        is_officetel=is_officetel,
    )
    stress_dsr_limit = calculate_stress_dsr_loan_limit(annual_income)
    stress_dsr_info = {
        "base_rate_pct": round(STRESS_DSR_DEFAULT_BASE_RATE * 100, 2),
        "stress_addon_pct": round(STRESS_DSR_ADDON_RATE * 100, 2),
        "applied_stress_rate_pct": round(
            (STRESS_DSR_DEFAULT_BASE_RATE + STRESS_DSR_ADDON_RATE) * 100, 2
        ),
        "maturity_years": STRESS_DSR_DEFAULT_MATURITY_YEARS,
        "dsr_ratio_pct": int(round(STRESS_DSR_RATIO_1ST * 100)),
        "annual_income": annual_income,
        "dsr_loan_limit": stress_dsr_limit,
        "reference_limits_by_income": {
            "7천만원": calculate_stress_dsr_loan_limit(70_000_000),
            "1억원": calculate_stress_dsr_loan_limit(100_000_000),
            "1.5억원": calculate_stress_dsr_loan_limit(150_000_000),
        },
    }

    def _apply_loan_caps(ltv_amount: int, extra_cap: Optional[int] = None) -> int:
        """min(LTV 계산액, 정책 개별캡, 규제지역 시가 구간 절대캡, 스트레스 DSR 한도)"""
        candidates = [max(0, int(ltv_amount))]
        if extra_cap is not None:
            candidates.append(max(0, int(extra_cap)))
        if regulated_abs_cap is not None:
            candidates.append(regulated_abs_cap)
        if stress_dsr_limit is not None:
            candidates.append(stress_dsr_limit)
        return min(candidates)

    cap_note_suffix = (
        f" · {regulated_cap_label}"
        if regulated_abs_cap is not None
        else ""
    )
    dsr_note_suffix = (
        f" · 스트레스 DSR(+{stress_dsr_info['stress_addon_pct']}%p, 연소득 {_fmt_man(annual_income)}) 한도 {_fmt_man(stress_dsr_limit)}"
        if (annual_income and stress_dsr_limit is not None)
        else f" · 스트레스 DSR(+{stress_dsr_info['stress_addon_pct']}%p, 적용금리 {stress_dsr_info['applied_stress_rate_pct']}%) 심사 별도"
    )

    # 전세 브릿지 구간에서 활용 가능한 일반 경락잔금대출 기준 (규제지역 40% + 시가별 절대캡 + 스트레스 DSR / 비규제 70%)
    bridge_ltv_ratio = REGULATED_GENERAL_AUCTION_LTV if (is_regulated_zone and not is_officetel) else NON_REGULATED_GENERAL_AUCTION_1ST_LTV
    bridge_ltv_pct = int(round(bridge_ltv_ratio * 100))
    if prop.is_share_sale or prop.is_share_auction:
        bridge_loan_max = 0
    else:
        bridge_ltv_raw = min(
            int(round(target_bid * bridge_ltv_ratio, -4)),
            int(round(prop.appraisal_price * bridge_ltv_ratio, -4)),
        )
        bridge_loan_max = _apply_loan_caps(bridge_ltv_raw)
    bridge_cash_peak = max(required_bid_deposit, total_required_funds - bridge_loan_max)

    is_share = bool(prop.is_share_sale or prop.is_share_auction)
    if is_share:
        # 지분매각 플래그가 켜진 물건은 일반 주담대·정책대출·전세보증보험(126%) 시뮬레이션을 실행하지 않고 차단
        effective_jeonse_cap = 0
        ins_126_limit = 0
        market_jeonse_avg = 0
        jeonse_cap_note = "🚫 지분매각(EXCLUDED_SHARE_SALE) — 전세보증보험(126%) 시뮬레이션 미실행"
    else:
        effective_jeonse_cap, ins_126_limit, market_jeonse_avg, jeonse_cap_note = (
            get_effective_jeonse_leverage_cap(prop)
        )

    evaluated_items: List[Dict[str, Any]] = []

    for key in selected_keys:
        meta = FUNDING_STRATEGY_CATALOG[key]
        eligible = True
        eligibility_status = "✅ 적용 가능"
        max_financing = 0
        sub_note = ""
        checkpoint = ""
        extra_fields: Dict[str, Any] = {}

        if is_share:
            eligible = False
            max_financing = 0
            if key == "newborn_special":
                eligibility_status = "🚫 불가 (지분매각 물건은 신생아특례·디딤돌 정책모기지 원천 불가)"
                sub_note = "공유지분 경매는 주택 단독 담보 취득이 아니므로 신생아특례 디딤돌 대출 불가 (전액 현금 필요)"
                checkpoint = "지분매각 물건은 정책모기지 실행이 불가하므로 일반 실거주·정책대출 전략에서 제외하고 전액 자기자본 조달 가능 여부를 확인하세요."
            elif key == "first_time_buyer":
                eligibility_status = "🚫 불가 (지분매각 물건은 생애최초 주택담보대출 원천 불가)"
                sub_note = "일부 지분 취득은 일반 1금융권 생애최초 주택구입자금대출 대상에서 제외됩니다"
                checkpoint = "생애최초 특례 대출·취득세 감면 요건이 공유지분 매각에 적용되지 않으므로 전액 현금 기준으로 검토해야 합니다."
            elif key == "auction_balance_loan":
                eligibility_status = "🚫 불가 (지분매각은 1·2금융권 일반 경락잔금대출 취급 불가)"
                sub_note = "공유자 동의 없는 일부 지분은 1·2금융권 경락잔금대출이 거절되므로 전액 자기자본(또는 고금리 특수 지분담보 별도 심사)만 가능"
                checkpoint = f"입찰보증금({_fmt_man(required_bid_deposit)})뿐 아니라 잔금 전액({_fmt_man(total_required_funds)})을 현금으로 납부할 수 있는지 사전 확인 필수."
            elif key == "jeonse_126_leverage":
                eligibility_status = "🚫 불가 (지분매각은 단독 임대권이 없어 전세 세팅·HUG 126% 보증보험 원천 불가)"
                sub_note = "타 공유자의 동의 없이 단독으로 전세 계약을 체결하거나 전세보증보험에 가입할 수 없습니다"
                checkpoint = "지분매각 물건은 전세 레버리지(갭투자)가 불가능합니다. 점유 중인 공유자를 상대로 지분 비율만큼의 부당이득반환(월세 상당액) 청구만 검토 가능합니다."
            elif key == "policy_mortgage":
                eligibility_status = "🚫 불가 (지분매각은 보금자리론·디딤돌 정책모기지 원천 불가)"
                sub_note = "공유지분 취득은 HF 보금자리론 및 일반 디딤돌 정책모기지 취급 대상이 아닙니다"
                checkpoint = "정책모기지 대환이 불가능하므로 전액 현금 보유 또는 타 단독소유(100%) 경매 물건으로 선회 검토 필요."
            elif key == "short_term_flipping":
                eligibility_status = "⚠️ 특수 출구전략만 가능 (일반 시장 급매도 불가 — 공유자 협상·공유물분할소송 필수)"
                sub_note = "일반 매수자에게 단독 매도가 불가능하며 ① 타 공유자 대상 지분 매도 협상 또는 ② 공유물분할청구소송(형식적 경매)으로만 자금 회수 가능"
                checkpoint = "소송 및 배당 회수까지 통상 1년~2년 이상 자금이 묶이므로 단기 회전(플리핑) 전략에 부적합하며, 공유자 우선매수신고권 행사 가능성을 먼저 점검하세요."
        elif key == "newborn_special":
            if not prop.sanity_check_passed:
                eligible = False
                max_financing = 0
                eligibility_status = "🚫 불가 (감정가 파싱 이상치 감지 — 재검증 필요)"
                sub_note = "감정가·최저가 파싱 이상치가 감지되어 매각물건명세서 재확인 전에는 신생아 특례 정책모기지 심사를 진행할 수 없습니다"
                checkpoint = "법원 감정가·최저매각가격 및 KB/부동산원 시세를 재확인한 뒤 9억 원 이하 요건 충족 여부를 다시 판정하세요."
            elif is_officetel:
                eligible = False
                max_financing = 0
                eligibility_status = "🚫 불가 (오피스텔은 준주택으로 디딤돌/신생아특례 제외)"
                sub_note = "오피스텔(준주택)은 주택기금 신생아 특례 디딤돌 대출 대상 주택에 해당하지 않습니다"
                checkpoint = "오피스텔은 일반 경락잔금대출 또는 시중은행 오피스텔 담보대출로 자금 조달 계획을 수립하세요."
            elif prop.exclusive_area_m2 > 85.0:
                eligible = False
                max_financing = 0
                eligibility_status = f"⚠️ 불가 (전용 {prop.exclusive_area_m2}㎡ > 국민평형 85㎡ 기준 초과)"
                sub_note = f"전용면적 {prop.exclusive_area_m2}㎡가 국민주택규모(85㎡) 상한을 초과하여 신생아 특례 디딤돌 대출 대상에서 제외됩니다"
                checkpoint = "전용 85㎡ 초과 물건은 신생아 특례 적용이 불가하므로 생애최초 주담대 또는 일반 경락잔금대출로 전환 검토하세요."
            elif (
                target_bid > NEWBORN_SPECIAL_PRICE_CAP_WON
                or market_val > NEWBORN_SPECIAL_PRICE_CAP_WON
                or prop.appraisal_price > NEWBORN_SPECIAL_PRICE_CAP_WON
            ):
                eligible = False
                max_financing = 0
                exceeded_parts: List[str] = []
                if target_bid > NEWBORN_SPECIAL_PRICE_CAP_WON:
                    exceeded_parts.append(f"적정 추천 입찰가(낙찰예상가) {_fmt_man(target_bid)}")
                if market_val > NEWBORN_SPECIAL_PRICE_CAP_WON:
                    exceeded_parts.append(f"KB/부동산원 추정시세 {_fmt_man(market_val)}")
                if prop.appraisal_price > NEWBORN_SPECIAL_PRICE_CAP_WON:
                    exceeded_parts.append(f"감정가 {_fmt_man(prop.appraisal_price)}")
                exceeded_str = " · ".join(exceeded_parts)

                if target_bid <= NEWBORN_SPECIAL_PRICE_CAP_WON:
                    eligibility_status = (
                        f"⚠️ 불가 (낙찰예상가 {_fmt_man(target_bid)}≤9억이나, "
                        f"{exceeded_str} > 9억 평가액 기준 초과)"
                    )
                    sub_note = (
                        f"적정 추천 입찰가(낙찰예상가)는 {_fmt_man(target_bid)}으로 9억 이하이나, "
                        f"신생아 특례는 낙찰가가 9억 이하라도 KB/부동산원 시세(추정 {_fmt_man(market_val)})·감정가({_fmt_man(prop.appraisal_price)}) 등 "
                        f"담보 평가액이 9억 원을 초과하면 대출이 불가합니다"
                    )
                else:
                    eligibility_status = (
                        f"⚠️ 불가 (낙찰예상가 {_fmt_man(target_bid)} · 추정시세 {_fmt_man(market_val)} · "
                        f"감정가 {_fmt_man(prop.appraisal_price)} 중 9억 한도 초과)"
                    )
                    sub_note = (
                        f"주택가액 9억 원 상한 초과({exceeded_str})로 신생아 특례 디딤돌 대출 대상에서 제외됩니다 "
                        f"(감정가 {_fmt_man(prop.appraisal_price)} / 적정 추천 입찰가 {_fmt_man(target_bid)} / KB·부동산원 추정시세 {_fmt_man(market_val)})"
                    )
                checkpoint = (
                    "[직접실행/대환 불가 안내] 경매 낙찰가가 9억 이하로 낮아지더라도 실행 시점의 KB시세·한국부동산원 시세가 9억 원을 초과하면 "
                    "신생아 특례 대환 및 직접실행이 거절됩니다. 입찰 전 실제 KB시세(일반평균가/하한가) 9억 이하 여부를 최종 확인하고, 초과 시 생애최초(규제 70%) 또는 일반 경락대출로 선회하세요."
                )
            else:
                eligible = True
                ltv70 = min(NEWBORN_SPECIAL_LOAN_CAP_WON, int(round(target_bid * 0.70, -4)))
                ltv80 = min(NEWBORN_SPECIAL_LOAN_CAP_WON, int(round(target_bid * 0.80, -4)))
                max_financing = ltv70 if is_regulated_zone else ltv80
                eligibility_status = (
                    f"✅ 요건 부합 (전용 {prop.exclusive_area_m2}㎡≤85㎡ · "
                    f"낙찰예상가 {_fmt_man(target_bid)} / 추정시세 {_fmt_man(market_val)} / 감정가 {_fmt_man(prop.appraisal_price)} 모두 9억 이하 · 최대 4억 한도)"
                )
                ltv_note = (
                    f"{zone_label} LTV 70% 적용 시 최대 {_fmt_man(ltv70)} (최대 한도 4억 원 캡)"
                    if is_regulated_zone
                    else f"일반 LTV 70% 시 {_fmt_man(ltv70)} / 생애최초 결합 LTV 80% 시 최대 {_fmt_man(ltv80)} (최대 한도 4억 원 캡)"
                )
                sub_note = (
                    f"{ltv_note}. ⚠️ 주택 요건과 별개로 부부합산 연소득(2억 이하)·순자산(4.88억 이하) 및 "
                    f"2년 내 출산·입양·무주택 요건 충족 시에만 실행 가능합니다"
                )
                checkpoint = (
                    "[직접 실행] 경매 잔금일에 기금 수탁은행(우리·국민·신한·하나·농협) 신생아특례 직접 실행 가능 여부와 실거주·전입 기한(1개월 내 전입·1년 이상 거주)과 명도 일정 조율 필수. "
                    "[대환(갈아타기)] 잔금일 직접 실행이 어렵다면 중도상환수수료 면제/저율 단기 경락잔금대출로 소유권이전 등기 후 소유권이전 3개월 내 신생아특례(구입자금) 대환 가능 여부를 사전 심사받으세요."
                )

        elif key == "first_time_buyer":
            if is_officetel:
                eligible = False
                max_financing = _apply_loan_caps(
                    int(round(min(target_bid * 0.70, prop.appraisal_price * 0.70), -4))
                )
                eligibility_status = "⚠️ 제한적 (오피스텔은 주택 생애최초 LTV 특례 제외 · 일반 한도 적용)"
                sub_note = f"일반 오피스텔 경락/담보 한도(약 70%) 기준 {_fmt_man(max_financing)}{dsr_note_suffix}"
            else:
                eligible = True
                ft_ltv = REGULATED_FIRST_TIME_LTV if is_regulated_zone else NON_REGULATED_FIRST_TIME_LTV
                ft_ltv_pct = int(round(ft_ltv * 100))
                ft_ltv_raw = int(round(target_bid * ft_ltv, -4))
                effective_ft_cap = (
                    min(FIRST_TIME_LOAN_CAP_WON, regulated_abs_cap)
                    if regulated_abs_cap is not None
                    else FIRST_TIME_LOAN_CAP_WON
                )
                max_financing = _apply_loan_caps(ft_ltv_raw, extra_cap=FIRST_TIME_LOAN_CAP_WON)
                eligibility_status = (
                    f"⚠️ 조건부 가능 ({zone_label} · 세대원 전원 무주택 생애최초 시 LTV {ft_ltv_pct}% · "
                    f"최대 {_fmt_man(effective_ft_cap)} 캡)"
                )
                if is_regulated_zone:
                    sub_note = (
                        f"{zone_label}({district_name}) 생애최초 LTV 70%({ _fmt_man(ft_ltv_raw) }) · "
                        f"{regulated_cap_label} 적용 시 최대 {_fmt_man(max_financing)}"
                        f"{dsr_note_suffix} + 생애최초 취득세 감면(최대 200~300만원). "
                        f"단, 과거 주택 소유 이력 존재 시 일반 규제지역 LTV 40% 적용"
                    )
                else:
                    sub_note = (
                        f"{zone_label}({district_name}) 생애최초 LTV 80% 적용 시 최대 {_fmt_man(max_financing)} "
                        f"(한도 6억 캡{dsr_note_suffix}) + 취득세 감면(최대 200~300만원). 단, 과거 주택 매수·처분 이력 존재 시 일반 LTV 적용"
                    )
                extra_fields["applied_ltv_pct"] = ft_ltv_pct
                extra_fields["regulated_loan_cap"] = regulated_abs_cap
                extra_fields["stress_dsr_limit"] = stress_dsr_limit
            checkpoint = (
                "세대원 전원이 과거에 분양권·입주권을 포함해 주택을 소유한 이력이 단 한 번도 없어야 성립하며, "
                f"2026년 규제지역 시가 구간별 절대 상한 캡(15억↓ 6억 / 15~25억 4억 / 25억↑ 2억) 및 "
                f"스트레스 DSR(+{stress_dsr_info['stress_addon_pct']}%p) 한도 내에서 실제 대출 실행 가능 금액을 사전 확인 필수"
            )

        elif key == "auction_balance_loan":
            if is_regulated_zone and not is_officetel:
                # 규제지역(서울 25개 자치구 전역 등 투기과열지구·조정대상지역): 무주택/1주택 처분조건 LTV 40% + 시가별 절대캡 + 스트레스 DSR
                loan_reg_ltv = min(
                    int(round(target_bid * REGULATED_GENERAL_AUCTION_LTV, -4)),
                    int(round(prop.appraisal_price * REGULATED_GENERAL_AUCTION_LTV, -4)),
                )
                loan_reg_capped = _apply_loan_caps(loan_reg_ltv)
                max_financing = loan_reg_capped
                extra_fields["applied_ltv_pct"] = 40
                extra_fields["regulated_loan_cap"] = regulated_abs_cap
                extra_fields["stress_dsr_limit"] = stress_dsr_limit
                if prop.has_rights_defect:
                    eligible = False
                    eligibility_status = f"⚠️ 주의 ({zone_label} LTV 40% 제한{cap_note_suffix} + 선순위 권리하자로 대출 제한 우려)"
                else:
                    eligible = True
                    eligibility_status = (
                        f"⚠️ {zone_label} 규제 적용 (무주택·1주택처분조건 LTV 최대 40% 캡"
                        f"{cap_note_suffix} + 스트레스 DSR +3.0%p)"
                    )
                sub_note = (
                    f"{zone_label}({district_name}) 일반 경락잔금대출 LTV 40%({_fmt_man(loan_reg_ltv)}) · "
                    f"{regulated_cap_label} 적용 → 실효 상한 약 {_fmt_man(loan_reg_capped)}"
                    f"{dsr_note_suffix} (비규제 70~80% 불가 · 1금융 DSR 40% / 2금융 DSR 50% 심사 필수)"
                )
            else:
                loan_1st_raw = min(
                    int(round(target_bid * NON_REGULATED_GENERAL_AUCTION_1ST_LTV, -4)),
                    int(round(prop.appraisal_price * NON_REGULATED_GENERAL_AUCTION_1ST_LTV, -4)),
                )
                loan_max_raw = min(
                    int(round(target_bid * NON_REGULATED_GENERAL_AUCTION_MAX_LTV, -4)),
                    int(round(prop.appraisal_price * 0.75, -4)),
                )
                loan_1st = _apply_loan_caps(loan_1st_raw)
                loan_max = _apply_loan_caps(loan_max_raw)
                max_financing = loan_max
                extra_fields["applied_ltv_pct"] = 80
                extra_fields["stress_dsr_limit"] = stress_dsr_limit
                if prop.has_rights_defect:
                    eligible = False
                    eligibility_status = f"⚠️ 주의 ({zone_label} · 선순위 인수 권리/하자로 1금융권 경락잔금대출 제한 우려)"
                else:
                    eligible = True
                    eligibility_status = f"✅ 실행 용이 ({zone_label} · 권리하자 없음 · 소유권이전 동시 근저당)"
                sub_note = (
                    f"{zone_label}({district_name}) 1금융권(70% 기준) 약 {_fmt_man(loan_1st)} ~ "
                    f"2금융/우대(최대 80% 기준) 약 {_fmt_man(loan_max)}{dsr_note_suffix}"
                )
            resale_dep_note = (
                f" [🚨 재매각 특별매각조건 보증금 {required_deposit_pct}%({_fmt_man(required_bid_deposit)}, 20~30%: {_fmt_man(bid_deposit_20pct)}~{_fmt_man(bid_deposit_30pct)}) 현금 필수!]"
                if is_resale_auction
                else (
                    f" [⚠️ 재매각 특별매각조건 시 보증금 20~30%({_fmt_man(bid_deposit_20pct)}~{_fmt_man(bid_deposit_30pct)}) 현금 필수 확인!]"
                    if is_abnormal_low_min_bid
                    else ""
                )
            )
            checkpoint = (
                f"입찰 당일 최저가의 {required_deposit_pct}%({_fmt_man(required_bid_deposit)}) 현금 필수{resale_dep_note}. 스트레스 DSR 한도(연소득 대비 원리금 상환액)에 따라 "
                "LTV 상한보다 실제 대출 가능액이 줄어들 수 있으므로 입찰 전 대출상담사 가심사 필수 (단기 전세 대환 목적이면 중도상환수수료 면제/저율 상품 선택)"
            )

        elif key == "jeonse_126_leverage":
            # 보증보험 126% 한도와 실제 시장 전세 시세 중 낮은 금액이 실전 전세 레버리지 상한선
            max_financing = effective_jeonse_cap
            bridge_peak_warning = (
                f"🚨 [명도 전 브릿지 구간 실제 현금 피크 경고] 잔금 납부 시점에는 세입자 전세금을 바로 받을 수 없으므로 "
                f"{zone_label} 일반 경락잔금대출(LTV {bridge_ltv_pct}%{cap_note_suffix} = {_fmt_man(bridge_loan_max)}) 활용 시 "
                f"실제 병목 구간에 **약 {_fmt_man(bridge_cash_peak)}**의 단기 현금 유동성이 필요합니다"
            )
            extra_fields.update(
                {
                    "bridge_loan_ltv_pct": bridge_ltv_pct,
                    "bridge_loan_max": bridge_loan_max,
                    "bridge_cash_peak": bridge_cash_peak,
                    "bridge_peak_warning": bridge_peak_warning,
                }
            )
            if target_bid <= effective_jeonse_cap:
                eligible = True
                eligibility_status = (
                    f"💎 최종 갭 소액 ({zone_label} · 추천낙찰가 {_fmt_man(target_bid)} ≤ 실효 전세상한 {_fmt_man(effective_jeonse_cap)} · "
                    f"단, 명도 전 브릿지 현금피크 {_fmt_man(bridge_cash_peak)})"
                )
            else:
                eligible = True
                if market_jeonse_avg > 0 and market_jeonse_avg < ins_126_limit:
                    eligibility_status = (
                        f"🟡 시장 전세가 캡 적용 ({zone_label} · 126%한도 {_fmt_man(ins_126_limit)}이나 시장전세 {_fmt_man(market_jeonse_avg)} 상한 · "
                        f"브릿지 현금피크 {_fmt_man(bridge_cash_peak)})"
                    )
                else:
                    eligibility_status = (
                        f"🟡 일부 현금 투입 ({zone_label} · 실효 전세상한 {_fmt_man(effective_jeonse_cap)} < 추천낙찰가 {_fmt_man(target_bid)} · "
                        f"브릿지 현금피크 {_fmt_man(bridge_cash_peak)})"
                    )
            sub_note = (
                f"최종 전세조달 상한 {_fmt_man(effective_jeonse_cap)} "
                f"(네이버 시장전세 평균 {_fmt_man(market_jeonse_avg)} / 공시가×126% 보증한도 {_fmt_man(ins_126_limit)}) | "
                f"🚨 명도 전 브릿지(일반 경락대출 LTV {bridge_ltv_pct}%={_fmt_man(bridge_loan_max)}) 기준 실제 현금 피크(병목): {_fmt_man(bridge_cash_peak)}"
            )
            checkpoint = (
                f"{bridge_peak_warning}. 공시가×126%는 HUG 보증보험 상한일 뿐 실제 세입자는 '현재 시장 전세시세' 기준으로만 구해지며, "
                f"잔금 납부~명도 완료까지 2~3개월간 ① 단기 경락잔금대출(LTV {bridge_ltv_pct}%) + 자기자본({_fmt_man(bridge_cash_peak)})으로 잔금을 먼저 완납한 뒤 "
                "② 세입자 전세잔금으로 대출을 상환하는 2단계 유동성 구조(실제 현금 피크 조달 가능 여부) 검증이 필수입니다."
            )

        elif key == "policy_mortgage":
            if is_officetel:
                eligible = False
                max_financing = 0
                eligibility_status = "🚫 불가 (오피스텔은 보금자리론·디딤돌 정책모기지 제외)"
                sub_note = "오피스텔(준주택)은 HF 보금자리론 및 디딤돌 정책모기지 대상에서 제외됩니다"
            elif (
                target_bid > POLICY_MORTGAGE_PRICE_CAP_WON
                or market_val > POLICY_MORTGAGE_PRICE_CAP_WON
                or prop.appraisal_price > POLICY_MORTGAGE_PRICE_CAP_WON
            ):
                eligible = False
                max_financing = 0
                eligibility_status = (
                    f"⚠️ 불가 (낙찰예상가 {_fmt_man(target_bid)} / 추정시세 {_fmt_man(market_val)} / "
                    f"감정가 {_fmt_man(prop.appraisal_price)} 중 보금자리론·디딤돌 6억 기준 초과)"
                )
                sub_note = (
                    f"보금자리론·일반 디딤돌 주택가격 상한(6억 원) 초과 "
                    f"(감정가 {_fmt_man(prop.appraisal_price)} / 낙찰예상가 {_fmt_man(target_bid)} / 추정시세 {_fmt_man(market_val)})"
                )
            else:
                eligible = True
                max_financing = min(420_000_000, int(round(target_bid * 0.70, -4)))
                area_note = "충족" if prop.exclusive_area_m2 <= 85.0 else "85㎡초과(보금자리론만 검토)"
                eligibility_status = f"✅ 적용 가능 ({zone_label} · 6억 이하 주택 · 면적요건 {area_note})"
                sub_note = f"LTV 70% 기준 약 {_fmt_man(max_financing)} (최대 4.2억 한도)"
            checkpoint = (
                "한국주택금융공사(HF) 보금자리론 및 일반 디딤돌은 소유권 이전 및 점유자 퇴거 확인 후 실행이 수월하므로, "
                "경락잔금대출 실행 후 정책모기지 대환(구입용/보전용) 가능 기간(소유권이전 후 3개월 이내 등)을 반드시 사전 확인"
            )

        elif key == "short_term_flipping":
            eligible = True
            if is_regulated_zone and not is_officetel:
                flip_ltv_raw = min(
                    int(round(target_bid * REGULATED_GENERAL_AUCTION_LTV, -4)),
                    int(round(prop.appraisal_price * REGULATED_GENERAL_AUCTION_LTV, -4)),
                )
                max_financing = _apply_loan_caps(flip_ltv_raw)
                sub_note = (
                    f"{zone_label}({district_name}) 가계 일반 LTV 40%{cap_note_suffix} 실효 한도 약 {_fmt_man(max_financing)}"
                    f"{dsr_note_suffix} (규제지역 아파트 사업자대출 편법 실행 시 사후점검·회수 리스크 극히 높음 주의)"
                )
            else:
                flip_ltv_raw = min(
                    int(round(target_bid * 0.80, -4)),
                    int(round(prop.appraisal_price * 0.75, -4)),
                )
                max_financing = _apply_loan_caps(flip_ltv_raw)
                sub_note = (
                    f"{zone_label}({district_name}) 단기 경락·사업자 레버리지 최대 {_fmt_man(max_financing)} 활용 → "
                    f"명도 후 시세 급매도{dsr_note_suffix}"
                )
            expected_profit = rec.expected_net_profit if rec else max(0, market_val - total_required_funds)
            eligibility_status = f"✅ 검토 가능 ({zone_label} · 추정시세 {_fmt_man(market_val)} 대비 예상 안전마진 +{_fmt_man(expected_profit)})"
            checkpoint = (
                "개인 명의 단기 매도 시 양도소득세 중과(1년 미만 70%, 2년 미만 60%)가 적용되므로 '주택매매사업자' 비교 검토 필요. "
                "단, 매매사업자 등록 시 무주택/생애최초/신생아특례 정책대출 자격에 영향을 줄 수 있으므로 실거주·정책대출 전략과 양자택일 점검"
            )

        required_self_cash = max(0, total_required_funds - max_financing)
        # 입찰보증금(일반 10%, 재매각 20~30%)은 입찰 당일 무조건 현금으로 있어야 함
        effective_min_cash = max(required_bid_deposit, required_self_cash)
        # 전세 126% 전략은 최종 갭과 별개로 명도 전 브릿지 구간 실제 현금 피크를 유동성 판정 기준에 경고
        cash_check_target = bridge_cash_peak if (key == "jeonse_126_leverage" and not is_share) else effective_min_cash

        if available_cash is not None and available_cash > 0:
            cash_diff = available_cash - cash_check_target
            if not eligible and max_financing == 0:
                cash_verdict = "🚫 전략 요건 미충족 (타 전략 검토)"
            elif key == "jeonse_126_leverage":
                if cash_diff >= 0:
                    cash_verdict = f"✅ 브릿지 피크({_fmt_man(bridge_cash_peak)}) 충족 (최종 갭 {_fmt_man(required_self_cash)} · 여유 +{_fmt_man(cash_diff)})"
                else:
                    cash_verdict = f"🚨 브릿지 현금 피크 부족! (최종 갭 {_fmt_man(required_self_cash)}이나, 명도 전 피크 {_fmt_man(bridge_cash_peak)} 기준 -{_fmt_man(abs(cash_diff))} 부족)"
            elif cash_diff >= 0:
                cash_verdict = f"✅ 유동성 충분 (여유 +{_fmt_man(cash_diff)})"
            else:
                cash_verdict = f"⚠️ 현금 부족 (-{_fmt_man(abs(cash_diff))} 추가 조달 필요)"
        else:
            if not eligible and max_financing == 0:
                cash_verdict = f"전액 자기자본 필요 ({_fmt_man(total_required_funds)})"
            elif key == "jeonse_126_leverage":
                cash_verdict = (
                    f"최종 갭 {_fmt_man(required_self_cash)} / 🚨 명도 전 브릿지 현금 피크 {_fmt_man(bridge_cash_peak)} 필요 "
                    f"(LTV {bridge_ltv_pct}% 기준)"
                )
            else:
                cash_verdict = f"최소 현금 {_fmt_man(effective_min_cash)} 필요 (입찰보증금 {required_deposit_pct}%={_fmt_man(required_bid_deposit)} 포함)"

        item_payload: Dict[str, Any] = {
            "id": key,
            "name": meta["name"],
            "short_name": meta["short_name"],
            "category": meta["category"],
            "summary": meta["summary"],
            "eligible": eligible,
            "eligibility_status": eligibility_status,
            "max_financing": max_financing,
            "required_self_cash": required_self_cash,
            "effective_min_cash": effective_min_cash,
            "sub_note": sub_note,
            "checkpoint": checkpoint,
            "cash_verdict": cash_verdict,
            "simulation_blocked": is_share,
        }
        item_payload.update(extra_fields)
        evaluated_items.append(item_payload)

    return {
        "case_no": prop.case_no,
        "target_bid": target_bid,
        "appraisal_price": prop.appraisal_price,
        "estimated_market_value": market_val,
        "add_costs": add_costs,
        "total_required_funds": total_required_funds,
        "bid_deposit_10pct": bid_deposit_10pct,
        "bid_deposit_20pct": bid_deposit_20pct,
        "bid_deposit_30pct": bid_deposit_30pct,
        "required_bid_deposit": required_bid_deposit,
        "required_deposit_pct": required_deposit_pct,
        "is_resale_auction": is_resale_auction,
        "is_abnormal_low_min_bid": is_abnormal_low_min_bid,
        "resale_deposit_warning": abnormal_discount_info["resale_deposit_warning"],
        "regulation_zone": reg_info,
        "is_regulated_zone": is_regulated_zone,
        "price_basis_for_cap": price_basis_for_cap,
        "regulated_loan_cap": regulated_abs_cap,
        "regulated_loan_cap_label": regulated_cap_label,
        "stress_dsr_info": stress_dsr_info,
        "annual_income": annual_income,
        "bridge_loan_ltv_pct": bridge_ltv_pct,
        "bridge_loan_max": bridge_loan_max,
        "bridge_cash_peak": bridge_cash_peak,
        "unpaid_mgmt_accrual": mgmt_accrual,
        "auction_date_expiry": expiry_info,
        "is_share_auction": is_share,
        "is_share_sale": is_share,
        "filter_status": FILTER_STATUS_EXCLUDED_SHARE_SALE if is_share else prop.filter_status,
        "simulation_blocked": is_share,
        "loan_simulation_blocked": is_share,
        "jeonse_126_simulation_blocked": is_share,
        "share_ratio_note": prop.share_ratio_note,
        "share_sale_reason": prop.share_sale_reason or prop.share_ratio_note,
        "share_sale_snippet": prop.share_sale_snippet,
        "available_cash": available_cash,
        "selected_strategy_ids": selected_keys,
        "strategies": evaluated_items,
    }


def build_ai_discussion_text(
    prop: AuctionProperty,
    include_prompt: bool = True,
    strategies: Optional[Any] = None,
    available_cash: Optional[int] = None,
    annual_income: Optional[int] = None,
) -> str:
    """
    추출된 경매 매물의 상세 내용(사건개요, 권리/점유/미납관리비, 6대 부동산 플랫폼 교차 데이터,
    AI 추천 입찰가 3단계, 선택된 자금 유동성/대출 전략 시뮬레이션)을 제미나이(Gemini) 등 생성형 AI와
    심층 토론하기 좋은 구조화된 마크다운 텍스트로 변환합니다.
    """
    rec = prop.recommendation
    pyeong = round(prop.exclusive_area_m2 / 3.3058, 1)
    min_bid_ratio = round((prop.min_bid_price / max(prop.appraisal_price, 1)) * 100, 1)
    liquidity = evaluate_funding_strategies(
        prop,
        strategies=strategies,
        available_cash=available_cash,
        annual_income=annual_income,
    )
    selected_strats = liquidity["strategies"]
    strat_names_str = (
        ", ".join(s["short_name"] for s in selected_strats)
        if selected_strats
        else "일반 자금조달"
    )

    lines: List[str] = []

    if include_prompt:
        if prop.is_share_auction:
            lines.extend(
                [
                    "# 🚨 [지분매각(공유지분) 특수 경매] 심층 리스크 분석 및 입찰 타당성 토론 요청",
                    "",
                    f"> **⚠️ 핵심 경고 (지분매각 물건 — 절대 '싼 급매물'로 오판 금지!)**",
                    f"> 본 매물은 **전체(100%) 소유권 매각이 아닌 지분매각(공유지분 경매) 물건(또는 지분매각 강력 의심 물건)**입니다.",
                    f"> - **감지 근거**: {prop.share_ratio_note}",
                    "> - 법원 감정가·최저매각가격이 주변 시세보다 낮아 보이는 것은 '초저가 급매물'이어서가 아니라 **일부 지분 비율(예: 1/2, 1/4 등)만 매각**되기 때문입니다.",
                    "> - **일반 주택담보대출·신생아특례·생애최초·경락잔금대출 및 전세보증보험(126%) 세팅이 원천 불가**하며, **공유자 우선매수신고권** 및 **공유물분할청구소송** 절차가 수반됩니다.",
                    "",
                    "당신은 **대한민국 부동산 경매·공유지분(지분매각) 특수물건·권리분석 및 소송/협상 전략 전문가**로서 아래 데이터를 면밀히 검토한 뒤, **지분 비율 대비 실제 가치, 공유자 우선매수 리스크, 전액 현금 투입 타당성, 지분 협상 및 공유물분할소송 출구 전략**에 대해 나와 심층 토론해 주세요.",
                    "",
                    "---",
                    "",
                ]
            )
        else:
            lines.extend(
                [
                    "# 🤖 부동산 경매 매물 심층 분석 · 자금 유동성(대출/레버리지) 및 입찰 전략 토론 요청",
                    "",
                    "아래 데이터는 **AuctionRadar**에서 수집·검증한 경매 매물의 권리/점유/미납관리비 내역과 6대 부동산 플랫폼(디스코, 국토부 실거래가, 아실, 부동산플래닛, 공시가격알리미, 네이버부동산) 교차 분석 데이터 및 **자금 유동성(가용 대출·레버리지 수단) 시뮬레이션**입니다.",
                    f"당신은 **대한민국 부동산 경매·권리분석·금융(대출/정책모기지/유동성 설계) 및 투자 전략 전문가**로서 아래 데이터를 면밀히 검토한 뒤, 매물의 입찰 타당성, **선택한 자금 전략({strat_names_str})의 실제 가용 여부 및 현금 유동성 흐름**, 적정 입찰가, 명도 및 출구 전략에 대해 나와 심층 토론해 주세요.",
                    "",
                    "---",
                    "",
                ]
            )

    case_item_label = f"{prop.case_no} (물건번호 {prop.item_no})"
    reg_info = liquidity["regulation_zone"]
    expiry_info = liquidity["auction_date_expiry"]
    mgmt_accrual = liquidity["unpaid_mgmt_accrual"]
    sale_type_str = (
        f"🚨 **지분매각 (공유지분 경매)** — {prop.share_ratio_note}"
        if prop.is_share_auction
        else "전체 매각 (100% 소유권)"
    )
    if not prop.sanity_check_passed:
        lines.extend(
            [
                "> **🚨 [이상치 검증(Sanity Check) 실패 — 리포트 입찰 추천 차단 · 재검증 필수]**",
                "> 아래 데이터 이상치가 감지되어 입찰가 추천 및 매력도 산출이 자동 차단되었습니다. 법원 매각물건명세서 및 공식 실거래가를 재검증한 후 다시 분석해 주세요.",
            ]
        )
        for sw in prop.sanity_warnings:
            lines.append(f"> - {sw}")
        lines.append("")

    if expiry_info["is_expired"]:
        lines.extend(
            [
                f"> **⏰ 매각기일 경과 주의 ({prop.auction_date} < 오늘 {expiry_info['reference_date']}, {expiry_info['days_elapsed']}일 경과)**",
                f"> {expiry_info['warning_message']}",
                "",
            ]
        )
    lawd_suffix = f", 법정동코드 {reg_info['lawd_cd']}" if reg_info.get("lawd_cd") else ""
    lines.extend(
        [
            f"## 1. 경매 사건 기본 개요 [{case_item_label}]",
            f"- **사건번호 / 물건번호**: [{case_item_label}] ({prop.court_name} · 법원코드 {prop.court_code})",
            f"- **매각 형태 (지분 여부)**: {sale_type_str}",
            f"- **규제지역 판별**: **{reg_info['zone_label']}** ({reg_info['district_name']}{lawd_suffix})",
            f"- **물건종류 / 진행상태**: {prop.property_type} (재검증: {prop.naver_land.verification_source or '네이버부동산·건축물대장 확인 완료'}) / {prop.status}",
            f"- **소재지 주소**: {prop.address}",
            f"- **면적 정보**: 전용면적 {prop.exclusive_area_m2}㎡ (약 {pyeong}평) / 대지권 {prop.land_share_m2}㎡",
            f"- **매각기일 / 유찰횟수**: {prop.auction_date} ({prop.failed_count}회 유찰)" + (" — ⚠️ 기일경과(최신결과 재조회 필수)" if expiry_info["is_expired"] else ""),
            f"- **법원 감정가**: {_fmt_man(prop.appraisal_price)} ({prop.appraisal_price:,}원)",
            f"- **최저매각가격**: {_fmt_man(prop.min_bid_price)} ({prop.min_bid_price:,}원, 감정가 대비 {min_bid_ratio}%)",
            "",
            "## 2. 핵심 필터 검증 및 매력도 판정",
            f"- **매력 매물 선정 여부**: {'✅ 선정 (핵심 조건 및 기일 검증 충족)' if prop.is_attractive else '🚫 필터 제외 대상 (기일경과/지분매각/조건 미충족)'}",
            f"- **종합 매력도 점수**: {prop.attractiveness_score}점 / 100점",
        ]
    )

    if not prop.is_attractive and prop.rejection_reasons:
        lines.append("- **필터 제외(주의) 사유**:")
        for reason in prop.rejection_reasons:
            lines.append(f"  - ⚠️ {reason}")

    lines.extend(
        [
            "",
            "## 3. 권리관계 · 점유 · 미납관리비 상세 분석",
            "### (1) 점유 및 임대차 관계",
            f"- **임차인 존재 여부**: {'없음 (대항력/보증금 인수 리스크 없음)' if not prop.has_tenant else '있음 (임차인 권리/명도 확인 필요)'}",
            f"- **현재 점유자 유형**: {prop.occupant_type}",
            f"- **현황조사서 점유 상세**: {prop.occupancy_detail}",
            "",
            "### (2) 등기/말소기준권리 및 인수 하자",
            f"- **권리상 하자 유무**: {'없음 (매수인 인수 권리 0원)' if not prop.has_rights_defect else '있음 (인수 조건 확인 필수)'}",
            f"- **말소기준권리 및 등기 내역**: {prop.base_right_info}",
            f"- **매수인 인수 권리 금액**: {_fmt_man(prop.assumed_rights_amount)} ({prop.assumed_rights_amount:,}원)",
            "",
            "### (3) 미납 관리비 및 부대비용 (잔금·명도 시점 누적액 추산 반영)",
            f"- **현황조사 시점 미납 관리비**: {_fmt_man(prop.unpaid_mgmt_fee)} ({mgmt_accrual['base_unpaid_months']}개월 연체, 월평균 약 {_fmt_man(mgmt_accrual['monthly_avg_fee'])})",
            f"- **잔금·명도(2~3개월) 추가 누적 추산**: +{_fmt_man(mgmt_accrual['additional_accrual_min'])} ~ +{_fmt_man(mgmt_accrual['additional_accrual_max'])} → 잔금시점 총 예상 미납액 {_fmt_man(mgmt_accrual['projected_total_min'])} ~ {_fmt_man(mgmt_accrual['projected_total_max'])}",
            f"- **미납 관리비 상세 안내**: {prop.unpaid_mgmt_note}",
        ]
    )
    if mgmt_accrual["includes_winter"]:
        lines.append(f"- **동절기(11~3월) 난방비 할증 안내**: {mgmt_accrual['winter_note']}")

    if rec:
        lines.extend(
            [
                f"- **공용부분(75%) 인수 예상액 (잔금·명도 누적 및 유동성 버퍼 반영)**: -{_fmt_man(max(rec.assumed_unpaid_mgmt_fee, mgmt_accrual['liquidity_buffer_common_fee']))} *(현황조사 시점 단순 75% {_fmt_man(mgmt_accrual['base_common_75'])} → 누적 반영 {_fmt_man(mgmt_accrual['projected_common_min'])}~{_fmt_man(mgmt_accrual['liquidity_buffer_common_fee'])})*",
                f"- **소유자 명도협의금 및 취득세 등 부대비용 추정**: -{_fmt_man(rec.estimated_eviction_and_tax)}",
            ]
        )

    hidden_risks = build_hidden_risk_checklist(prop)
    if hidden_risks:
        lines.extend(
            [
                "",
                "### (4) ⚠️ 입찰 전 매각물건명세서·현장 필수 숨은 리스크 체크 (특별매각조건·토지별도등기·관리비 눈덩이 효과)",
            ]
        )
        for hr in hidden_risks:
            lines.append(f"- {hr}")

    lines.extend(
        [
            "",
            "## 4. 6대 부동산 플랫폼 교차 분석 데이터",
            "### ① 디스코 (인근 실제 매각/실거래 데이터)",
            f"- **인근 유사 매물 실매각가 평균**: {_fmt_man(prop.disco.nearby_sold_price_avg)} (평당 {_fmt_man(prop.disco.price_per_pyeong)})",
            f"- **최근 매각 사례**: {prop.disco.recent_sold_case} (기준 매물 반경 {prop.disco.distance_m}m)",
            "",
            f"### ② 국토부 실거래가 ({prop.molit.dong_name}, 법정동코드 {prop.molit.lawd_cd}{f' / {prop.molit.bjdong_cd}' if prop.molit.bjdong_cd else ''})",
            f"- **수집 거래 건수**: 최근 {prop.molit.total_tx_count}건 ({prop.molit.recent_trend})",
            f"- **유사 면적 실거래 평균가**: {_fmt_man(prop.molit.similar_area_avg_price)}",
            f"- **실거래 가격 범위**: 최저 {_fmt_man(prop.molit.min_deal_price)} ~ 최고 {_fmt_man(prop.molit.max_deal_price)}",
        ]
    )

    if prop.molit.transactions:
        lines.append("- **주요 실거래 표본 내역**:")
        for tx in prop.molit.transactions:
            lines.append(
                f"  - [{tx.contract_date}] {tx.building_name} (전용 {tx.exclusive_area_m2}㎡, {tx.floor}층): {_fmt_man(tx.deal_amount)}"
            )

    lines.extend(
        [
            "",
            "### ③ 아실 (재개발/정비구역 및 경매 입지 분석)",
            f"- **정비구역 포함 여부**: {'🔥 포함/인접' if prop.asil.is_redev_zone else '일반 구역 (비해당)'}",
            f"- **정비구역 명칭 / 진행단계**: {prop.asil.redev_zone_name} / {prop.asil.redev_stage}",
            f"- **아실 상세 코멘트**: {prop.asil.asil_case_summary}",
            "",
            "### ④ 부동산플래닛 (건물 연식 및 물리적 현황)",
            f"- **준공연도 / 사용승인일**: {prop.bdsplanet.built_year}년 ({prop.bdsplanet.approval_date}) — 현재 {prop.bdsplanet.building_age_years}년차",
            f"- **연식 상태 등급**: {prop.bdsplanet.age_condition_grade}",
            f"- **규모 및 구조**: 총 {prop.bdsplanet.total_floors}층 / {prop.bdsplanet.structure_type}",
            "",
            "### ⑤ 공시가격알리미 & 시장 전세가 교차 (전세보증보험 126% 한도 vs 실제 전세 레버리지 상한)",
            f"- **{prop.official_price.reference_year}년 공시가격**: {_fmt_man(prop.official_price.official_price)}",
            (
                "- **전세보증보험 가입 한도 (공시가 × 126%)**: 🚫 **시뮬레이션 차단 (EXCLUDED_SHARE_SALE — 지분매각 물건)**"
                if (prop.is_share_sale or prop.is_share_auction)
                else f"- **전세보증보험 가입 한도 (공시가 × 126%)**: {_fmt_man(prop.official_price.jeonse_insurance_limit)}"
            ),
            f"- **실효 전세 레버리지 상한선 (min[보증보험126%, 시장전세호가])**: **{_fmt_man(get_effective_jeonse_leverage_cap(prop)[0])}** ({get_effective_jeonse_leverage_cap(prop)[3]})",
            (
                "- **무피/초소액 갭투자 가능 여부**: 🚫 **불가 (지분매각 물건 — 전세 세팅 및 126% 보증보험 시뮬레이션 차단)**"
                if (prop.is_share_sale or prop.is_share_auction)
                else f"- **무피/초소액 갭투자 가능 여부**: {'💎 가능 (적정 추천 입찰가가 실효 전세상한 이하)' if prop.official_price.can_zero_gap_invest else '자기자본 일부 투입 필요 (추천 입찰가가 실효 전세상한 초과)'}"
            ),
            "",
            "### ⑥ 네이버부동산 (현재 시장 매매/전세 호가 및 물건종류 재검증)",
            f"- **대상 단지/구역명**: {prop.naver_land.complex_or_area_name} (현재 활성 매물 {prop.naver_land.active_listing_count}건)",
            f"- **네이버부동산·단지정보 재검증 물건종류**: {prop.naver_land.verified_property_type or prop.property_type} ({prop.naver_land.verification_source or '확인 완료'})",
            f"- **매매 최저 호가 / 평균 호가**: 최저 {_fmt_man(prop.naver_land.asking_sale_min)} / 평균 {_fmt_man(prop.naver_land.asking_sale_avg)}",
            f"- **전세 평균 호가**: {_fmt_man(prop.naver_land.asking_jeonse_avg)}",
        ]
    )

    if rec:
        eff_jeonse_cap = get_effective_jeonse_leverage_cap(prop)[0]
        self_cap = max(
            0,
            rec.optimal_bid
            + rec.assumed_unpaid_mgmt_fee
            + rec.estimated_eviction_and_tax
            - eff_jeonse_cap,
        )
        lines.extend(
            [
                "",
                "## 5. AuctionRadar 입찰가 3단계 추천 및 예상 안전마진",
            ]
        )
        if prop.is_share_auction:
            lines.append(
                "> ⚠️ **지분매각 산정 주의**: 아래 수치는 100% 일반 매각 모델 기반의 단순 참고치입니다. "
                "지분매각 물건은 **실제 전체 시세 × 매각 지분 비율**을 먼저 산출한 뒤, **공유지분 환금성·소송 할인율(통상 15~30% 추가 할인)**을 적용해 보수적으로 입찰가를 재산정해야 합니다."
            )
        lines.extend(
            [
                f"- **6대 플랫폼 교차 추정 기준 시세**: {_fmt_man(rec.estimated_market_value)} ({rec.estimated_market_value:,}원)",
                f"- **참조한 유사 조건 과거 낙찰 사례 수**: {rec.similar_cases_count}건",
                "- **단계별 추천 입찰가**:",
                f"  1. **보수적 입찰가 (고마진형, 예상 낙찰확률 {rec.conservative_win_prob}%)**: {_fmt_man(rec.conservative_bid)} ({rec.conservative_bid:,}원)",
                f"  2. **⭐ 적정 추천 입찰가 (최적 균형, 예상 낙찰확률 {rec.optimal_win_prob}%)**: {_fmt_man(rec.optimal_bid)} ({rec.optimal_bid:,}원) — 감정가 대비 {rec.optimal_ratio_to_appraisal}% / 추정시세 대비 {rec.optimal_ratio_to_market}%",
                f"  3. **공격형 입찰가 (낙찰우선형, 예상 낙찰확률 {rec.aggressive_win_prob}%)**: {_fmt_man(rec.aggressive_bid)} ({rec.aggressive_bid:,}원)",
                f"- **적정가 낙찰 시 예상 순안전마진(순수익)**: +{_fmt_man(rec.expected_net_profit)} (공용 미납관리비 {_fmt_man(rec.assumed_unpaid_mgmt_fee)} 및 명도·취득세 {_fmt_man(rec.estimated_eviction_and_tax)} 차감 후)",
                (
                    "- **전세 세팅 가능 여부**: 🚫 **지분매각 물건으로 단독 전세 임대 및 전세보증보험(126%) 세팅 불가 (전액 자기자본 필요)**"
                    if prop.is_share_auction
                    else f"- **전세 세팅(실효 전세상한 {_fmt_man(eff_jeonse_cap)}) 시 최종 묶이는 예상 자기자본(갭)**: {_fmt_man(self_cap)} *(단, 잔금일~명도완료 전까지는 경락잔금대출 외 순현금 브릿지 필요)*"
                ),
                "- **입찰가 산정 세부 근거**:",
            ]
        )
        for r in rec.rationale:
            lines.append(f"  - {r}")
    elif not prop.sanity_check_passed:
        lines.extend(
            [
                "",
                "## 5. 🚨 이상치 검증(Sanity Check) 실패 — 추천 입찰가 산출 차단",
                "- **상태**: `SANITY_CHECK_BLOCKED` (데이터 오염/괴리율 이상치 감지로 추천 입찰가 미산출)",
            ]
        )
        for sw in prop.sanity_warnings:
            lines.append(f"- {sw}")
    elif prop.is_share_sale or prop.is_share_auction:
        orig_area = prop.original_exclusive_area_m2 or prop.exclusive_area_m2
        lines.extend(
            [
                "",
                f"## 5. 🚫 지분매각(공유지분) 원천 제외 상태 ({FILTER_STATUS_EXCLUDED_SHARE_SALE})",
                f"- **필터 판정 상태**: `{FILTER_STATUS_EXCLUDED_SHARE_SALE}` (점수 계산 · 추천 입찰가 산출 · 주담대/정책대출/전세보증보험 126% 시뮬레이션 원천 차단)",
                f"- **등기/건축물대장상 원 전용면적**: {orig_area}㎡ (매각 지분 면적 기준 시세 왜곡 방지)",
                f"- **제외 사유**: {prop.share_sale_reason or prop.share_ratio_note}",
                f"- **감지 원본 스니펫**: `{prop.share_sale_snippet or 'N/A'}`",
                "- **전세 세팅 가능 여부**: 🚫 **지분매각 물건으로 단독 전세 임대 및 전세보증보험(126%) 세팅 불가 (전액 자기자본 필요)**",
            ]
        )

    if selected_strats:
        req_dep_pct = liquidity["required_deposit_pct"]
        req_dep_amt = liquidity["required_bid_deposit"]
        dep_label = (
            f"재매각 입찰보증금 = 최저매각가의 {req_dep_pct}% 자동 상향"
            if liquidity.get("is_resale_auction")
            else "일반 입찰보증금 = 최저매각가의 10%"
        )
        reg_cap_str = (
            f" · **2026 시가 구간 절대캡**: {liquidity['regulated_loan_cap_label']}"
            if liquidity.get("regulated_loan_cap") is not None
            else ""
        )
        dsr_info = liquidity.get("stress_dsr_info") or {}
        dsr_ref = dsr_info.get("reference_limits_by_income") or {}
        dsr_line = (
            f"- **스트레스 DSR(+{dsr_info.get('stress_addon_pct', 3.0)}%p, 적용금리 {dsr_info.get('applied_stress_rate_pct', 7.2)}%, 30년 원리금균등 DSR 40%)**: "
            + (
                f"입력 연소득 {_fmt_man(dsr_info['annual_income'])} 기준 한도 **{_fmt_man(dsr_info['dsr_loan_limit'])}** 적용"
                if dsr_info.get("dsr_loan_limit") is not None
                else (
                    f"참고 한도 (연소득 7천만: {_fmt_man(dsr_ref.get('7천만원', 0))} / "
                    f"1억: {_fmt_man(dsr_ref.get('1억원', 0))} / "
                    f"1.5억: {_fmt_man(dsr_ref.get('1.5억원', 0))})"
                )
            )
        )
        lines.extend(
            [
                "",
                "## 6. 💰 자금 유동성 확인 및 가용 대출·레버리지 전략 분석",
                f"- **규제지역 기준**: **{reg_info['zone_label']}** ({reg_info['district_name']}) — 생애최초 LTV {int(reg_info['first_time_ltv']*100)}% / 일반 경락잔금대출 LTV {liquidity['bridge_loan_ltv_pct']}%{reg_cap_str}",
                dsr_line,
                f"- **검토 대상 전략 ({len(selected_strats)}개 선택)**: {', '.join(s['name'] for s in selected_strats)}",
                f"- **① 입찰 당일 필수 현금 ({dep_label})**: **{_fmt_man(req_dep_amt)}** ({req_dep_amt:,}원)",
            ]
        )
        if liquidity.get("is_resale_auction"):
            lines.append(
                f"  - 🚨 **재매각 특별매각조건 보증금 자동 상향 적용**: 최저가의 20%~30% (**{_fmt_man(liquidity['bid_deposit_20pct'])} ~ {_fmt_man(liquidity['bid_deposit_30pct'])}**) 현금 수표 준비 필수"
            )
        elif liquidity.get("is_abnormal_low_min_bid"):
            lines.append(
                f"  - 🚨 **재매각 특별매각조건 해당 시 입찰보증금 상향 주의 (최저가의 20%~30%)**: **{_fmt_man(liquidity['bid_deposit_20pct'])} ~ {_fmt_man(liquidity['bid_deposit_30pct'])}** 현금 수표 준비 필수 (매각물건명세서 특별매각조건 확인)"
            )
        lines.append(
            f"- **② 적정가 낙찰 시 총 필요 자금 (적정 추천 입찰가 {_fmt_man(liquidity['target_bid'])} + 누적 관리비·명도·취득세 {_fmt_man(liquidity['add_costs'])})**: **{_fmt_man(liquidity['total_required_funds'])}** ({liquidity['total_required_funds']:,}원)"
        )
        if not liquidity.get("is_share_sale"):
            lines.append(
                f"- **③ 전세 세팅 시 명도 전 브릿지 구간 실제 현금 피크 (일반 경락대출 LTV {liquidity['bridge_loan_ltv_pct']}% = {_fmt_man(liquidity['bridge_loan_max'])} 차감)**: **{_fmt_man(liquidity['bridge_cash_peak'])}** ({liquidity['bridge_cash_peak']:,}원)"
            )
        if available_cash is not None and available_cash > 0:
            lines.append(
                f"- **💵 현재 보유 가용 현금(자기자본 설정값)**: **{_fmt_man(available_cash)}** ({available_cash:,}원)"
            )

        lines.extend(
            [
                "",
                "### 📊 선택 전략별 매물 요건 부합 여부 · 예상 한도 · 필요 현금 유동성 비교표",
                "| 전략 수단 | 매물 요건 판정 (면적/가격/지역/종류) | 예상 최대 조달(대출/전세) 한도 | 잔금 시 필요 자기자본 | 유동성 종합 판정 |",
                "| :--- | :--- | :--- | :--- | :--- |",
            ]
        )
        for s in selected_strats:
            lines.append(
                f"| **{s['name']}** | {s['eligibility_status']} | **{_fmt_man(s['max_financing'])}** | **{_fmt_man(s['required_self_cash'])}** | {s['cash_verdict']} |"
            )

        lines.append("")
        lines.append("### 🔍 전략별 실무 실행 체크포인트 (제미나이 상담 검증 항목)")
        for s in selected_strats:
            clean_note = (s.get("sub_note") or "").strip().rstrip(".")
            clean_cp = (s.get("checkpoint") or "").strip()
            if clean_note and clean_cp:
                lines.append(f"- **{s['name']}**: {clean_note}. 👉 *{clean_cp}*")
            elif clean_note:
                lines.append(f"- **{s['name']}**: {clean_note}.")
            elif clean_cp:
                lines.append(f"- **{s['name']}**: 👉 *{clean_cp}*")

    if include_prompt:
        q_section_no = 7 if selected_strats else 6
        if prop.is_share_auction:
            lines.extend(
                [
                    "",
                    "---",
                    "",
                    f"## {q_section_no}. 🚨 지분매각(공유지분) 특수물건 AI 심층 토론 핵심 질문",
                    "본 물건은 **전체(100%) 소유권이 아닌 지분매각(공유지분 경매) 물건**입니다. 단순 저가 급매물로 착각하지 말고 지분 경매 전문가 관점에서 아래 4가지를 분석해 주세요:",
                    "1. **지분 비율 기반 실제 가치 및 입찰가 적정성 검증**: 해당 단지의 100% 전체 실거래 시세에 실제 매각 지분 비율(예: 1/2 등)을 곱한 환산 가치 대비 현재 감정가·최저가가 진짜 저렴한지, 공유지분 특성 할인율(15~30%)을 반영했을 때 수익이 남는 상한 입찰가는 얼마인지 계산해 주세요.",
                    "2. **공유자 우선매수신고권 & 지분 협상 / 소송 출구 전략**: 타 공유자가 입찰 당일 '공유자 우선매수신고권'을 행사할 가능성과 대응 전략은 무엇이며, 낙찰 후 ① 타 공유자에게 내 지분을 매도 협상하는 방안, ② 공유물분할청구소송(대금분할·형식적 경매) 진행 시 예상 기간(1~2년)과 소송 비용을 비교해 주세요.",
                    "3. **전액 현금 조달 및 자금 묶임(유동성) 리스크**: 지분매각은 일반 1·2금융권 경락잔금대출, 신생아특례·생애최초 정책모기지, 전세 세팅(HUG 126%)이 원천 불가합니다. 잔금 전액 현금 투입 후 소송 종료까지 자금이 묶이는 기회비용과 현금흐름 리스크를 평가해 주세요.",
                    "4. **부당이득반환청구(임료 상당액) 및 입찰 포기(패스) 기준**: 점유 중인 타 공유자를 상대로 지분 비율만큼의 월세 상당액(부당이득반환청구) 회수가 현실적으로 가능한지, 그리고 일반 실거주/레버리지 투자자 입장에서 이 물건을 **과감히 패스(입찰 포기)해야 할 명확한 기준**을 제시해 주세요.",
                ]
            )
        else:
            lines.extend(
                [
                    "",
                    "---",
                    "",
                    f"## {q_section_no}. 생성형 AI(Gemini 등)와 토론하고 싶은 핵심 질문",
                    "위 매물 상세 데이터와 자금 유동성 시뮬레이션을 바탕으로 아래 항목들에 대해 전문가 관점의 의견을 제시해 주세요:",
                    "1. **시세 및 입찰가 적정성 검증**: 6대 플랫폼 데이터(실거래가, 호가, 공시가 등)에 비추어 볼 때 산출된 추정 시세와 '적정 추천 입찰가'가 합리적인지, 현장 응찰 경쟁률을 고려할 때 얼마를 쓰는 것이 가장 유리할지 분석해 주세요.",
                    "2. **권리·점유·미납관리비 리스크 체크**: 현재 파악된 점유관계(소유자/임차인)와 말소기준권리, 미납관리비 내역 외에 입찰 전 현장 임장이나 법원 기록에서 추가로 반드시 확인해야 할 숨은 리스크가 있을지 짚어 주세요.",
                ]
            )
            if selected_strats:
                lines.extend(
                    [
                        f"3. **💰 선택 전략({strat_names_str}) 가용성 및 자금 유동성 정밀 검증**:",
                        f"   - 내가 선택한 전략들(**{strat_names_str}**) 중 이 매물({prop.property_type}, 전용 {prop.exclusive_area_m2}㎡, 예상 낙찰가 {_fmt_man(liquidity['target_bid'])})에서 **실제로 실행 가능한 최적의 수단과 조합**은 무엇인가요?",
                        "   - 경매 낙찰 특성상 잔금일에 정책대출(신생아 특례 대출, 생애최초 디딤돌/보금자리론 등)을 바로 실행할 수 있는지, 아니면 **1·2금융권 경락잔금대출(중도상환수수료 면제/저율 상품)로 먼저 잔금을 치르고 소유권이전·명도 직후 정책대출이나 전세보증금으로 대환(갈아타기)**하는 브릿지 전략이 필요한지 구체적인 실행 순서를 짜주세요.",
                        f"   - 입찰보증금({_fmt_man(liquidity['bid_deposit_10pct'])}) 납부 → 잔금 납부 → 취등록세·미납관리비·명도비 지출까지 시기별로 **현금 유동성 병목(Cash Flow 부족)**이 발생하지 않도록 타임라인별 필요 현금을 점검해 주세요.",
                    ]
                )
            else:
                lines.append(
                    "3. **자금 조달 및 출구 전략(Exit Plan)**: 낙찰 후 ① 전세보증보험(126%)에 맞춘 전세 세팅(레버리지), ② 단기 매도 차익 실현, ③ 실거주 또는 재개발/장기 보유 중 어떤 전략이 가장 수익률과 안전성이 높을지 비교해 주세요."
                )
            lines.append(
                "4. **명도 협상 시나리오**: 현재 점유자 조건에서 원만하고 빠른 명도를 이끌어내기 위한 적정 이사비(명도협의금) 수준과 협상 팁을 제안해 주세요."
            )

    return "\n".join(lines)


def build_bulk_ai_discussion_text(
    props: List[AuctionProperty],
    include_prompt: bool = True,
    strategies: Optional[Any] = None,
    available_cash: Optional[int] = None,
) -> str:
    """
    추출된 여러 경매 매물(예: 매력 매물 전체 목록)을 한 번에 생성형 AI에게 전달하여
    우선순위 비교·자금 유동성 수단 매칭·포트폴리오 선정 토론을 할 수 있도록 구조화된 텍스트를 생성합니다.
    """
    selected_keys = parse_strategy_list(strategies)
    strat_names = [FUNDING_STRATEGY_CATALOG[k]["short_name"] for k in selected_keys]
    strat_names_str = ", ".join(strat_names) if strat_names else "일반 자금조달"

    lines: List[str] = []
    if include_prompt:
        lines.extend(
            [
                f"# 🤖 AuctionRadar 추출 경매 매물 ({len(props)}건) 종합 비교 · 자금 유동성({strat_names_str}) 및 최우선 입찰 선정 토론 요청",
                "",
                f"아래는 AuctionRadar에서 추출된 경매 매물 총 **{len(props)}건**의 상세 분석 및 자금 유동성 시뮬레이션 데이터입니다.",
                f"부동산 경매 및 금융·투자 전략 전문가로서 각 매물의 **권리 안전성, 시세 대비 안전마진, 입지/재개발 호재, 그리고 선택한 자금 조달 전략({strat_names_str}) 적용 가능성 및 필요 현금 유동성**을 비교 분석하고, 나에게 가장 추천하는 **TOP 1~3순위 물건과 자금 조달·입찰 전략**을 제안해 주세요.",
                "",
                "---",
                "",
            ]
        )

    lines.append("## 📊 추출 매물 핵심 요약 비교표 (자금 유동성 전략 포함)")
    lines.append(
        "| 순번 | 사건번호 | 물건종류/면적 | 소재지 | 추천적정입찰가 | 추정시세 | 예상순마진 | 입찰보증금(10%) | 신생아특례 | 생애최초(80%) | 126%무피 |"
    )
    lines.append(
        "| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |"
    )
    for idx, p in enumerate(props, 1):
        rec = p.recommendation
        opt_bid = _fmt_man(rec.optimal_bid) if rec else "-"
        mkt_val = _fmt_man(rec.estimated_market_value) if rec else "-"
        net_prof = f"+{_fmt_man(rec.expected_net_profit)}" if rec else "-"
        bid_dep = _fmt_man(int(round(p.min_bid_price * 0.10, -4)))
        is_officetel = "오피스텔" in p.property_type
        target_val = rec.optimal_bid if rec else p.min_bid_price
        if p.is_share_auction:
            newborn_str = "🚫지분불가"
            first_str = "🚫지분불가"
            zero_str = "🚫지분불가"
            type_label = f"🚨지분/{p.property_type}({p.exclusive_area_m2}㎡)"
        else:
            newborn_ok = (not is_officetel) and (p.exclusive_area_m2 <= 85.0) and (target_val <= 900_000_000)
            first_ok = not is_officetel
            newborn_str = "✅가능" if newborn_ok else "⚠️제외"
            first_str = "✅가능" if first_ok else "⚠️제한"
            zero_str = "💎가능" if p.official_price.can_zero_gap_invest else "일부투입"
            type_label = f"{p.property_type}({p.exclusive_area_m2}㎡)"
        lines.append(
            f"| {idx} | [{p.case_no} (물건번호 {p.item_no})] | {type_label} | {p.address} | **{opt_bid}** | {mkt_val} | **{net_prof}** | {bid_dep} | {newborn_str} | {first_str} | {zero_str} |"
        )

    lines.append("\n---\n")

    for idx, p in enumerate(props, 1):
        lines.append(f"# [매물 {idx}] [{p.case_no} (물건번호 {p.item_no})] — {p.address}")
        lines.append(
            build_ai_discussion_text(
                p,
                include_prompt=False,
                strategies=selected_keys,
                available_cash=available_cash,
            )
        )
        lines.append("\n---\n")

    if include_prompt:
        lines.extend(
            [
                "## 💡 생성형 AI(Gemini 등)에게 요청하는 비교 토론 주제",
                "1. **최우선 입찰 추천 순위 (TOP 3)**: 위 매물들 중 안전마진, 환금성(매도/전세 수요), 입지 호재를 종합했을 때 어떤 순서로 입찰을 검토해야 할까요?",
                f"2. **자금 유동성 및 대출 전략({strat_names_str}) 매칭**: 내 가용 자금 조건에서 ① 신생아 특례 디딤돌 대출, ② 생애최초 LTV 80% 주담대, ③ 경매 경락잔금대출 후 대환, ④ 전세보증보험(126%) 세팅 중 각 매물별로 가장 유리하고 실현 가능한 자금 조달 수단은 무엇인가요?",
                "3. **매물별 핵심 주의사항 및 현금흐름 체크**: 각 매물별로 입찰가 산정 및 잔금 납부 과정에서 가장 주의해야 할 유동성 변수나 현장 임장 체크포인트를 비교해 주세요.",
            ]
        )

    return "\n".join(lines)


def build_country_house_ai_discussion_text(
    item: CountryHouseAuction,
    include_prompt: bool = True,
    strategies: Optional[Any] = None,
    available_cash: Optional[int] = None,
) -> str:
    """
    전원주택·단독주택·타운하우스 경매 물건의 토지(지목·면적)·건물(연식·구조·층수)·권리·감정평가요항표·
    사용자 메모를 생성형 AI(Gemini, ChatGPT, Claude 등) 토론용 마크다운 텍스트로 구조화합니다.
    """
    from urllib.parse import quote

    selected_keys = parse_strategy_list(strategies)
    strat_names = [FUNDING_STRATEGY_CATALOG[k]["short_name"] for k in selected_keys]
    strat_names_str = ", ".join(strat_names) if strat_names else "일반 경락잔금대출 / 현금"

    addr_display = item.jibun_address or item.road_address or "-"
    kakao_map_url = (
        f"https://map.kakao.com/link/map/{quote(addr_display)},{item.lat},{item.lng}"
        if (item.lat is not None and item.lng is not None)
        else f"https://map.kakao.com/?q={quote(addr_display)}"
    )
    kakao_rv_url = (
        f"https://map.kakao.com/link/roadview/{item.lat},{item.lng}"
        if (item.lat is not None and item.lng is not None)
        else ""
    )

    ratio_pct = item.min_bid_ratio_pct
    discount_pct = round(max(0.0, 100.0 - ratio_pct), 1) if item.appraisal_price > 0 else 0.0
    bid_deposit = int(round(item.min_bid_price * 0.10, -4)) if item.min_bid_price > 0 else 0
    price_per_land_py = (
        int(round(item.min_bid_price / item.land_pyeong, -4))
        if item.land_pyeong > 0 and item.min_bid_price > 0
        else 0
    )
    appraisal_per_land_py = (
        int(round(item.appraisal_price / item.land_pyeong, -4))
        if item.land_pyeong > 0 and item.appraisal_price > 0
        else 0
    )

    built_str = (
        f"{item.built_year}년 준공 ({item.building_age_years}년차 · {item.age_grade})"
        if item.built_year
        else f"미확인 ({item.age_grade})"
    )
    if item.approval_date:
        built_str += f" / 사용승인일 {item.approval_date}"
    if item.built_year_source and item.built_year_source != "미확인":
        built_str += f" [{item.built_year_source}]"

    lines: List[str] = []
    if include_prompt:
        lines.extend(
            [
                f"# 🤖 [전원주택·단독주택 경매 AI 심층 토론 요청] {item.case_no} (물건번호 {item.item_no}) — {item.house_category}",
                "",
                "당신은 **대한민국 전원주택·단독주택 경매, 토지·건축법(맹지·도로·농지·제시외건물), 권리분석 및 실거주/투자 리모델링 전문가**입니다.",
                "아래 대법원 경매 물건 데이터를 바탕으로 **토지/진입도로 리스크, 건물 연식·구조별 수리비, 권리·제시외·농취증 여부, 적정 입찰가 구간, 현장 임장 체크리스트**를 현실적이고 객관적으로 분석하고 토론해 주세요.",
                "",
                "---",
                "",
            ]
        )

    lines.extend(
        [
            "## 1. 사건 및 기본 물건 정보",
            f"- **사건번호 / 물건번호**: `{item.case_no}` (물건번호 {item.item_no} · 법원코드 `{item.court_code}`)",
            f"- **관할법원 / 담당계**: {item.court_name or '-'}" + (f" {item.dept_name}" if item.dept_name else ""),
            f"- **물건 분류 / 법원 용도**: **{item.house_category}** (법원 원천: {item.usage_name})",
            f"- **진행상태 / 매각기일**: {item.status} / **{item.auction_date or '미정'}** (유찰 {item.failed_count}회)",
            f"- **지번 주소**: {item.jibun_address or '-'}",
        ]
    )
    if item.road_address:
        lines.append(f"- **도로명 주소**: {item.road_address}")
    lines.append(f"- **카카오맵 링크**: {kakao_map_url}")
    if kakao_rv_url:
        lines.append(f"- **카카오 로드뷰 링크**: {kakao_rv_url}")
    if not item.detail_fetched:
        lines.append(
            "- **참고(데이터 수준)**: 현재 대법원 목록 기본정보 기준입니다. (상세조회 미실행 상태 — 연식·감정평가요항표 일부 누락 가능)"
        )

    lines.extend(
        [
            "",
            "## 2. 가격 및 유찰 현황",
            f"- **감정평가액**: {_fmt_man(item.appraisal_price)} ({item.appraisal_price:,}원)",
            f"- **최저매각가격**: **{_fmt_man(item.min_bid_price)}** ({item.min_bid_price:,}원) — 감정가 대비 **{ratio_pct}%** (할인율 -{discount_pct}%)",
            f"- **유찰 횟수**: {item.failed_count}회",
            f"- **입찰보증금 (최저가 10% 기준)**: {_fmt_man(bid_deposit)} (※ 재매각 시 20~30% 확인 필요)",
        ]
    )
    if price_per_land_py > 0:
        lines.append(
            f"- **전체 토지 기준 평당가(건물 포함 단순 환산)**: 최저가 기준 약 **{_fmt_man(price_per_land_py)}/평** (감정가 기준 약 {_fmt_man(appraisal_per_land_py)}/평)"
        )

    lines.extend(
        [
            "",
            "## 3. 토지 · 건물 스펙 및 노후도",
            f"- **전체 토지면적**: **{item.land_pyeong}평** ({item.land_area_m2:.2f}㎡) / 대지(주택부지) {item.residential_land_pyeong}평 ({item.residential_land_m2:.2f}㎡)",
            f"- **지목별 토지 내역**: {item.land_breakdown or '정보 없음'}",
            f"- **건물 연면적**: **{item.building_pyeong}평** ({item.building_area_m2:.2f}㎡)",
            f"- **준공연도 / 연식**: {built_str}",
            f"- **주구조 / 지붕 / 층수**: {item.structure_type or '-'} / {item.roof_type or '-'} / {item.floors_info or '-'}",
        ]
    )
    if item.building_detail_raw:
        lines.append(f"- **건물 층별 원문 내역**:\n  ```\n  {item.building_detail_raw.strip()}\n  ```")

    lines.extend(
        [
            "",
            "## 4. 권리분석 · 특이사항 · 감정평가요항표",
            f"- **지분매각 여부**: {'🚨 예 (지분매각 — 공유자 우선매수신고권·대출제한 주의!)' if (item.is_share_sale or item.is_share_auction) else '아니오 (전체 매각)'}",
            f"- **일괄매각 여부**: {'예 (일괄매각)' if item.is_bulk_sale else '단독/일반'}",
            f"- **제시외 건물 포함 여부**: {'⚠️ 제시외 건물 기재 있음 (매각 포함/제외 및 법정지상권 확인 필수)' if item.has_unlisted_building else '특이 기재 없음'}",
            f"- **용도지역/지구**: {item.zoning or '정보 없음'}",
            f"- **말소기준권리 요약**: {item.base_right_info or '입찰 전 매각물건명세서·등기부등본 확인 필요'}",
            f"- **매수인 인수/특수권리**: {item.assumed_rights_note or '특이 기재 없음 (선순위 임차인·유치권·분묘기지권 등 매각물건명세서 최종 확인)'}",
            f"- **물건 비고**: {item.remarks or '없음'}",
        ]
    )
    if item.location_summary:
        lines.append(f"- **위치 및 주위환경**: {item.location_summary}")
    if item.building_summary:
        lines.append(f"- **건물 구조·마감·설비**: {item.building_summary}")
    if item.user_memo:
        lines.append(f"- **📝 나의 현장/로드뷰 메모**: {item.user_memo}")

    lines.extend(
        [
            "",
            "## 5. 나의 자금 조달 조건 (참고)",
            f"- **검토 중인 자금 전략**: {strat_names_str}",
            f"- **보유 가용 현금**: {_fmt_man(available_cash) if (available_cash and available_cash > 0) else '미입력 (대출 + 자기자본 시나리오 함께 제안 요청)'}",
            "- ※ 단독·전원주택은 아파트 대비 은행 감정평가 보수성(LTV 축소 가능), 농지 포함 시 농지취득자격증명서(매각허가결정 전 제출), 리모델링/난방/정화조 보수 예비비 및 취득세·명도비를 함께 고려해야 합니다.",
        ]
    )

    if include_prompt:
        lines.extend(
            [
                "",
                "---",
                "",
                "## 💡 제미나이(Gemini)에게 요청하는 핵심 토론 주제",
                "1. **토지·도로·지목 리스크 진단**: 지목별 내역(`전·답·임야·도로` 혼재 여부)과 위치 설명을 보고 ① **맹지/사도 통행권 리스크**, ② **농지취득자격증명서** 필요 여부, ③ 용도지역상 증축/신축·개발 제약을 점검해 주세요.",
                "2. **건물 노후도·제시외·예상 수리비**: 준공연도와 주구조(목조/철근콘크리트/경량철골/벽돌 등), 제시외 건물 기재 여부를 바탕으로 **위반건축물(이행강제금)·법정지상권 위험**과 **입주 전 예상 리모델링/단열·누수·난방(LPG/기름/지열)·정화조 보수비 범위**를 추정해 주세요.",
                "3. **권리분석 및 명도 난이도**: 말소기준권리·인수권리·물건 비고에서 놓치면 안 되는 독소 조항이 있는지, 단독/전원주택 특성상 점유자 명도(유치권·가재도구·텃밭 농작물 등)에서 주의할 점을 짚어 주세요.",
                "4. **적정 입찰가 구간 & 환금성 평가**: 인근 전원주택/토지 시세 감각과 현재 최저가(토지 평당가·할인율)를 고려해 **보수적 / 적정 / 공격적 입찰가 가이드**와, 향후 매도 시 **환금성·보유비용 리스크**를 솔직하게 평가해 주세요.",
                "5. **현장 임장 & 로드뷰 필수 체크리스트 5가지**: 입찰 전 반드시 확인해야 할 항목(일조·향, 겨울철 제설·경사도, 상수도/지하수/오폐수, 축사·송전탑 등 혐오시설, 이웃 경계 침범 등)을 이 물건에 맞춰 5가지로 정리해 주세요.",
            ]
        )

    return "\n".join(lines)




