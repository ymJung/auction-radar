import logging
import pytest

from app.analyzer import (
    evaluate_and_recommend,
    evaluate_funding_strategies,
    get_effective_jeonse_leverage_cap,
    simulate_bid_for_property,
)
from app.models import (
    FILTER_STATUS_ACTIVE,
    FILTER_STATUS_EXCLUDED_SHARE_SALE,
    AsilData,
    AuctionProperty,
    BdsPlanetData,
    DiscoData,
    MolitData,
    NaverLandData,
    OfficialPriceData,
)
from app.scrapers.parsers import CourtAuctionParser
from app.scrapers.pipeline import build_property_from_raw_dict, build_tracked_winning_history
from app.screener import SafePropertyScreener, ScreeningConfig


def _make_clean_apt_property(**overrides) -> AuctionProperty:
    """정상 100% 소유권 서울 아파트 기본 픽스처 (대지권 비율 표기 포함)"""
    defaults = dict(
        court_code="000210",
        case_no="2026타경99001",
        item_no=1,
        court_name="서울동부지방법원",
        property_type="아파트",
        address="서울특별시 광진구 자양동 680 래미안프리미어팰리스 101동 1203호",
        exclusive_area_m2=84.92,
        original_exclusive_area_m2=84.92,
        land_share_m2=26.95,
        appraisal_price=1_200_000_000,
        min_bid_price=960_000_000,
        bid_deposit=96_000_000,
        failed_count=1,
        auction_date="2026-12-30",
        status="진행중",
        has_tenant=False,
        occupant_type="소유자",
        occupancy_detail="전입세대열람 결과 임차인 없음. 소유자 세대 직접 거주. 대지권 지분 26.95/1000 정상 등기.",
        has_rights_defect=False,
        base_right_info="최선순위 근저당권 이후 전부 소멸 (인수권리 0원). 대지권비율 1000분의 26.95, 토지 지분 비율 정상.",
        assumed_rights_amount=0,
        unpaid_mgmt_fee=500_000,
        unpaid_mgmt_months=2,
        unpaid_mgmt_note="미납관리비 50만원",
        disco=DiscoData(
            nearby_sold_price_avg=1_220_000_000,
            recent_sold_case="인근 동일평형 매각",
            price_per_pyeong=47_000_000,
            distance_m=80,
        ),
        molit=MolitData(
            dong_name="자양동",
            lawd_cd="11215",
            total_tx_count=12,
            similar_area_avg_price=1_230_000_000,
            min_deal_price=1_180_000_000,
            max_deal_price=1_280_000_000,
            recent_trend="보합",
            transactions=[],
        ),
        asil=AsilData(
            is_redev_zone=False,
            redev_zone_name="일반 주거지역",
            redev_stage="비해당",
            asil_case_summary="전용면적 84.92㎡, 대지권 26.95/1000 (100% 단독소유권)",
        ),
        bdsplanet=BdsPlanetData(
            approval_date="2017-10-15",
            built_year=2017,
            building_age_years=9,
            age_condition_grade="준신축",
            total_floors=25,
            household_count=750,
            structure_type="철근콘크리트조",
        ),
        official_price=OfficialPriceData(
            reference_year=2026,
            official_price=820_000_000,
            jeonse_insurance_limit=1_033_200_000,
            can_zero_gap_invest=True,
        ),
        naver_land=NaverLandData(
            complex_or_area_name="래미안프리미어팰리스",
            asking_sale_min=1_210_000_000,
            asking_sale_avg=1_250_000_000,
            asking_jeonse_avg=780_000_000,
            active_listing_count=8,
            verified_property_type="아파트",
        ),
    )
    defaults.update(overrides)
    return AuctionProperty(**defaults)


@pytest.mark.parametrize(
    "label,text",
    [
        ("지분매각", "매각물건명세서 비고: 본건은 지분매각 물건으로 공유자 우선매수 가능"),
        ("공유지분", "사건 요약: 채무자 소유 공유지분 매각 사건입니다."),
        ("지분전부", "물건목록 비고: 김○○ 지분전부 매각 대상"),
        ("지분일부", "매각물건명세서: 채무자 보유 지분일부 경매 진행"),
        ("아라비아 ○분의 ○", "갑구 순위 2번 소유권 2분의 1 매각 대상"),
        ("한글 ○분의 ○", "비고란: 전유부분 소유권 이분의 일 매각"),
        ("N/M 매각대상", "물건 목록: 건물 전유부분 매각대상 1/2 (건물·대지권 일괄)"),
        ("N/M 괄호", "서울 강남구 역삼동 현대아파트 101동 502호 (1/3)"),
        ("우선매수신고", "매각물건명세서 비고: 우선매수신고 접수 가능 물건"),
        ("공유자", "사건 요약: 타 공유자 점유 중이며 협의 필요"),
    ],
)
def test_expanded_share_sale_keywords_detected_with_snippet(label: str, text: str) -> None:
    """요구사항 1: 확장된 지분매각 키워드/패턴이 모두 is_share_sale=True 및 스니펫과 함께 감지되는지 검증"""
    res = CourtAuctionParser.analyze_share_sale(text=text)
    assert res["is_share_sale"] is True, f"{label} 미감지: {text}"
    assert res["reason"], f"{label} 제외 사유 누락"
    assert res["snippet"], f"{label} 원본 스니펫 누락"


@pytest.mark.parametrize(
    "label,text",
    [
        ("대지권 26.95/1000", "전용면적 84.92㎡, 대지권 26.95/1000 정상 등기, 말소기준권리 이후 전부 소멸"),
        ("대지권 지분 26.95/1000", "매각물건명세서: 대지권 지분 26.95/1000, 소유자 직접 거주"),
        ("대지권비율 분의 표기", "소유권대지권 10000분의 269.5, 대지권비율 54321.5분의 38.42"),
        ("토지 지분 비율", "토지 지분 비율 33.4/12000, 토지 지분 32.5㎡ 정상 포함"),
        ("대지지분 면적", "대지지분 45.48㎡, 대지권지분 31.2㎡, 100% 소유권 매각"),
        ("명시적 부정문", "지분매각 아님, 공유자 없음, 우선매수신고 없음, 비지분 정상 물건"),
        ("날짜·층수·1/1 슬래시", "매각기일 2026/12/30, 지상 5/15층, 물건 1/1 전부 매각"),
    ],
)
def test_false_positive_safeguard_for_normal_100pct_apartments(label: str, text: str) -> None:
    """요구사항 3: 대지권 지분/토지 지분 비율·부정문·날짜/층수 표현에 대해 정상 100% 아파트가 오탐 제외되지 않아야 함"""
    res = CourtAuctionParser.analyze_share_sale(
        text=text,
        address="서울특별시 광진구 자양동 680 래미안프리미어팰리스 101동 1203호",
        property_type="아파트",
        exclusive_area_m2=84.92,
        appraisal_price=1_200_000_000,
        reference_market_value=1_230_000_000,
    )
    assert res["is_share_sale"] is False, f"{label} 오탐 발생: {res}"


def test_mixed_land_share_and_real_building_share_sale_still_detected() -> None:
    """대지권 비율(안전)과 실제 전유부분 지분매각이 함께 적힌 문서는 정확히 지분매각으로 감지해야 함"""
    text = (
        "대지권 26.95/1000 정상 등기. "
        "비고: 단, 본건 건물 전유부분은 채무자 지분전부(2분의 1) 매각 대상임."
    )
    res = CourtAuctionParser.analyze_share_sale(text=text)
    assert res["is_share_sale"] is True
    assert "지분전부" in res["snippet"] or "2분의 1" in res["snippet"]


def test_hard_filter_excluded_share_sale_skips_scoring_and_logs(caplog: pytest.LogCaptureFixture) -> None:
    """
    요구사항 2 & 4:
    - is_share_sale=True 물건은 점수 계산(0점)·추천 리스트(recommendation=None)에서 EXCLUDED_SHARE_SALE로 즉시 제외
    - 디버깅·로그 확인용 제외 사유, 원본 텍스트 스니펫, 원 전용면적(매각지분면적 아님) 보존
    - 일반 주담대·정책대출·전세보증보험(126%) 시뮬레이션 원천 차단
    """
    history = build_tracked_winning_history()
    prop = _make_clean_apt_property(
        case_no="2026타경99002",
        exclusive_area_m2=84.92,
        original_exclusive_area_m2=84.92,
        base_right_info="매각물건명세서 비고: 채무자 지분전부(2분의 1) 매각, 우선매수신고 가능",
    )

    with caplog.at_level(logging.WARNING):
        result = evaluate_and_recommend(prop, history)

    # Hard Filter 검증
    assert result.is_share_sale is True
    assert result.is_share_auction is True
    assert result.filter_status == FILTER_STATUS_EXCLUDED_SHARE_SALE
    assert result.is_attractive is False
    assert result.attractiveness_score == 0
    assert result.recommendation is None
    assert result.share_sale_reason
    assert "지분전부" in result.share_sale_snippet or "2분의 1" in result.share_sale_snippet
    assert any(FILTER_STATUS_EXCLUDED_SHARE_SALE in r for r in result.rejection_reasons)

    # 로그에 EXCLUDED_SHARE_SALE + 원 전용면적 + 스니펫 기록 확인
    assert any(
        FILTER_STATUS_EXCLUDED_SHARE_SALE in rec.message
        and "original_exclusive_area_m2=84.92" in rec.message
        for rec in caplog.records
    )

    # 시세 매칭 보호: 전세보증보험(126%)·주담대·정책대출·입찰 시뮬레이션 원천 차단 확인
    assert result.official_price.jeonse_insurance_limit == 0
    assert result.official_price.can_zero_gap_invest is False

    eff_cap, ins_126, mkt_j, cap_note = get_effective_jeonse_leverage_cap(result)
    assert (eff_cap, ins_126, mkt_j) == (0, 0, 0)
    assert "차단" in cap_note

    bid_sim = simulate_bid_for_property(result, 980_000_000)
    assert bid_sim["simulation_blocked"] is True
    assert bid_sim["filter_status"] == FILTER_STATUS_EXCLUDED_SHARE_SALE
    assert bid_sim["jeonse_insurance_limit_126"] == 0

    funding = evaluate_funding_strategies(result, strategies="all", available_cash=300_000_000)
    assert funding["is_share_sale"] is True
    assert funding["simulation_blocked"] is True
    assert funding["loan_simulation_blocked"] is True
    assert funding["jeonse_126_simulation_blocked"] is True
    assert funding["filter_status"] == FILTER_STATUS_EXCLUDED_SHARE_SALE
    assert all(s["eligible"] is False and s["max_financing"] == 0 and s["simulation_blocked"] is True for s in funding["strategies"])

    # SafePropertyScreener도 점수 계산 없이 EXCLUDED_SHARE_SALE로 즉시 제외
    screener = SafePropertyScreener(ScreeningConfig(target_city="서울", target_districts=()))
    scr = screener.screen(result)
    assert scr.is_safe is False
    assert scr.status == FILTER_STATUS_EXCLUDED_SHARE_SALE
    assert scr.is_share_sale is True
    assert scr.safety_score == 0
    assert scr.share_sale_snippet


def test_normal_apartment_with_land_share_passes_hard_filter_and_screener() -> None:
    """정상 100% 소유권 아파트(대지권 26.95/1000 표기 포함)는 ACTIVE로 정상 통과·점수·추천·시뮬레이션 실행"""
    history = build_tracked_winning_history()
    clean_prop = _make_clean_apt_property()
    result = evaluate_and_recommend(clean_prop, history)

    assert result.is_share_sale is False
    assert result.is_share_auction is False
    assert result.filter_status == FILTER_STATUS_ACTIVE
    assert result.is_attractive is True
    assert result.attractiveness_score > 0
    assert result.recommendation is not None
    assert result.official_price.jeonse_insurance_limit > 0

    screener = SafePropertyScreener(ScreeningConfig(target_city="서울", target_districts=()))
    scr = screener.screen(result)
    assert scr.is_safe is True
    assert scr.status == "PASSED"
    assert scr.is_share_sale is False
    assert scr.safety_score > 0


def test_original_exclusive_area_preserved_not_share_divided_area() -> None:
    """요구사항 4: 지분매각 시 매각 지분 면적(42.46㎡)이 아닌 등기/건축물대장상 원 전용면적(84.92㎡)을 보존"""
    assert (
        CourtAuctionParser.extract_original_exclusive_area_m2(
            "전용면적 84.92㎡ 중 지분 1/2 (매각지분면적 42.46㎡)",
            fallback_area_m2=42.46,
        )
        == 84.92
    )
    assert (
        CourtAuctionParser.extract_original_exclusive_area_m2(
            "매각지분면적 29.99㎡ (건축물대장상 전용면적 59.98㎡ 중 2분의 1)",
            fallback_area_m2=29.99,
        )
        == 59.98
    )
    assert (
        CourtAuctionParser.extract_original_exclusive_area_m2(
            "전유부분 114.8㎡ 중 1/4 지분매각 (28.7㎡)",
            fallback_area_m2=28.7,
        )
        == 114.8
    )

    # 파이프라인(build_property_from_raw_dict)에서도 원 전용면적이 보존되고 126% 한도는 0으로 차단되는지 확인
    history = build_tracked_winning_history()
    raw = {
        "court_code": "000210",
        "case_no": "2026타경99003",
        "item_no": 1,
        "court_name": "서울동부지방법원",
        "property_type": "아파트",
        "address": "서울특별시 광진구 자양동 680 래미안프리미어팰리스 101동 1203호",
        "exclusive_area_m2": 42.46,  # 잘못 파싱된 지분 면적이 들어온 상황 가정
        "land_share_m2": 26.95,
        "appraisal_price": 600_000_000,
        "min_bid_price": 480_000_000,
        "failed_count": 1,
        "auction_date": "2026-12-30",
        "occupancy_detail": "채무자 점유, 임차인 없음",
        "base_right_info": "근저당권 이후 소멸",
        "remarks": "전용면적 84.92㎡ 중 지분 1/2 매각 (매각지분면적 42.46㎡), 공유자 우선매수신고 가능",
        "assumed_rights_amount": 0,
        "unpaid_mgmt_note": "미납관리비 없음",
        "court_doc_html": "<p>임차인 없음. 소유자 거주. 전용면적 84.92㎡ 중 지분 1/2 매각.</p>",
        "disco_payload": {"nearby_sales": [{"date": "2026-10", "name": "인근", "area_m2": 84.92, "price": 1_220_000_000, "distance_m": 60}]},
        "molit_xml": "<response><body><items><item><거래금액>123,000</거래금액><전용면적>84.92</전용면적><층>10</층><아파트>래미안</아파트><년>2026</년><월>10</월><일>5</일></item></items></body></response>",
        "dong_name": "자양동",
        "lawd_cd": "11215",
        "asil_html": "<p>일반구역</p>",
        "approval_date": "2017-10-15",
        "total_floors": 25,
        "household_count": 750,
        "official_price": 820_000_000,
        "naver_complex": "래미안프리미어팰리스",
        "naver_sales": [1_210_000_000, 1_250_000_000],
        "naver_jeonses": [780_000_000],
    }
    built = build_property_from_raw_dict(raw, history, enable_network_verification=False)
    assert built.is_share_sale is True
    assert built.filter_status == FILTER_STATUS_EXCLUDED_SHARE_SALE
    assert built.original_exclusive_area_m2 == 84.92
    assert built.exclusive_area_m2 == 84.92
    assert built.attractiveness_score == 0
    assert built.recommendation is None
    assert built.official_price.jeonse_insurance_limit == 0
    assert built.official_price.can_zero_gap_invest is False
