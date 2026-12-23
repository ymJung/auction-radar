"""
서울 마포구 공덕동(1144010200) 아파트 샘플(2026타경104821) 기준 4대 경매 분석/대출/관리비 수정사항 검증 테스트:
1. 매각기일 경과 검증(2026-10-27 < 오늘) 및 재매각 입찰보증금(20~30%) 자동 상향
2. 서울 25개 자치구 전역 규제지역(법정동코드 기반) 판별, 생애최초 LTV 70%, 일반 경락대출 LTV 40%, 전세 브릿지 현금 피크 경고
3. 신생아 특례 디딤돌 대출: 감정가·낙찰예상가·KB/부동산원 시세 명확 구분, 시세 9억 초과 시 불가, 최대 한도 4억, 빈 문장('. 👉') 제거
4. 미납관리비 월평균 × 잔금·명도(2~3개월) 추가 누적액 + 동절기(11~3월) 난방비 할증 버퍼 반영
"""
from datetime import date

from app.analyzer import (
    build_ai_discussion_text,
    check_auction_date_expiry,
    classify_regulation_zone,
    detect_abnormal_discount_and_resale_risk,
    estimate_unpaid_mgmt_fee_accrual,
    evaluate_and_recommend,
    evaluate_funding_strategies,
    is_speculative_overheated_zone,
)
from app.models import (
    AsilData,
    AuctionProperty,
    BdsPlanetData,
    BidRecommendation,
    DiscoData,
    MolitData,
    NaverLandData,
    OfficialPriceData,
)


def _make_gongdeok_sample(
    auction_date: str = "2026-10-27",
    optimal_bid: int = 840_900_000,
    appraisal_price: int = 980_000_000,
    market_val: int = 945_000_000,
    status: str = "진행중",
    base_right_info: str = "2021.04.12 근저당권(신한은행) 말소기준권리 이후 전부 소멸 (인수권리 없음)",
) -> AuctionProperty:
    prop = AuctionProperty(
        court_code="000215",
        case_no="2026타경104821",
        item_no=1,
        court_name="서울서부지방법원",
        property_type="아파트",
        address="서울특별시 마포구 공덕동 465 공덕래미안 104동 1102호",
        exclusive_area_m2=59.96,
        land_share_m2=28.4,
        appraisal_price=appraisal_price,
        min_bid_price=627_200_000,
        bid_deposit=62_720_000,
        failed_count=2,
        auction_date=auction_date,
        status=status,
        has_tenant=False,
        occupant_type="소유자",
        occupancy_detail="전입세대열람 결과 소유자 세대만 전입 (임차인 없음, 소유자 직접 거주 확인)",
        has_rights_defect=False,
        base_right_info=base_right_info,
        assumed_rights_amount=0,
        unpaid_mgmt_fee=850_000,
        unpaid_mgmt_months=5,
        unpaid_mgmt_note="관리사무소 확인 총 85만원 미납 (5개월분)",
        disco=DiscoData(
            nearby_sold_price_avg=935_000_000,
            price_per_pyeong=51_500_000,
            recent_sold_case="공덕래미안 59㎡ 9.45억",
            distance_m=45,
        ),
        molit=MolitData(
            dong_name="공덕동",
            lawd_cd="11440",
            bjdong_cd="1144010200",
            similar_area_avg_price=948_000_000,
            min_deal_price=935_000_000,
            max_deal_price=965_000_000,
            total_tx_count=3,
            recent_trend="강보합",
            transactions=[],
        ),
        asil=AsilData(
            is_redev_zone=False,
            redev_zone_name="정비완료 대단지",
            redev_stage="비해당",
            asil_case_summary="소유자 점유 무하자 물건",
        ),
        bdsplanet=BdsPlanetData(
            built_year=2015,
            approval_date="2015-11-20",
            building_age_years=11,
            age_condition_grade="준신축 양호",
            total_floors=22,
            structure_type="철근콘크리트구조",
            household_count=620,
        ),
        official_price=OfficialPriceData(
            official_price=665_000_000,
            reference_year=2026,
            rule_multiplier=1.26,
            jeonse_insurance_limit=837_900_000,
            can_zero_gap_invest=False,
        ),
        naver_land=NaverLandData(
            complex_or_area_name="공덕래미안",
            asking_sale_min=960_000_000,
            asking_sale_avg=990_000_000,
            asking_jeonse_avg=650_000_000,
            active_listing_count=5,
            verified_property_type="아파트",
            verification_source="네이버부동산 단지 확인",
        ),
        recommendation=BidRecommendation(
            conservative_bid=803_100_000,
            conservative_win_prob=42.0,
            optimal_bid=optimal_bid,
            optimal_win_prob=71.0,
            optimal_ratio_to_appraisal=85.8,
            optimal_ratio_to_market=89.0,
            aggressive_bid=878_700_000,
            aggressive_win_prob=89.0,
            estimated_market_value=market_val,
            assumed_unpaid_mgmt_fee=640_000,
            estimated_eviction_and_tax=27_900_000,
            expected_net_profit=75_560_000,
            similar_cases_count=10,
            rationale=[],
        ),
    )
    return prop


def test_1_expired_auction_date_excluded_and_resale_deposit_auto_increased():
    prop = _make_gongdeok_sample(auction_date="2026-10-27")
    ref_today = date(2026, 12, 22)

    expiry = check_auction_date_expiry(prop, reference_date=ref_today)
    assert expiry["is_expired"] is True
    assert expiry["days_elapsed"] == 56
    assert expiry["needs_status_sync"] is True
    assert expiry["recommended_status"] == "기일경과(최신결과 확인필요)"

    evaluated = evaluate_and_recommend(prop, [], reference_date=ref_today)
    assert evaluated.is_attractive is False
    assert evaluated.status == "기일경과(최신결과 확인필요)"
    assert any("매각기일 경과" in r for r in evaluated.rejection_reasons)

    # 재매각 건은 입찰보증금이 20~30%로 자동 상향 계산되어 필수 현금에 반영되어야 함
    resale_prop = _make_gongdeok_sample(
        auction_date="2027-01-15",
        status="진행중(재매각)",
        base_right_info="이전 낙찰자 대금미납으로 인한 재매각 사건 (특별매각조건 보증금 20%)",
    )
    abn = detect_abnormal_discount_and_resale_risk(resale_prop)
    assert abn["is_resale_auction"] is True
    assert abn["required_deposit_pct"] == 20
    assert abn["required_deposit_amount"] == int(round(resale_prop.min_bid_price * 0.20, -4))

    liq_resale = evaluate_funding_strategies(resale_prop, strategies="all", reference_date=ref_today)
    assert liq_resale["is_resale_auction"] is True
    assert liq_resale["required_deposit_pct"] == 20
    assert liq_resale["required_bid_deposit"] == abn["required_deposit_amount"]


def test_2_seoul_25_regulated_zone_and_gongdeok_ltv_and_bridge_peak():
    # 법정동코드 1144010200 (서울 마포구 공덕동) 포함 서울 25개 자치구 전역 규제지역 판별
    reg_mapo = classify_regulation_zone(address="서울특별시 마포구 공덕동 465", bjdong_cd="1144010200")
    assert reg_mapo["is_regulated"] is True
    assert reg_mapo["first_time_ltv"] == 0.70
    assert reg_mapo["general_auction_ltv"] == 0.40
    assert is_speculative_overheated_zone("서울특별시 노원구 상계동 721") is True
    assert is_speculative_overheated_zone("경기도 화성시 장지동 963", lawd_cd="41590") is False

    # 공덕 샘플(감정가 9.8억, 추천 입찰가 8.409억) 정확한 한도·브릿지 피크 검증
    prop = _make_gongdeok_sample(auction_date="2026-10-27", optimal_bid=840_900_000, appraisal_price=980_000_000)
    liq = evaluate_funding_strategies(prop, strategies="all", reference_date=date(2026, 12, 22))
    smap = {s["id"]: s for s in liq["strategies"]}

    # 생애최초: 규제지역 LTV 70% = 840,900,000 * 0.70 = 588,630,000 (5억 8,863만원)
    assert smap["first_time_buyer"]["max_financing"] == 588_630_000
    assert smap["first_time_buyer"]["applied_ltv_pct"] == 70
    assert "비규제지역" not in smap["first_time_buyer"]["eligibility_status"]

    # 일반 경락잔금대출: 규제지역 LTV 40% = 840,900,000 * 0.40 = 336,360,000 (3억 3,636만원)
    assert smap["auction_balance_loan"]["max_financing"] == 336_360_000
    assert smap["auction_balance_loan"]["applied_ltv_pct"] == 40
    assert "비규제지역" not in smap["auction_balance_loan"]["eligibility_status"]
    assert "규제지역" in smap["auction_balance_loan"]["eligibility_status"]

    # 전세 브릿지 구간 실제 현금 피크: 일반 경락대출 LTV 40%(3.3636억) 반영 -> 약 5억 3,308만~5억 3,354만 원대
    jeonse = smap["jeonse_126_leverage"]
    assert jeonse["bridge_loan_ltv_pct"] == 40
    assert jeonse["bridge_loan_max"] == 336_360_000
    assert 533_000_000 <= jeonse["bridge_cash_peak"] <= 534_000_000
    assert "현금 피크" in jeonse["bridge_peak_warning"]


def test_3_newborn_special_clear_wording_no_empty_sentence_and_400m_cap():
    # (A) 낙찰예상가 8.409억 <= 9억이나 KB/부동산원 추정시세(9.45억)·감정가(9.8억) > 9억 -> 불가 + 감정가/낙찰예상가 구분 표기
    prop = _make_gongdeok_sample(optimal_bid=840_900_000, appraisal_price=980_000_000, market_val=945_000_000)
    liq = evaluate_funding_strategies(prop, strategies="all", reference_date=date(2026, 12, 22))
    nb = {s["id"]: s for s in liq["strategies"]}["newborn_special"]
    assert nb["eligible"] is False
    assert nb["max_financing"] == 0
    assert "8억 4,090만원" in nb["eligibility_status"]
    assert "9억 8,000만원" in nb["eligibility_status"]
    assert "주택가액/낙찰예상가 9억 8,000만원" not in nb["eligibility_status"]
    assert nb["sub_note"].strip() != ""

    ai_text = build_ai_discussion_text(prop, include_prompt=True, strategies="all")
    assert ": . 👉" not in ai_text
    assert "주택가액/낙찰예상가 9억 8,000만원" not in ai_text
    assert "비규제지역" not in ai_text.split("### 🔍")[0]  # 비교표에 비규제지역 오표기 없음

    # (B) 낙찰예상가·시세·감정가 모두 9억 이하 가능 구간 -> 최대 한도 4억 원 + 소득/순자산 경고 + 직접실행/대환 분리
    eligible_prop = _make_gongdeok_sample(
        auction_date="2027-01-20",
        optimal_bid=720_000_000,
        appraisal_price=820_000_000,
        market_val=800_000_000,
    )
    liq_ok = evaluate_funding_strategies(eligible_prop, strategies=["newborn_special"], reference_date=date(2026, 12, 22))
    nb_ok = liq_ok["strategies"][0]
    assert nb_ok["eligible"] is True
    assert nb_ok["max_financing"] == 400_000_000
    assert "최대 4억" in nb_ok["eligibility_status"]
    assert "연소득" in nb_ok["sub_note"] and "순자산" in nb_ok["sub_note"]
    assert "[직접 실행]" in nb_ok["checkpoint"] and "[대환(갈아타기)]" in nb_ok["checkpoint"]


def test_4_unpaid_mgmt_fee_accrual_and_winter_heating_buffer():
    # 85만원 / 5개월분 -> 월평균 17만원, 잔금·명도 2~3개월 추가 누적 34만~51만원, 동절기(12월) 포함 시 난방비 할증 버퍼 반영
    acc = estimate_unpaid_mgmt_fee_accrual(
        unpaid_mgmt_fee=850_000,
        unpaid_mgmt_months=5,
        exclusive_area_m2=59.96,
        auction_date="2026-10-27",
        reference_date=date(2026, 12, 22),
    )
    assert acc["monthly_avg_fee"] == 170_000
    assert acc["additional_accrual_min"] == 340_000
    assert acc["additional_accrual_max"] == 510_000
    assert acc["includes_winter"] is True
    assert acc["winter_surcharge_estimate"] > 0
    assert "동절기(11~3월)" in acc["winter_note"]
    # 기존 단순 75%(64만원)보다 높게 반영되어야 함
    assert acc["base_common_75"] == 640_000
    assert acc["assumed_common_fee"] == 1_020_000
    assert acc["liquidity_buffer_common_fee"] > acc["assumed_common_fee"]

    # 하절기(6월 기준 6~9월)에는 동절기 할증 미포함
    acc_summer = estimate_unpaid_mgmt_fee_accrual(
        unpaid_mgmt_fee=850_000,
        unpaid_mgmt_months=5,
        exclusive_area_m2=59.96,
        auction_date="2027-06-15",
        reference_date=date(2027, 6, 1),
    )
    assert acc_summer["includes_winter"] is False
    assert acc_summer["winter_surcharge_estimate"] == 0
    assert acc_summer["liquidity_buffer_common_fee"] == 1_020_000
