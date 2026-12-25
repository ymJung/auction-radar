from __future__ import annotations

from datetime import date

import pytest

from app.analyzer import (
    AuctionParsingSanityError,
    build_ai_discussion_text,
    calculate_stress_dsr_loan_limit,
    compute_regulated_mortgage_cap,
    evaluate_and_recommend,
    evaluate_funding_strategies,
    validate_property_sanity,
)
from app.models import (
    AsilData,
    AuctionProperty,
    BdsPlanetData,
    DiscoData,
    MolitData,
    MolitTransactionItem,
    NaverLandData,
    OfficialPriceData,
)
from collector.sources import courtauction as collector_courtauction
from collector.sources import parsers as collector_parsers
from collector.sources import pipeline as collector_pipeline


def _make_sample_property(
    *,
    case_no: str = "2026타경10001",
    address: str = "서울특별시 성동구 행당동 346 행당한진타운 101동 502호",
    property_type: str = "아파트",
    exclusive_area_m2: float = 84.9,
    appraisal_price: int = 1_400_000_000,
    min_bid_price: int = 1_120_000_000,
    market_val: int = 1_400_000_000,
    jeonse_val: int = 750_000_000,
    official_price: int = 980_000_000,
    lawd_cd: str = "11200",
    bjdong_cd: str = "1120010700",
    dong_name: str = "행당동",
    molit_verified: bool = True,
    naver_active_listings: int = 5,
) -> AuctionProperty:
    tx_name = "행당한진타운" if molit_verified else "감정가기준추정(실거래API미연동)"
    recent_trend = (
        f"국토부 실거래가 {dong_name} 최근 거래 반영"
        if molit_verified
        else "실거래 API 미연동 (감정가 기준 추정치 · 국토부 공식 실거래가 확인 필요)"
    )
    return AuctionProperty(
        court_code="000211",
        case_no=case_no,
        item_no=1,
        court_name="서울동부지방법원",
        address=address,
        property_type=property_type,
        exclusive_area_m2=exclusive_area_m2,
        land_share_m2=35.0,
        appraisal_price=appraisal_price,
        min_bid_price=min_bid_price,
        bid_deposit=int(min_bid_price * 0.1),
        auction_date="2027-02-15",
        failed_count=1,
        status="진행중",
        has_tenant=False,
        occupant_type="소유자",
        occupancy_detail="소유자 거주",
        has_rights_defect=False,
        base_right_info="2020-05-01 근저당권 (말소기준권리, 인수권리 없음)",
        assumed_rights_amount=0,
        unpaid_mgmt_fee=500_000,
        unpaid_mgmt_months=2,
        unpaid_mgmt_note="소액 미납",
        disco=DiscoData(
            nearby_sold_price_avg=market_val,
            recent_sold_case="테스트 매각사례",
            distance_m=300,
            price_per_pyeong=int(market_val / max(exclusive_area_m2 / 3.3058, 1.0)),
        ),
        molit=MolitData(
            dong_name=dong_name,
            lawd_cd=lawd_cd,
            bjdong_cd=bjdong_cd,
            similar_area_avg_price=market_val,
            min_deal_price=int(market_val * 0.96),
            max_deal_price=int(market_val * 1.04),
            total_tx_count=3 if molit_verified else 1,
            recent_trend=recent_trend,
            transactions=[
                MolitTransactionItem(
                    contract_date="2026-11-10",
                    building_name=tx_name,
                    exclusive_area_m2=exclusive_area_m2,
                    floor=5,
                    deal_amount=market_val,
                )
            ],
        ),
        asil=AsilData(
            is_redev_zone=False,
            redev_zone_name="일반 주거지역",
            redev_stage="비해당",
            asil_case_summary="테스트 요약",
        ),
        bdsplanet=BdsPlanetData(
            built_year=2015,
            approval_date="2015-06-01",
            building_age_years=11,
            age_condition_grade="보통(준신축)",
            total_floors=15,
            structure_type="철근콘크리트구조",
        ),
        official_price=OfficialPriceData(
            official_price=official_price,
            reference_year=2026,
            jeonse_insurance_limit=int(official_price * 1.26),
            can_zero_gap_invest=False,
        ),
        naver_land=NaverLandData(
            complex_or_area_name="테스트단지",
            asking_sale_min=int(market_val * 0.98),
            asking_sale_avg=int(market_val * 1.02),
            asking_jeonse_avg=jeonse_val,
            active_listing_count=naver_active_listings,
            verified_property_type=property_type,
            verification_source="테스트",
        ),
    )


def test_1_case_2025_475_official_court_detail_no_dummy_fallback(monkeypatch):
    """2025타경475 (물건번호 1) 조회 시 대법원 공식 상세 데이터(송파구 가락동 윤앤빌프리미엄1)가 정확히 매핑되고
    절대 성동구 행당한진타운(48억/31억) 더미 폴백으로 오염되지 않는지 검증합니다."""
    official_mock = {
        "court_code": "000211",
        "official_court_code": "B000211",
        "court_name": "서울동부지방법원",
        "case_no": "2025타경475",
        "item_no": 1,
        "address": "서울특별시 송파구 가락동 159-8 윤앤빌프리미엄1 3층 301호",
        "complex_name": "윤앤빌프리미엄1",
        "dong_name": "가락동",
        "lawd_cd": "11710",
        "bjdong_cd": "1171010700",
        "property_type": "다세대(빌라)",
        "exclusive_area_m2": 70.12,
        "land_share_m2": 32.5,
        "appraisal_price": 633_000_000,
        "min_bid_price": 324_096_000,
        "failed_count": 3,
        "auction_date": "2027-01-11",
        "status": "진행중",
        "base_right_info": "2022-03-10 근저당권 (대법원 공식 확인)",
        "assumed_rights_note": "",
        "remarks": "",
        "approval_date": "2019-07-15",
        "total_floors": 7,
        "is_share_auction": False,
        "share_ratio_note": "",
    }

    monkeypatch.setattr(
        collector_courtauction,
        "fetch_courtauction_item_detail",
        lambda **kwargs: official_mock,
    )
    monkeypatch.setattr(collector_pipeline.settings, "NAVER_SEARCH_BASE_URL", "")
    monkeypatch.setattr(
        collector_pipeline.MolitScraper,
        "fetch_openapi_xml",
        staticmethod(lambda *args, **kwargs: "<response><body><items></items></body></response>"),
    )

    prop = collector_pipeline.analyze_case_on_demand(
        "2025타경475",
        history=[],
        overrides={"item_no": 1},
    )

    assert prop.court_code == "000211"
    assert prop.court_name == "서울동부지방법원"
    assert prop.case_no == "2025타경475"
    assert prop.item_no == 1
    assert "송파구 가락동 159-8" in prop.address
    assert "윤앤빌프리미엄1" in prop.address
    assert "행당한진타운" not in prop.address
    assert prop.property_type == "다세대(빌라)"
    assert prop.exclusive_area_m2 == pytest.approx(70.12, abs=0.01)
    assert prop.appraisal_price == 633_000_000
    assert prop.min_bid_price == 324_096_000
    assert prop.failed_count == 3
    assert prop.auction_date == "2027-01-11"
    assert prop.molit.lawd_cd == "11710"
    assert prop.molit.bjdong_cd == "1171010700"
    assert prop.sanity_check_passed is True
    assert prop.recommendation is not None
    # 실거래 미연동 시 허위 실거래 라벨 대신 정직한 추정치 표기 사용
    assert "감정가 기준 추정" in prop.disco.recent_sold_case
    assert "실거래 API 미연동" in prop.molit.recent_trend


def test_2_unknown_case_raises_value_error_no_hash_dummy(monkeypatch):
    """존재하지 않는 사건번호 조회 시 MD5 해시 기반 더미(행당한진타운 등)로 폴백하지 않고 ValueError를 발생시킵니다."""
    monkeypatch.setattr(
        collector_courtauction,
        "fetch_courtauction_item_detail",
        lambda **kwargs: None,
    )
    monkeypatch.setattr(collector_pipeline.settings, "NAVER_SEARCH_BASE_URL", "")
    with pytest.raises(ValueError, match="대법원 공식 정보 및 소재지를 확인할 수 없습니다"):
        collector_pipeline.analyze_case_on_demand(
            "2025타경999888",
            history=[],
            overrides={"item_no": 1},
        )


def test_3_snippet_filter_and_anchored_money_drop_unrelated_blog_ad():
    """스니펫에 사건번호 없는 타 물건 광고(감정가 48억→ 최저가 31억)가 혼입되어도
    대상 사건(2025타경475)의 금액(6억3300만 / 3억2409만6천)만 정확히 추출하는지 검증합니다."""
    mixed_snippets = [
        "[ 경매 분석 ] 감정가 48억→ 최저가 31억! 대박 아파트 추천",
        "서울동부지방법원 2025타경475 물건번호 1 송파구 가락동 159-8 다세대주택 감정가 6억3,300만원 최저가 3억2,409만6천원",
    ]
    joined = " | ".join(mixed_snippets)
    filtered_text, resolved_item_no = collector_pipeline._filter_snippets_for_item(
        joined, norm_case="2025타경475", target_item_no=1
    )
    assert resolved_item_no == 1
    assert "48억" not in filtered_text
    assert "6억3,300만원" in filtered_text

    # 만약 두 문장이 합쳐진 텍스트가 직접 들어오더라도 사건번호 앵커 근접 금액 우선 추출
    parsed_app = collector_pipeline._parse_korean_money_from_text(
        joined, "감정가", 0, anchor_case_no="2025타경475"
    )
    parsed_min = collector_pipeline._parse_korean_money_from_text(
        joined, "최저가", 0, anchor_case_no="2025타경475"
    )
    assert parsed_app == 633_000_000
    assert 324_090_000 <= parsed_min <= 324_100_000


def test_4_sanity_check_blocks_extreme_pyeong_price_and_40pct_market_gap():
    """1) 성동구 59.8㎡ 감정가 48억(평당 2.65억/평) 상한 이상치 차단,
    2) 검증 시세와 감정가 괴리율 ±40% 초과 시 추천 입찰가 생성 차단 및 재검증 경고 출력 검증."""
    # Case A: 평당 감정가 상한 초과 (성동구 행당한진타운 59.8㎡ 48억 오염 재현)
    polluted_prop = _make_sample_property(
        case_no="2025타경475",
        address="서울특별시 성동구 행당동 346 행당한진타운 101동 502호",
        property_type="아파트",
        exclusive_area_m2=59.8,
        appraisal_price=4_800_000_000,
        min_bid_price=3_100_000_000,
        market_val=4_620_000_000,
        jeonse_val=3_235_000_000,
        official_price=3_000_000_000,
    )
    passed, warns = validate_property_sanity(polluted_prop, raise_on_failure=False)
    assert passed is False
    assert any("평당 감정가 상한 이상치" in w for w in warns)
    with pytest.raises(AuctionParsingSanityError):
        validate_property_sanity(polluted_prop, raise_on_failure=True)

    evaluated = evaluate_and_recommend(polluted_prop, history=[], reference_date=date(2026, 12, 25))
    assert evaluated.sanity_check_passed is False
    assert evaluated.recommendation is None
    assert evaluated.is_attractive is False
    assert evaluated.attractiveness_score == 0
    ai_text = build_ai_discussion_text(evaluated)
    assert "SANITY_CHECK_BLOCKED" in ai_text
    assert "이상치 검증(Sanity Check) 실패" in ai_text

    # Case B: 검증된 교차 시세와 감정가 괴리율 ±40% 초과 (감정가 6.33억 vs 검증 시세 9.5억 = +50%, 지분매각 60% 미만 기준 회피 구간)
    gap_prop = _make_sample_property(
        case_no="2026타경4750",
        address="서울특별시 송파구 가락동 159-8 윤앤빌프리미엄1 301호",
        property_type="다세대(빌라)",
        exclusive_area_m2=70.12,
        appraisal_price=633_000_000,
        min_bid_price=324_096_000,
        market_val=950_000_000,
        jeonse_val=450_000_000,
        official_price=430_000_000,
        lawd_cd="11710",
        bjdong_cd="1171010700",
        dong_name="가락동",
        molit_verified=True,
    )
    evaluated_gap = evaluate_and_recommend(gap_prop, history=[], reference_date=date(2026, 12, 25))
    assert evaluated_gap.sanity_check_passed is False
    assert any("괴리율 이상치 경고" in w for w in evaluated_gap.sanity_warnings)
    assert evaluated_gap.recommendation is None

    # Case C: 정상 범위 (감정가 6.33억 vs 검증 시세 6.5억 = +2.7% <= 40%) → 통과
    ok_prop = _make_sample_property(
        case_no="2026타경4751",
        address="서울특별시 송파구 가락동 159-8 윤앤빌프리미엄1 301호",
        property_type="다세대(빌라)",
        exclusive_area_m2=70.12,
        appraisal_price=633_000_000,
        min_bid_price=324_096_000,
        market_val=650_000_000,
        jeonse_val=420_000_000,
        official_price=430_000_000,
        lawd_cd="11710",
        bjdong_cd="1171010700",
        dong_name="가락동",
        molit_verified=True,
    )
    evaluated_ok = evaluate_and_recommend(ok_prop, history=[], reference_date=date(2026, 12, 25))
    assert evaluated_ok.sanity_check_passed is True
    assert evaluated_ok.recommendation is not None


def test_5_molit_uses_villa_endpoint_and_dynamic_deal_ymd(monkeypatch):
    """MolitScraper.fetch_openapi_xml이 다세대(빌라)에 대해 RTMSDataSvcRHTrade 엔드포인트와
    동적 최근 YYYYMM(고정값 '202609' 제거)을 사용하는지 검증합니다."""
    called_urls = []
    called_params = []

    class DummyResp:
        status_code = 200
        text = "<response><body><items></items></body></response>"

        def raise_for_status(self):
            return None

    class DummyClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, params=None):
            called_urls.append(url)
            called_params.append(dict(params or {}))
            return DummyResp()

    monkeypatch.setattr(collector_parsers.httpx, "Client", DummyClient)
    monkeypatch.setattr(collector_parsers.settings, "MOLIT_API_KEY", "dummy-test-key")

    collector_parsers.MolitScraper.fetch_openapi_xml(lawd_cd="11710", property_type="다세대(빌라)")

    assert len(called_urls) >= 1
    assert all("RTMSDataSvcRHTrade" in u for u in called_urls)
    expected_ym = f"{date.today().year:04d}{date.today().month:02d}"
    assert called_params[0]["DEAL_YMD"] == expected_ym


def test_6_regulated_mortgage_tier_caps_and_bridge_cash_peak():
    """2026 수도권·규제지역 주담대 시가 구간별 절대 상한 캡(15억↓ 6억 / 15~25억 4억 / 25억↑ 2억)이
    생애최초, 일반 경락잔금대출, 단기플리핑, 그리고 전세 레버리지 명도 전 브릿지 현금 피크에 일관 적용되는지 검증합니다."""
    assert compute_regulated_mortgage_cap(1_400_000_000, True)[0] == 600_000_000
    assert compute_regulated_mortgage_cap(1_500_000_000, True)[0] == 600_000_000
    assert compute_regulated_mortgage_cap(1_500_010_000, True)[0] == 400_000_000
    assert compute_regulated_mortgage_cap(2_500_000_000, True)[0] == 400_000_000
    assert compute_regulated_mortgage_cap(2_500_010_000, True)[0] == 200_000_000
    assert compute_regulated_mortgage_cap(4_600_000_000, True)[0] == 200_000_000
    assert compute_regulated_mortgage_cap(3_000_000_000, False)[0] is None

    # 시가 20억 서울(성동구) 아파트 → 절대 상한 4억
    prop_20 = _make_sample_property(
        case_no="2026타경2000",
        address="서울특별시 성동구 행당동 346 행당한진타운 101동 1201호",
        exclusive_area_m2=84.9,
        appraisal_price=2_000_000_000,
        min_bid_price=1_600_000_000,
        market_val=2_000_000_000,
        jeonse_val=900_000_000,
        official_price=1_400_000_000,
    )
    prop_20 = evaluate_and_recommend(prop_20, history=[], reference_date=date(2026, 12, 25))
    liq_20 = evaluate_funding_strategies(prop_20, strategies="all", reference_date=date(2026, 12, 25))
    smap_20 = {s["id"]: s for s in liq_20["strategies"]}

    assert liq_20["regulated_loan_cap"] == 400_000_000
    assert smap_20["first_time_buyer"]["max_financing"] == 400_000_000
    assert smap_20["auction_balance_loan"]["max_financing"] == 400_000_000
    assert smap_20["short_term_flipping"]["max_financing"] == 400_000_000
    assert liq_20["bridge_loan_max"] == 400_000_000
    assert smap_20["jeonse_126_leverage"]["bridge_loan_max"] == 400_000_000
    assert smap_20["jeonse_126_leverage"]["bridge_cash_peak"] == (
        liq_20["total_required_funds"] - 400_000_000
    )

    # 시가 46억 서울(강남구 대형) 아파트 → 절대 상한 2억 (기존 생애최초 6억 / 경락대출 16억 오류 완전 해소)
    prop_46 = _make_sample_property(
        case_no="2026타경4600",
        address="서울특별시 강남구 압구정동 456 현대아파트 10동 801호",
        exclusive_area_m2=131.5,
        appraisal_price=4_600_000_000,
        min_bid_price=3_680_000_000,
        market_val=4_600_000_000,
        jeonse_val=1_800_000_000,
        official_price=3_200_000_000,
        lawd_cd="11680",
        bjdong_cd="1168011000",
        dong_name="압구정동",
    )
    prop_46 = evaluate_and_recommend(prop_46, history=[], reference_date=date(2026, 12, 25))
    liq_46 = evaluate_funding_strategies(prop_46, strategies="all", reference_date=date(2026, 12, 25))
    smap_46 = {s["id"]: s for s in liq_46["strategies"]}

    assert liq_46["regulated_loan_cap"] == 200_000_000
    assert smap_46["first_time_buyer"]["max_financing"] == 200_000_000
    assert smap_46["auction_balance_loan"]["max_financing"] == 200_000_000
    assert smap_46["short_term_flipping"]["max_financing"] == 200_000_000
    assert liq_46["bridge_loan_max"] == 200_000_000
    assert smap_46["jeonse_126_leverage"]["bridge_cash_peak"] == (
        liq_46["total_required_funds"] - 200_000_000
    )


def test_7_stress_dsr_3pct_addon_caps_loan_below_ltv_and_tier_cap():
    """연소득 입력 시 스트레스 DSR(+3.0%p, 7.2%, 30년 원리금균등, DSR 40%) 한도가
    min(LTV, 시가 구간 절대캡, 스트레스 DSR)으로 정확히 반영되는지 검증합니다."""
    dsr_70m = calculate_stress_dsr_loan_limit(70_000_000)
    assert dsr_70m is not None
    # 연소득 7,000만원, DSR 40%(연 2,800만원 상환), 금리 7.2%, 30년 → 약 3.44억~3.45억
    assert 340_000_000 <= dsr_70m <= 355_000_000

    prop_12 = _make_sample_property(
        case_no="2026타경1200",
        address="서울특별시 성동구 행당동 346 행당한진타운 101동 701호",
        exclusive_area_m2=84.9,
        appraisal_price=1_200_000_000,
        min_bid_price=960_000_000,
        market_val=1_200_000_000,
        jeonse_val=650_000_000,
        official_price=840_000_000,
    )
    prop_12 = evaluate_and_recommend(prop_12, history=[], reference_date=date(2026, 12, 25))
    liq_dsr = evaluate_funding_strategies(
        prop_12,
        strategies="all",
        annual_income=70_000_000,
        reference_date=date(2026, 12, 25),
    )
    smap = {s["id"]: s for s in liq_dsr["strategies"]}

    # LTV 70%(~7억) 및 절대캡(6억)보다 스트레스 DSR 한도(~3.44억)가 낮으므로 DSR 한도로 제한
    assert smap["first_time_buyer"]["max_financing"] == dsr_70m
    # 일반 경락대출 LTV 40%(~4.0억)보다 스트레스 DSR 한도(~3.44억)가 낮으므로 DSR 한도로 제한
    assert smap["auction_balance_loan"]["max_financing"] == dsr_70m
    assert liq_dsr["bridge_loan_max"] == dsr_70m
    assert smap["jeonse_126_leverage"]["bridge_cash_peak"] == (
        liq_dsr["total_required_funds"] - dsr_70m
    )


def test_8_newborn_9eok_and_policy_mortgage_6eok_strict_three_way_cap():
    """신생아 특례(9억) 및 보금자리론·디딤돌(6억)이 낙찰예상가·감정가·추정시세 중
    단 하나라도 기준을 초과하면 엄격하게 불가 처리되는지 검증합니다."""
    # 낙찰예상가 8.2억(≤9억)이지만 감정가가 9.8억(>9억)인 경우 → 신생아 특례 불가
    prop_nb = _make_sample_property(
        case_no="2026타경9001",
        address="서울특별시 마포구 공덕동 100 공덕래미안 101동 301호",
        exclusive_area_m2=59.9,
        appraisal_price=980_000_000,
        min_bid_price=784_000_000,
        market_val=880_000_000,
        jeonse_val=550_000_000,
        official_price=650_000_000,
        lawd_cd="11440",
        bjdong_cd="1144010200",
        dong_name="공덕동",
    )
    prop_nb = evaluate_and_recommend(prop_nb, history=[], reference_date=date(2026, 12, 25))
    liq_nb = evaluate_funding_strategies(prop_nb, strategies="all", reference_date=date(2026, 12, 25))
    smap_nb = {s["id"]: s for s in liq_nb["strategies"]}
    assert liq_nb["target_bid"] <= 900_000_000
    assert smap_nb["newborn_special"]["eligible"] is False
    assert smap_nb["newborn_special"]["max_financing"] == 0

    # 2025타경475와 유사하게 낙찰예상가 ~5.0억(≤6억), 추정시세 5.8억(≤6억)이지만 감정가 6.33억(>6억) → 보금자리론·디딤돌 불가, 신생아특례 가능!
    prop_pm = _make_sample_property(
        case_no="2025타경475",
        address="서울특별시 송파구 가락동 159-8 윤앤빌프리미엄1 301호",
        property_type="다세대(빌라)",
        exclusive_area_m2=70.12,
        appraisal_price=633_000_000,
        min_bid_price=324_096_000,
        market_val=580_000_000,
        jeonse_val=400_000_000,
        official_price=430_000_000,
        lawd_cd="11710",
        bjdong_cd="1171010700",
        dong_name="가락동",
    )
    prop_pm = evaluate_and_recommend(prop_pm, history=[], reference_date=date(2026, 12, 25))
    liq_pm = evaluate_funding_strategies(prop_pm, strategies="all", reference_date=date(2026, 12, 25))
    smap_pm = {s["id"]: s for s in liq_pm["strategies"]}
    assert liq_pm["target_bid"] <= 600_000_000
    assert smap_pm["policy_mortgage"]["eligible"] is False
    assert smap_pm["policy_mortgage"]["max_financing"] == 0
    assert smap_pm["newborn_special"]["eligible"] is True
    assert smap_pm["newborn_special"]["max_financing"] > 0


def test_9_household_count_blocks_non_complex_tokens_and_district_inflation(monkeypatch):
    """2025타경2485(양재동 122-2 메르디안하우스 16세대) 등 소규모 단지가
    비단지명 토큰('103동', '1동', '주건축물', 단순 지번/도로명주소) 또는 주변 신도시·재개발 지구 기사(11,009세대/16,445세대)로 인해
    500세대+ 대단지로 오탐되지 않는지 검증합니다."""
    Bds = collector_parsers.BdsPlanetScraper
    Naver = collector_parsers.NaverLandScraper

    # 1) 비단지명 토큰 필터링
    for bad in ("1동", "103동", "제15동", "주건축물", "양재동", "구기동 (다세대(빌라))", "원동 (오피스텔)", "외 1필지"):
        assert Bds.is_valid_complex_name(bad) is False, f"Should reject {bad!r}"
    for good in ("메르디안하우스", "롯데캐슬 베네치아", "래미안원펜타스", "중계그린아파트", "힐스테이트운정"):
        assert Bds.is_valid_complex_name(good) is True, f"Should accept {good!r}"

    # 2) 주소에서 비단지명('103동', '주건축물')이 complex_name으로 새어나오지 않는지 확인
    _, c1 = Naver.extract_core_address_and_complex("경기도 화성시 봉담읍 와우로 23-25 103동 2층 201호")
    _, c2 = Naver.extract_core_address_and_complex("서울특별시 종로구 구기동 33-1 주건축물 1동 1층 101호")
    _, c3 = Naver.extract_core_address_and_complex("서울특별시 서초구 양재동 122-2 메르디안하우스 6층 602호")
    assert c1 == ""
    assert c2 == ""
    assert c3 == "메르디안하우스"

    # 3) 신도시·지구·재개발 전체 세대수 오탐 차단 및 12,500세대 상한 적용
    assert Bds.extract_household_count_from_text("동탄신도시 총 16,445세대 공급 예정") == 0
    assert Bds.extract_household_count_from_text("양재동 일대 재개발 11,009세대 추진") == 0
    assert Bds.extract_household_count_from_text("오산 세교지구 13,779세대 입주물량") == 0
    # max() 대신 첫 유효값 채택
    assert Bds.extract_household_count_from_text("메르디안하우스 아파트 16세대 · 인근 1,500세대 대단지") == 16

    # 4) 네트워크 호출 시 단지명 없는 주소('양재동 122-2', '103동', '주건축물')는 외부 검색 자체를 차단해 0 반환
    called = []

    class DummyResp:
        status_code = 200
        text = "<html><body>강남구 다른동 엉뚱한단지 관심단지 아파트 829세대</body></html>"

    class DummyClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, params=None):
            called.append((url, params))
            return DummyResp()

    monkeypatch.setattr(collector_parsers.httpx, "Client", DummyClient)
    assert Bds.verify_household_count("서울특별시 서초구 양재동 122-2", enable_network=True) == 0
    assert Bds.verify_household_count("경기도 화성시 봉담읍 와우로 23-25 103동 2층 201호", enable_network=True) == 0
    assert Bds.verify_household_count("서울특별시 종로구 구기동 33-1 주건축물 1동 1층 101호", enable_network=True) == 0
    assert called == []

    # 5) 유효 단지명이더라도 응답 텍스트에 대상 지역(동/시군구) 및 단지명이 일치하지 않으면 채택 거부
    assert Bds.verify_household_count(
        "서울특별시 서초구 양재동 122-2 메르디안하우스 6층 602호",
        complex_name="메르디안하우스",
        enable_network=True,
    ) == 0
    assert len(called) > 0


def test_10_subway_station_500m_filter_and_lookup():
    """500m 역세권 판별(하버사인 직선거리 · 격자 인덱스 · 환승역 노선 병합) 및 경계값 검증"""
    from shared.subway_stations import (
        STATION_AREA_RADIUS_M,
        find_nearest_subway_station,
        get_loaded_station_count,
    )

    assert STATION_AREA_RADIUS_M == 500
    assert get_loaded_station_count() >= 600

    # 강남역 바로 앞 (≤300m 초역세권 & 환승역)
    near_gn = find_nearest_subway_station(37.4981, 127.0280)
    assert near_gn is not None
    assert near_gn["station_name"] == "강남역"
    assert near_gn["is_station_area"] is True
    assert near_gn["is_super_station_area"] is True
    assert near_gn["station_distance_m"] <= 50
    assert "2호선" in near_gn["station_lines"]

    # 강남역에서 약 420m 떨어진 지점 (≤500m 역세권, >300m)
    mid_gn = find_nearest_subway_station(37.4981 + 0.0038, 127.0280)
    assert mid_gn is not None
    assert mid_gn["is_station_area"] is True
    assert mid_gn["is_super_station_area"] is False
    assert 350 <= mid_gn["station_distance_m"] <= 500

    # GTX-A 동탄역 인근 (≤500m 역세권)
    near_dt = find_nearest_subway_station(37.2005, 127.0958)
    assert near_dt is not None
    assert near_dt["station_name"] == "동탄역"
    assert near_dt["is_station_area"] is True
    assert "GTX-A" in near_dt["station_lines"]

    # 역이 없는 산간/외곽 지점 또는 None → 역세권 미해당
    assert find_nearest_subway_station(None, None) is None
    far_rural = find_nearest_subway_station(37.8500, 127.5500)
    assert far_rural is None or far_rural["is_station_area"] is False


