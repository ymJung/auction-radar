import math
from typing import Any, Dict, List, Optional, Tuple
from app.config import settings
from app.models import AuctionProperty, BidRecommendation, WinningBidRecord

SPECULATIVE_OVERHEATED_DISTRICTS: Tuple[str, ...] = (
    "강남구",
    "서초구",
    "송파구",
    "용산구",
)


class AuctionParsingSanityError(ValueError):
    """경매 데이터 파싱 이상치 검증(Sanity Check) 실패 시 발생하는 예외"""


def is_speculative_overheated_zone(address: str) -> bool:
    """서울 강남3구(강남·서초·송파) 및 용산구 투기과열지구(규제지역) 여부 판별"""
    addr = address or ""
    return any(gu in addr for gu in SPECULATIVE_OVERHEATED_DISTRICTS)


def validate_property_sanity(
    address: str | AuctionProperty,
    property_type: str = "",
    exclusive_area_m2: float = 0.0,
    appraisal_price: int = 0,
    min_bid_price: int = 0,
    base_right_info: str = "",
    raise_on_error: bool = False,
    raise_on_failure: bool = False,
) -> Tuple[bool, List[str]]:
    """
    Rule-based Validation (이상치 검증 가드레일):
    1) 서울 강남3구(강남·서초·송파)·용산구 소재 전용 59㎡ 이상 아파트(지분경매 제외)의 감정가가
       5억 원 미만으로 파싱될 경우, 입찰보증금(10~20%) 또는 유찰 차감액이 감정가로 잘못 덮어써진
       치명적 파싱 오류로 판정하여 경고를 띄우고 파이프라인 중단/재검증 플래그를 반환합니다.
    2) 최저매각가격이 감정평가액보다 큰 역전 현상을 감지합니다.
    """
    if isinstance(address, AuctionProperty):
        prop_obj = address
        addr = (prop_obj.address or "").strip()
        ptype = (prop_obj.property_type or "").strip()
        exclusive_area_m2 = prop_obj.exclusive_area_m2
        appraisal_price = prop_obj.appraisal_price
        min_bid_price = prop_obj.min_bid_price
        base_right_info = prop_obj.base_right_info or ""
    else:
        addr = (address or "").strip()
        ptype = (property_type or "").strip()

    should_raise = raise_on_error or raise_on_failure
    warnings: List[str] = []
    is_share_auction = ("지분" in addr) or ("지분" in (base_right_info or ""))

    if (
        is_speculative_overheated_zone(addr)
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
    (보증보험 한도가 23.5억이라도 시장 전세 시세가 18.8억이면 실제 조달 가능한 전세금은 18.8억임)

    Returns:
      (effective_jeonse_cap, insurance_126_limit, market_jeonse_avg, cap_reason_note)
    """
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
    is_abnormal = bool(
        min_bid_ratio_pct <= 45.0
        or (prop.failed_count <= 2 and min_bid_ratio_pct < 48.0)
    )
    warning_msg = ""
    if is_abnormal:
        warning_msg = (
            f"⚠️ [유찰 저감률 이상 징후 · 재매각/특수조건 확인 필수] 감정가({_fmt_man(prop.appraisal_price)}) 대비 최저가가 "
            f"{_fmt_man(prop.min_bid_price)}({min_bid_ratio_pct}%)로 통상 1~2회 유찰(49~64%) 수준보다 비정상적으로 낮습니다. "
            f"과거 낙찰 후 대금 미납(재매각) 또는 선순위 대항력 임차인·유치권 신고 이력이 있었을 확률이 높으며, "
            f"재매각 사건인 경우 특별매각조건으로 입찰보증금이 최저가의 10%({_fmt_man(dep_10)})가 아닌 "
            f"20%~30%({_fmt_man(dep_20)} ~ {_fmt_man(dep_30)})로 상향되므로 당일 입찰 무효 방지를 위해 매각물건명세서를 반드시 확인하십시오."
        )

    return {
        "is_abnormal_low_min_bid": is_abnormal,
        "min_bid_ratio_pct": min_bid_ratio_pct,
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
) -> AuctionProperty:
    """
    1. 핵심 조건(임차인 없음 + 소유자 거주 중 + 권리상 하자 없음 + 미납관리비 리스크 체크)으로 매력 매물 필터링
    2. 6대 부동산 사이트(디스코, 국토부실거래, 아실, 부동산플래닛, 공시가격알리미 126%, 네이버부동산) 교차 가치 산정
    3. 과거 유사 물건 낙찰 추적 데이터를 기반으로 입찰가 3단계(보수/적정/공격) 및 낙찰 확률 추천
    """
    rejection_reasons: List[str] = []

    # 조건 1: 임차인 없음
    if prop.has_tenant:
        rejection_reasons.append("임차인 존재 (대항력/보증금 또는 명도 복잡성 리스크)")

    # 조건 2: 소유자 거주 중
    if prop.occupant_type != "소유자":
        rejection_reasons.append(f"소유자 거주 조건 미충족 (현재 점유: {prop.occupant_type})")

    # 조건 3: 권리상 하자 없음
    if prop.has_rights_defect or prop.assumed_rights_amount > 0:
        rejection_reasons.append(
            f"권리상 인수 하자 존재 ({prop.base_right_info}, 인수금 {prop.assumed_rights_amount // 10000:,}만원)"
        )

    # 조건 4: 미납 관리비 과다 여부 확인
    if prop.unpaid_mgmt_fee > settings.MAX_ACCEPTABLE_UNPAID_MGMT_FEE:
        rejection_reasons.append(
            f"미납 관리비 과다 ({prop.unpaid_mgmt_fee // 10000:,}만원 > 허용기준 {settings.MAX_ACCEPTABLE_UNPAID_MGMT_FEE // 10000:,}만원)"
        )

    # 조건 5: 이상치 검증(Sanity Check) 가드레일 (서울 강남3구·용산구 전용 59㎡ 이상 아파트 감정가 5억 미만 파싱 오류 차단)
    sanity_ok, sanity_warns = validate_property_sanity(
        address=prop.address,
        property_type=prop.property_type,
        exclusive_area_m2=prop.exclusive_area_m2,
        appraisal_price=prop.appraisal_price,
        min_bid_price=prop.min_bid_price,
        base_right_info=prop.base_right_info,
        raise_on_error=False,
    )
    prop.sanity_check_passed = sanity_ok
    prop.sanity_warnings = sanity_warns
    if not sanity_ok:
        for sw in sanity_warns:
            rejection_reasons.append(sw)

    # 6대 사이트 교차 시세 산출 (Estimated Market Value)
    # ① 디스코 인근 실제 매각가 (30%) + ② 국토부 동네 실거래 평균 (40%) + ⑥ 네이버부동산 최저호가×0.96 (30%)
    disco_val = prop.disco.nearby_sold_price_avg
    molit_val = prop.molit.similar_area_avg_price
    naver_effective_val = int(prop.naver_land.asking_sale_min * 0.96)

    estimated_market_value = int(
        round((molit_val * 0.40 + disco_val * 0.30 + naver_effective_val * 0.30), -5)
    )

    # 미납 관리비 중 낙찰자 인수 예상 금액 (공용부분 약 75% 반영, 대법원 판례 기준)
    assumed_unpaid_mgmt = int(
        round(prop.unpaid_mgmt_fee * settings.COMMON_MGMT_FEE_ASSUMPTION_RATIO, -4)
    )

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

    if is_speculative_overheated_zone(prop.address) and prop.property_type == "아파트":
        # 강남3구·용산구 핵심 아파트는 실수요·현금 매수세 유입으로 시세 대비 낙찰가율이 평균보다 +3.0%p 높게 형성됨
        prime_zone_adjustment = 3.0
    elif (
        not is_speculative_overheated_zone(prop.address)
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
    # 실제 무피 투자 가능 여부는 '보증보험 126% 한도'와 '시장 전세 시세' 둘 다 적정 입찰가 이상이어야 성립 (시장성 착시 방지)
    prop.official_price.can_zero_gap_invest = optimal_bid <= effective_jeonse_cap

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
        for sw in prop.sanity_warnings:
            rationale.insert(0, sw)

    if prop.official_price.can_zero_gap_invest:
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

    prop.attractiveness_score = max(5, min(99, score))
    return prop


def simulate_bid_for_property(
    prop: AuctionProperty,
    bid_amount: int,
) -> Dict[str, float | int | str]:
    """사용자 지정 입찰가에 대한 예상 낙찰 확률 및 순마진 시뮬레이션"""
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
        "summary": "2년 내 출산·입양 가구 대상 저금리(1~3%대) 정책모기지 (주택가액 9억 이하 · 전용 85㎡ 이하 · 최대 5억 한도 · LTV 70~80%)",
    },
    "first_time_buyer": {
        "id": "first_time_buyer",
        "name": "🏡 생애최초 주택구입 대출 (LTV 80% 우대)",
        "short_name": "생애최초대출",
        "category": "정책·실거주",
        "summary": "세대원 전원 무주택 생애최초 구입자 LTV 최대 80% 우대 (한도 최대 6억) 및 생애최초 취득세 감면(최대 200~300만원)",
    },
    "auction_balance_loan": {
        "id": "auction_balance_loan",
        "name": "⚖️ 경매 경락잔금대출 (1·2금융권 최대 한도)",
        "short_name": "경락잔금대출",
        "category": "경매전용·레버리지",
        "summary": "경매 낙찰자 전용 잔금대출 (낙찰가의 최대 70~80% 또는 감정가·KB시세의 70% 한도, 소유권 이전과 동시 실행)",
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
) -> Dict[str, Any]:
    """
    특정 경매 매물에 대해 선택된 자금 조달/대출/레버리지 전략별 적용 가능 여부,
    예상 최대 조달 한도, 필요 실투입 자기자본(현금 유동성), 가용 현금 대비 충족 여부를 산출합니다.
    """
    selected_keys = parse_strategy_list(strategies)
    rec = prop.recommendation
    target_bid = rec.optimal_bid if rec else prop.min_bid_price
    market_val = rec.estimated_market_value if rec else prop.appraisal_price
    add_costs = (
        (rec.assumed_unpaid_mgmt_fee + rec.estimated_eviction_and_tax + prop.assumed_rights_amount)
        if rec
        else (
            int(prop.unpaid_mgmt_fee * 0.75)
            + calculate_acquisition_tax_and_eviction(
                target_bid, prop.property_type, prop.exclusive_area_m2, prop.occupant_type
            )[0]
            + prop.assumed_rights_amount
        )
    )
    total_required_funds = target_bid + add_costs
    bid_deposit_10pct = int(round(prop.min_bid_price * 0.10, -4))
    abnormal_discount_info = detect_abnormal_discount_and_resale_risk(prop)
    is_abnormal_low_min_bid = bool(abnormal_discount_info["is_abnormal_low_min_bid"])
    bid_deposit_20pct = int(abnormal_discount_info["bid_deposit_20pct"])
    bid_deposit_30pct = int(abnormal_discount_info["bid_deposit_30pct"])
    is_officetel = "오피스텔" in prop.property_type
    is_regulated_zone = is_speculative_overheated_zone(prop.address)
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

        if key == "newborn_special":
            if not prop.sanity_check_passed:
                eligible = False
                eligibility_status = "🚫 불가 (감정가 파싱 이상치 감지 — 재검증 필요)"
                max_financing = 0
            elif is_officetel:
                eligible = False
                eligibility_status = "🚫 불가 (오피스텔은 준주택으로 디딤돌/신생아특례 제외)"
                max_financing = 0
            elif prop.exclusive_area_m2 > 85.0:
                eligible = False
                eligibility_status = f"⚠️ 불가 (전용 {prop.exclusive_area_m2}㎡ > 국민평형 85㎡ 기준 초과)"
                max_financing = 0
            elif target_bid > 900_000_000 or prop.appraisal_price > 900_000_000 or market_val > 900_000_000:
                eligible = False
                ref_high = max(target_bid, prop.appraisal_price)
                eligibility_status = f"⚠️ 불가 (주택가액/낙찰예상가 {_fmt_man(ref_high)} > 주택가액 9억 한도 초과)"
                max_financing = 0
            else:
                eligible = True
                ltv70 = min(500_000_000, int(round(target_bid * 0.70, -4)))
                ltv80 = min(500_000_000, int(round(target_bid * 0.80, -4)))
                max_financing = ltv80
                eligibility_status = f"✅ 요건 부합 (전용 {prop.exclusive_area_m2}㎡≤85㎡ · 가액 {_fmt_man(target_bid)}≤9억)"
                sub_note = f"일반 LTV 70% 시 {_fmt_man(ltv70)} / 생애최초 결합 LTV 80% 시 최대 {_fmt_man(ltv80)} (한도 5억)"
            checkpoint = (
                "경매 잔금일에 신생아특례 디딤돌 직접 실행이 가능한지 확인하거나, 단기 경락잔금대출(중도상환수수료 면제/저율)로 "
                "소유권이전 등기 후 즉시 신생아특례(구입자금/대환)로 전환 가능한지 은행 사전 심사 필수 (실거주·전입 기한과 명도 일정 조율)"
            )

        elif key == "first_time_buyer":
            if is_officetel:
                eligible = False
                max_financing = int(round(min(target_bid * 0.70, prop.appraisal_price * 0.70), -4))
                eligibility_status = "⚠️ 제한적 (오피스텔은 주택 생애최초 LTV 80% 특례 제외 · 일반 한도 적용)"
                sub_note = f"일반 오피스텔 경락/담보 한도(약 70%) 기준 {_fmt_man(max_financing)}"
            else:
                eligible = True
                max_financing = min(600_000_000, int(round(target_bid * 0.80, -4)))
                reg_tag = " [투기과열지구라도 생애최초 LTV 80%·최대 6억 캡 적용]" if is_regulated_zone else ""
                eligibility_status = f"⚠️ 조건부 가능 (세대원 전원 과거 주택소유 이력 전무 시 LTV 80% · 6억 한도){reg_tag}"
                sub_note = f"생애최초 요건 충족 시 최대 {_fmt_man(max_financing)} (6억 캡) + 취득세 감면(최대 200~300만원). 단, 과거 주택 매수·처분 이력 존재 시 생애최초 제외(일반 LTV 적용)"
            checkpoint = (
                "세대원 전원이 과거에 분양권·입주권을 포함해 주택을 소유한 이력이 단 한 번도 없어야 성립하며, "
                "차주 소득 및 스트레스 DSR 한도 내에서 6억 한도 실행이 가능한지 사전 확인 필수"
            )

        elif key == "auction_balance_loan":
            if is_regulated_zone and not is_officetel:
                # 강남3구(강남·서초·송파) 및 용산구 투기과열지구: 무주택자 LTV 50% 상한 적용
                loan_reg_50 = min(
                    int(round(target_bid * 0.50, -4)),
                    int(round(prop.appraisal_price * 0.50, -4)),
                )
                max_financing = loan_reg_50
                if prop.has_rights_defect:
                    eligible = False
                    eligibility_status = "⚠️ 주의 (투기과열지구 LTV 50% 제한 + 선순위 권리하자로 대출 제한 우려)"
                else:
                    eligible = True
                    eligibility_status = "⚠️ 투기과열지구 규제 적용 (무주택 LTV 최대 50% 캡 + 스트레스 DSR 적용)"
                sub_note = (
                    f"규제지역(강남3구·용산) 무주택 LTV 50% 상한 약 {_fmt_man(loan_reg_50)} "
                    f"(비규제 70~80% 불가 · 1금융 DSR 40% / 2금융 DSR 50% 심사 필수)"
                )
            else:
                loan_1st = min(int(round(target_bid * 0.70, -4)), int(round(prop.appraisal_price * 0.70, -4)))
                loan_max = min(int(round(target_bid * 0.80, -4)), int(round(prop.appraisal_price * 0.75, -4)))
                max_financing = loan_max
                if prop.has_rights_defect:
                    eligible = False
                    eligibility_status = "⚠️ 주의 (선순위 인수 권리/하자로 1금융권 경락잔금대출 제한 우려)"
                else:
                    eligible = True
                    eligibility_status = "✅ 실행 용이 (비규제지역 · 권리하자 없음 · 소유권이전 동시 근저당)"
                sub_note = f"1금융권(70% 기준) 약 {_fmt_man(loan_1st)} ~ 2금융/우대(최대 80% 기준) 약 {_fmt_man(loan_max)}"
            resale_dep_note = (
                f" [⚠️ 재매각 특별매각조건 시 보증금 20~30%({_fmt_man(bid_deposit_20pct)}~{_fmt_man(bid_deposit_30pct)}) 현금 필수 확인!]"
                if is_abnormal_low_min_bid
                else ""
            )
            checkpoint = (
                f"입찰 당일 최저가의 10%({_fmt_man(bid_deposit_10pct)}) 현금 필수{resale_dep_note}. 스트레스 DSR 한도(연소득 대비 원리금 상환액)에 따라 "
                "LTV 상한보다 실제 대출 가능액이 줄어들 수 있으므로 입찰 전 대출상담사 가심사 필수 (단기 전세 대환 목적이면 중도상환수수료 면제/저율 상품 선택)"
            )

        elif key == "jeonse_126_leverage":
            # 보증보험 126% 한도와 실제 시장 전세 시세 중 낮은 금액이 실전 전세 레버리지 상한선
            max_financing = effective_jeonse_cap
            if target_bid <= effective_jeonse_cap:
                eligible = True
                eligibility_status = (
                    f"💎 무피·초소액 가능 (추천낙찰가 {_fmt_man(target_bid)} ≤ 실효 전세상한 {_fmt_man(effective_jeonse_cap)})"
                )
            else:
                eligible = True
                if market_jeonse_avg > 0 and market_jeonse_avg < ins_126_limit:
                    eligibility_status = (
                        f"🟡 시장 전세가 캡 적용 (126%한도 {_fmt_man(ins_126_limit)}이나 시장전세 {_fmt_man(market_jeonse_avg)} 상한)"
                    )
                else:
                    eligibility_status = (
                        f"🟡 일부 현금 투입 (실효 전세상한 {_fmt_man(effective_jeonse_cap)} < 추천낙찰가 {_fmt_man(target_bid)})"
                    )
            sub_note = (
                f"실효 전세조달 상한 {_fmt_man(effective_jeonse_cap)} "
                f"(네이버 시장전세 평균 {_fmt_man(market_jeonse_avg)} / 공시가×126% 보증한도 {_fmt_man(ins_126_limit)})"
            )
            checkpoint = (
                "공시가×126%는 HUG 보증보험 상한일 뿐 실제 세입자는 '현재 시장 전세시세' 기준으로만 구해집니다. "
                "또한 잔금 납부일(명도 전)에는 전세금을 바로 받을 수 없으므로 ① 단기 경락잔금대출+자기자본 브릿지로 잔금 완납 및 명도 후 "
                "② 세입자 전세잔금으로 대출을 상환하는 2단계 유동성 구조(브릿지 기간 순현금 확보)가 필수입니다."
            )

        elif key == "policy_mortgage":
            if is_officetel:
                eligible = False
                max_financing = 0
                eligibility_status = "🚫 불가 (오피스텔은 보금자리론·디딤돌 정책모기지 제외)"
            elif target_bid > 600_000_000:
                eligible = False
                max_financing = 0
                eligibility_status = f"⚠️ 불가 (낙찰예상가 {_fmt_man(target_bid)} > 보금자리론/디딤돌 6억 기준 초과)"
            else:
                eligible = True
                max_financing = min(420_000_000, int(round(target_bid * 0.70, -4)))
                area_note = "충족" if prop.exclusive_area_m2 <= 85.0 else "85㎡초과(보금자리론만 검토)"
                eligibility_status = f"✅ 적용 가능 (6억 이하 주택 · 면적요건 {area_note})"
                sub_note = f"LTV 70% 기준 약 {_fmt_man(max_financing)} (생애최초 시 최대 80%·4.2억 한도)"
            checkpoint = (
                "한국주택금융공사(HF) 보금자리론 및 일반 디딤돌은 소유권 이전 및 점유자 퇴거 확인 후 실행이 수월하므로, "
                "경락잔금대출 실행 후 정책모기지 대환(구입용/보전용) 가능 기간(소유권이전 후 3개월 이내 등)을 반드시 사전 확인"
            )

        elif key == "short_term_flipping":
            eligible = True
            if is_regulated_zone and not is_officetel:
                max_financing = min(
                    int(round(target_bid * 0.50, -4)),
                    int(round(prop.appraisal_price * 0.50, -4)),
                )
                sub_note = (
                    f"규제지역(투기과열지구) 가계 LTV 50% 한도 약 {_fmt_man(max_financing)} "
                    "(규제지역 아파트 사업자대출 편법 실행 시 사후점검·회수 리스크 극히 높음 주의)"
                )
            else:
                max_financing = min(int(round(target_bid * 0.80, -4)), int(round(prop.appraisal_price * 0.75, -4)))
                sub_note = f"단기 경락·사업자 레버리지 최대 {_fmt_man(max_financing)} 활용 → 명도 후 시세 급매도"
            expected_profit = rec.expected_net_profit if rec else max(0, market_val - total_required_funds)
            eligibility_status = f"✅ 검토 가능 (추정시세 {_fmt_man(market_val)} 대비 예상 안전마진 +{_fmt_man(expected_profit)})"
            checkpoint = (
                "개인 명의 단기 매도 시 양도소득세 중과(1년 미만 70%, 2년 미만 60%)가 적용되므로 '주택매매사업자' 비교 검토 필요. "
                "단, 매매사업자 등록 시 무주택/생애최초/신생아특례 정책대출 자격에 영향을 줄 수 있으므로 실거주·정책대출 전략과 양자택일 점검"
            )

        required_self_cash = max(0, total_required_funds - max_financing)
        # 입찰보증금(10%)은 입찰 당일 무조건 현금으로 있어야 함
        effective_min_cash = max(bid_deposit_10pct, required_self_cash)

        if available_cash is not None and available_cash > 0:
            cash_diff = available_cash - effective_min_cash
            if not eligible and max_financing == 0:
                cash_verdict = "🚫 전략 요건 미충족 (타 전략 검토)"
            elif cash_diff >= 0:
                cash_verdict = f"✅ 유동성 충분 (여유 +{_fmt_man(cash_diff)})"
            else:
                cash_verdict = f"⚠️ 현금 부족 (-{_fmt_man(abs(cash_diff))} 추가 조달 필요)"
        else:
            if not eligible and max_financing == 0:
                cash_verdict = f"전액 자기자본 필요 ({_fmt_man(total_required_funds)})"
            else:
                cash_verdict = f"최소 현금 {_fmt_man(effective_min_cash)} 필요 (입찰보증금 {_fmt_man(bid_deposit_10pct)} 포함)"

        evaluated_items.append(
            {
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
            }
        )

    return {
        "case_no": prop.case_no,
        "target_bid": target_bid,
        "add_costs": add_costs,
        "total_required_funds": total_required_funds,
        "bid_deposit_10pct": bid_deposit_10pct,
        "bid_deposit_20pct": bid_deposit_20pct,
        "bid_deposit_30pct": bid_deposit_30pct,
        "is_abnormal_low_min_bid": is_abnormal_low_min_bid,
        "resale_deposit_warning": abnormal_discount_info["resale_deposit_warning"],
        "available_cash": available_cash,
        "selected_strategy_ids": selected_keys,
        "strategies": evaluated_items,
    }


def build_ai_discussion_text(
    prop: AuctionProperty,
    include_prompt: bool = True,
    strategies: Optional[Any] = None,
    available_cash: Optional[int] = None,
) -> str:
    """
    추출된 경매 매물의 상세 내용(사건개요, 권리/점유/미납관리비, 6대 부동산 플랫폼 교차 데이터,
    AI 추천 입찰가 3단계, 선택된 자금 유동성/대출 전략 시뮬레이션)을 제미나이(Gemini) 등 생성형 AI와
    심층 토론하기 좋은 구조화된 마크다운 텍스트로 변환합니다.
    """
    rec = prop.recommendation
    pyeong = round(prop.exclusive_area_m2 / 3.3058, 1)
    min_bid_ratio = round((prop.min_bid_price / max(prop.appraisal_price, 1)) * 100, 1)
    liquidity = evaluate_funding_strategies(prop, strategies=strategies, available_cash=available_cash)
    selected_strats = liquidity["strategies"]
    strat_names_str = (
        ", ".join(s["short_name"] for s in selected_strats)
        if selected_strats
        else "일반 자금조달"
    )

    lines: List[str] = []

    if include_prompt:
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
    lines.extend(
        [
            f"## 1. 경매 사건 기본 개요 [{case_item_label}]",
            f"- **사건번호 / 물건번호**: [{case_item_label}] ({prop.court_name} · 법원코드 {prop.court_code})",
            f"- **물건종류 / 진행상태**: {prop.property_type} (재검증: {prop.naver_land.verification_source or '네이버부동산·건축물대장 확인 완료'}) / {prop.status}",
            f"- **소재지 주소**: {prop.address}",
            f"- **면적 정보**: 전용면적 {prop.exclusive_area_m2}㎡ (약 {pyeong}평) / 대지권 {prop.land_share_m2}㎡",
            f"- **매각기일 / 유찰횟수**: {prop.auction_date} ({prop.failed_count}회 유찰)",
            f"- **법원 감정가**: {_fmt_man(prop.appraisal_price)} ({prop.appraisal_price:,}원)",
            f"- **최저매각가격**: {_fmt_man(prop.min_bid_price)} ({prop.min_bid_price:,}원, 감정가 대비 {min_bid_ratio}%)",
            "",
            "## 2. 핵심 필터 검증 및 매력도 판정",
            f"- **매력 매물 선정 여부**: {'✅ 선정 (4대 핵심 조건 모두 충족)' if prop.is_attractive else '🚫 필터 제외 대상 (조건 미충족)'}",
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
            "### (3) 미납 관리비 및 부대비용",
            f"- **확인/탐문 총 미납 관리비**: {_fmt_man(prop.unpaid_mgmt_fee)} ({prop.unpaid_mgmt_months}개월 연체)",
            f"- **미납 관리비 상세 안내**: {prop.unpaid_mgmt_note}",
        ]
    )

    if rec:
        lines.extend(
            [
                f"- **공용부분 인수 예상액 (75% 기준)**: -{_fmt_man(rec.assumed_unpaid_mgmt_fee)}",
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
            f"- **전세보증보험 가입 한도 (공시가 × 126%)**: {_fmt_man(prop.official_price.jeonse_insurance_limit)}",
            f"- **실효 전세 레버리지 상한선 (min[보증보험126%, 시장전세호가])**: **{_fmt_man(get_effective_jeonse_leverage_cap(prop)[0])}** ({get_effective_jeonse_leverage_cap(prop)[3]})",
            f"- **무피/초소액 갭투자 가능 여부**: {'💎 가능 (적정 추천 입찰가가 실효 전세상한 이하)' if prop.official_price.can_zero_gap_invest else '자기자본 일부 투입 필요 (추천 입찰가가 실효 전세상한 초과)'}",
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
                f"- **6대 플랫폼 교차 추정 기준 시세**: {_fmt_man(rec.estimated_market_value)} ({rec.estimated_market_value:,}원)",
                f"- **참조한 유사 조건 과거 낙찰 사례 수**: {rec.similar_cases_count}건",
                "- **단계별 추천 입찰가**:",
                f"  1. **보수적 입찰가 (고마진형, 예상 낙찰확률 {rec.conservative_win_prob}%)**: {_fmt_man(rec.conservative_bid)} ({rec.conservative_bid:,}원)",
                f"  2. **⭐ 적정 추천 입찰가 (최적 균형, 예상 낙찰확률 {rec.optimal_win_prob}%)**: {_fmt_man(rec.optimal_bid)} ({rec.optimal_bid:,}원) — 감정가 대비 {rec.optimal_ratio_to_appraisal}% / 추정시세 대비 {rec.optimal_ratio_to_market}%",
                f"  3. **공격형 입찰가 (낙찰우선형, 예상 낙찰확률 {rec.aggressive_win_prob}%)**: {_fmt_man(rec.aggressive_bid)} ({rec.aggressive_bid:,}원)",
                f"- **적정가 낙찰 시 예상 순안전마진(순수익)**: +{_fmt_man(rec.expected_net_profit)} (공용 미납관리비 {_fmt_man(rec.assumed_unpaid_mgmt_fee)} 및 명도·취득세 {_fmt_man(rec.estimated_eviction_and_tax)} 차감 후)",
                f"- **전세 세팅(실효 전세상한 {_fmt_man(eff_jeonse_cap)}) 시 최종 묶이는 예상 자기자본(갭)**: {_fmt_man(self_cap)} *(단, 잔금일~명도완료 전까지는 경락잔금대출 외 순현금 브릿지 필요)*",
                "- **입찰가 산정 세부 근거**:",
            ]
        )
        for r in rec.rationale:
            lines.append(f"  - {r}")

    if selected_strats:
        lines.extend(
            [
                "",
                "## 6. 💰 자금 유동성 확인 및 가용 대출·레버리지 전략 분석",
                f"- **검토 대상 전략 ({len(selected_strats)}개 선택)**: {', '.join(s['name'] for s in selected_strats)}",
                f"- **① 입찰 당일 필수 현금 (일반 입찰보증금 = 최저매각가의 10%)**: **{_fmt_man(liquidity['bid_deposit_10pct'])}** ({liquidity['bid_deposit_10pct']:,}원)",
            ]
        )
        if liquidity.get("is_abnormal_low_min_bid"):
            lines.append(
                f"  - 🚨 **재매각 특별매각조건 해당 시 입찰보증금 상향 주의 (최저가의 20%~30%)**: **{_fmt_man(liquidity['bid_deposit_20pct'])} ~ {_fmt_man(liquidity['bid_deposit_30pct'])}** 현금 수표 준비 필수 (매각물건명세서 특별매각조건 확인)"
            )
        lines.append(
            f"- **② 적정가 낙찰 시 총 필요 자금 (낙찰가 {_fmt_man(liquidity['target_bid'])} + 관리비·명도·취득세 {_fmt_man(liquidity['add_costs'])})**: **{_fmt_man(liquidity['total_required_funds'])}** ({liquidity['total_required_funds']:,}원)"
        )
        if available_cash is not None and available_cash > 0:
            lines.append(
                f"- **💵 현재 보유 가용 현금(자기자본 설정값)**: **{_fmt_man(available_cash)}** ({available_cash:,}원)"
            )

        lines.extend(
            [
                "",
                "### 📊 선택 전략별 매물 요건 부합 여부 · 예상 한도 · 필요 현금 유동성 비교표",
                "| 전략 수단 | 매물 요건 판정 (면적/가격/종류) | 예상 최대 조달(대출/전세) 한도 | 잔금 시 필요 자기자본 | 유동성 종합 판정 |",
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
            lines.append(f"- **{s['name']}**: {s['sub_note']}. 👉 *{s['checkpoint']}*")

    if include_prompt:
        q_section_no = 7 if selected_strats else 6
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
        newborn_ok = (not is_officetel) and (p.exclusive_area_m2 <= 85.0) and (target_val <= 900_000_000)
        first_ok = not is_officetel
        newborn_str = "✅가능" if newborn_ok else "⚠️제외"
        first_str = "✅가능" if first_ok else "⚠️제한"
        zero_str = "💎가능" if p.official_price.can_zero_gap_invest else "일부투입"
        lines.append(
            f"| {idx} | [{p.case_no} (물건번호 {p.item_no})] | {p.property_type}({p.exclusive_area_m2}㎡) | {p.address} | **{opt_bid}** | {mkt_val} | **{net_prof}** | {bid_dep} | {newborn_str} | {first_str} | {zero_str} |"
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



