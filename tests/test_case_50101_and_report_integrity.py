"""
AuctionRadar 분석 리포트 및 데이터 산출 로직 5대 버그/왜곡 수정 검증 단위 테스트:
1. 유찰 횟수 계산/표기 버그: 감정가 10억 · 최저가 8억(80.0%)인데 failed_count=0 입력 시
   법원별 통상 저감률(서울/수도권 20%, 지방 30%) 교차 검증으로 '1회 유찰 (2차 진행)' 보정 및 불일치 경고
2. 실거래·디스코 API 미연동(추정치) 시 오염 방지: is_estimated_price=True 부여, 매력도 감점/선정 보류,
   추천 입찰가·안전마진·대출/갭투자 시뮬레이션 상단 배너 표시 및 추정 라벨 표기
3. 전세 시세 과대 추정 및 갭투자 왜곡 방지: 표본 0건/API 미연동 시 일괄 70% 자동 생성 금지,
   '전세 시세 미확인(수동 조회 필요)' 처리 및 참고용 전세가율(50%/60%/65%) 시나리오 표시
4. 기일경과·낙찰 종료 물건 출력 모드 분리: 낙찰/취하/기각/변경/정지 또는 매각기일 < 기준일 시
   자동 '종료(복기) 모드' 전환('복기용 가정 시뮬레이션' 표기, 상담 프롬프트/스크리닝 제외 옵션)
5. 신생아 특례 디딤돌 대출 불가 사유 문구 중복 제거(1줄 요약 + 기준값 1회 표기) 및
   2026타경50101 통합 재현 테스트
"""
from __future__ import annotations

from datetime import date

import pytest

from app.analyzer import (
    ESTIMATED_PRICE_BANNER,
    build_ai_discussion_text,
    build_bulk_ai_discussion_text,
    check_auction_date_expiry,
    detect_estimated_price_sources,
    evaluate_and_recommend,
    evaluate_funding_strategies,
    get_effective_jeonse_leverage_cap,
    is_jeonse_market_confirmed,
    resolve_failed_count_info,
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
from app.screener import SafePropertyScreener
from collector.sources import courtauction as collector_courtauction
from collector.sources import pipeline as collector_pipeline
from shared.auction_utils import (
    get_court_reduction_rate,
    validate_appraisal_and_min_bid,
)


def _make_case_50101_property(
    *,
    failed_count: int = 0,
    status: str = "낙찰",
    auction_date: str = "2026-11-23",
    appraisal_price: int = 1_000_000_000,
    min_bid_price: int = 800_000_000,
    estimated_price: int = 1_290_000_000,
    fake_jeonse_70pct: int = 896_550_000,
    active_listing_count: int = 0,
    jeonse_listing_count: int | None = 0,
    api_unlinked: bool = True,
) -> AuctionProperty:
    """
    2026타경50101 재현 픽스처:
    - 감정가 10억 원, 최저매각가격 8억 원(80.0%), 원본 failed_count=0
    - 1988년식 1개 동 160세대 구축 아파트
    - 디스코·국토부 실거래가 API 미연동 (감정가 기준 추정치 12.9억)
    - 매각기일 2026-11-23 경과 및 상태 '낙찰'
    """
    if api_unlinked:
        disco_case = "방배동 감정가 기준 추정 (84.9㎡ · 디스코 실조회 미연동)"
        molit_trend = "실거래 API 미연동 (감정가 기준 추정치 · 국토부 공식 실거래가 확인 필요)"
        molit_tx_name = "방배동 감정가기준추정(실거래API미연동)"
    else:
        disco_case = "방배동 84.9㎡ 최근 실매각 12.9억"
        molit_trend = "국토부 실거래가 최근 3개월 거래 반영"
        molit_tx_name = "방배구축아파트"

    return AuctionProperty(
        court_code="000210",
        case_no="2026타경50101",
        item_no=1,
        court_name="서울중앙지방법원",
        property_type="아파트",
        address="서울특별시 서초구 방배동 100-1 방배구축아파트 1동 502호",
        exclusive_area_m2=84.9,
        land_share_m2=42.0,
        appraisal_price=appraisal_price,
        min_bid_price=min_bid_price,
        bid_deposit=int(min_bid_price * 0.10),
        failed_count=failed_count,
        auction_date=auction_date,
        status=status,
        has_tenant=False,
        occupant_type="소유자",
        occupancy_detail="현황조사서상 소유자 세대 직접 점유 (임차인 없음)",
        has_rights_defect=False,
        base_right_info="2019-06-10 근저당권 말소기준권리 이후 전부 소멸 (인수권리 없음)",
        assumed_rights_amount=0,
        unpaid_mgmt_fee=450_000,
        unpaid_mgmt_months=2,
        unpaid_mgmt_note="관리사무소 확인 45만원 미납 (2개월분)",
        disco=DiscoData(
            nearby_sold_price_avg=estimated_price,
            recent_sold_case=disco_case,
            price_per_pyeong=int(estimated_price / (84.9 / 3.3058)),
            distance_m=150,
        ),
        molit=MolitData(
            dong_name="방배동",
            lawd_cd="11650",
            bjdong_cd="1165010100",
            total_tx_count=1 if api_unlinked else 5,
            similar_area_avg_price=estimated_price,
            min_deal_price=estimated_price,
            max_deal_price=estimated_price,
            recent_trend=molit_trend,
            transactions=[
                MolitTransactionItem(
                    contract_date="2026-11-01",
                    building_name=molit_tx_name,
                    exclusive_area_m2=84.9,
                    floor=5,
                    deal_amount=estimated_price,
                )
            ],
        ),
        asil=AsilData(
            is_redev_zone=False,
            redev_zone_name="해당없음 (방배동 일반주거권역)",
            redev_stage="일반주거지역",
            asil_case_summary="1988년식 1개 동 160세대 구축 아파트",
        ),
        bdsplanet=BdsPlanetData(
            approval_date="1988-05-15",
            built_year=1988,
            building_age_years=38,
            total_floors=12,
            household_count=160,
            structure_type="철근콘크리트조",
            age_condition_grade="노후-구축",
        ),
        official_price=OfficialPriceData(
            official_price=820_000_000,
            reference_year=2026,
            rule_multiplier=1.26,
            jeonse_insurance_limit=int(round(820_000_000 * 1.26, -4)),
            can_zero_gap_invest=False,
        ),
        naver_land=NaverLandData(
            complex_or_area_name="방배구축아파트",
            asking_sale_min=0 if api_unlinked else estimated_price,
            asking_sale_avg=0 if api_unlinked else estimated_price,
            asking_jeonse_avg=fake_jeonse_70pct,
            active_listing_count=active_listing_count,
            jeonse_listing_count=jeonse_listing_count,
            jeonse_is_verified=False if api_unlinked else True,
            verified_property_type="아파트",
            verification_source="소재지/건축물대장 아파트 확인",
        ),
    )


def test_1_failed_count_crosscheck_corrects_zero_when_min_bid_is_80pct_and_respects_court_rate():
    """1. 감정가 10억 / 최저가 8억(80.0%)인데 failed_count=0(또는 None)이면 '1회 유찰 (2차 진행)'으로 자동 보정하고
    법원별 저감률(서울 20% vs 지방/수원 30%)을 반영하며, 법원 원본 failed_count>=1은 우선 신뢰하는지 검증."""
    assert get_court_reduction_rate(court_name="서울중앙지방법원") == pytest.approx(0.20)
    assert get_court_reduction_rate(court_name="부산지방법원") == pytest.approx(0.30)
    assert get_court_reduction_rate(court_name="수원지방법원 성남지원") == pytest.approx(0.30)

    # (A) 서울중앙지법 10억 / 8억(80.0%) · 원본 0회 -> 1회 유찰 (2차 진행) 보정 + 경고
    res_seoul = validate_appraisal_and_min_bid(
        appraisal_price=1_000_000_000,
        min_bid_price=800_000_000,
        failed_count=0,
        court_name="서울중앙지방법원",
    )
    assert res_seoul["failed_count"] == 1
    assert res_seoul["failed_count_corrected"] is True
    assert "1회 유찰 (2차 진행)" in res_seoul["failed_count_warning"]

    # (B) 지방 법원(30% 저감) 10억 / 4.9억(49.0%) · 원본 0회 -> 2회 유찰 (3차 진행) 보정
    res_regional = validate_appraisal_and_min_bid(
        appraisal_price=1_000_000_000,
        min_bid_price=490_000_000,
        failed_count=0,
        court_name="부산지방법원",
    )
    assert res_regional["failed_count"] == 2
    assert res_regional["failed_count_corrected"] is True

    # (C) 서울(20% 저감) 10억 / 5.12억(51.2%) · 원본 누락 -> 3회 유찰
    res_seoul_3 = validate_appraisal_and_min_bid(
        appraisal_price=1_000_000_000,
        min_bid_price=512_000_000,
        failed_count=None,
        court_name="서울중앙지방법원",
    )
    assert res_seoul_3["failed_count"] == 3

    # (D) 신건 10억 / 10억(100%) · 원본 0회 -> 0회 유지 (오보정 없음)
    res_new = validate_appraisal_and_min_bid(
        appraisal_price=1_000_000_000,
        min_bid_price=1_000_000_000,
        failed_count=0,
        court_name="서울중앙지방법원",
    )
    assert res_new["failed_count"] == 0
    assert res_new["failed_count_corrected"] is False

    # (E) 법원 원본 유찰 횟수(>=1) 우선 신뢰 확인 (예: 3회 유찰)
    res_trust = validate_appraisal_and_min_bid(
        appraisal_price=1_000_000_000,
        min_bid_price=512_000_000,
        failed_count=3,
        court_name="서울중앙지방법원",
    )
    assert res_trust["failed_count"] == 3
    assert res_trust["failed_count_corrected"] is False

    # (F) AuctionProperty 리포트에서도 '0회 유찰' 대신 '1회 유찰 (2차 진행)' 표기
    prop = _make_case_50101_property(failed_count=0)
    info = resolve_failed_count_info(prop)
    assert info["failed_count"] == 1
    assert info["display_label"] == "1회 유찰 (2차 진행)"
    assert info["corrected"] is True


def test_2_estimated_price_flag_penalizes_score_holds_attraction_and_renders_banners():
    """2. 실거래·디스코 API 미연동(추정치) 시 is_estimated_price=True 부여, 매력도 감점/보류,
    추천 입찰가·안전마진·대출/갭투자 시뮬레이션 상단 배너 및 추정 라벨 표기 검증."""
    ref_today = date(2026, 12, 25)
    # 진행중 미래 기일로 비교(추정치 vs 실거래 연동)
    prop_est = _make_case_50101_property(
        failed_count=1,
        status="진행중",
        auction_date="2027-02-10",
        api_unlinked=True,
    )
    prop_real = _make_case_50101_property(
        failed_count=1,
        status="진행중",
        auction_date="2027-02-10",
        api_unlinked=False,
        active_listing_count=4,
        jeonse_listing_count=2,
        fake_jeonse_70pct=650_000_000,
    )

    est_info = detect_estimated_price_sources(prop_est)
    assert est_info["is_estimated_price"] is True
    assert est_info["banner"] == ESTIMATED_PRICE_BANNER

    eval_est = evaluate_and_recommend(prop_est, history=[], reference_date=ref_today)
    eval_real = evaluate_and_recommend(prop_real, history=[], reference_date=ref_today)

    assert eval_est.is_estimated_price is True
    assert eval_est.recommendation is not None
    assert eval_est.recommendation.is_estimated_price is True
    assert eval_est.is_attractive is False  # 매력 매물 선정 보류
    assert eval_est.attractiveness_score <= 55
    assert eval_est.attractiveness_score < eval_real.attractiveness_score  # 실거래 연동 대비 명확히 감점

    assert eval_real.is_estimated_price is False
    assert eval_real.is_attractive is True

    # 리포트 상단 배너가 추천 입찰가(섹션 5) & 자금 유동성(섹션 6) 영역에 모두 노출되고 추정 라벨 포함
    report = build_ai_discussion_text(eval_est, include_prompt=True, strategies="all", reference_date=ref_today)
    assert report.count(ESTIMATED_PRICE_BANNER) >= 3  # 상단 + 섹션5 + 섹션6
    assert "추정" in report
    assert "⭐ 적정 추천 입찰가" not in report  # 추정치 기반이므로 확정 추천 입찰가처럼 표기 금지

    # 안전 매물 스크리너도 실거래 미연동 추정치 시세 물건을 보류/제외
    screener = SafePropertyScreener()
    scr_res = screener.screen(eval_est)
    assert scr_res.is_safe is False
    assert any("실거래 API 미연동" in r for r in scr_res.rejection_reasons)


def test_3_unverified_jeonse_blocks_70pct_auto_generation_and_shows_reference_scenarios(monkeypatch):
    """3. 전세 표본 0건 또는 API 미연동 시 매매가×70% 자동 생성으로 실효 전세 상한을 확정하지 않고,
    '전세 시세 미확인(수동 조회 필요)' 처리 및 전세가율 50%/60%/65% 참고 시나리오 표시 검증."""
    ref_today = date(2026, 12, 25)
    # 기존 왜곡 수치(8억 9,655만원)가 들어온 구형 객체라도 API 미연동/표본 0건이면 차단되어야 함
    prop = _make_case_50101_property(
        failed_count=1,
        status="진행중",
        auction_date="2027-02-10",
        fake_jeonse_70pct=896_550_000,
        active_listing_count=0,
        jeonse_listing_count=0,
        api_unlinked=True,
    )
    assert is_jeonse_market_confirmed(prop) is False

    eff_cap, ins_126, mkt_jeonse, cap_note = get_effective_jeonse_leverage_cap(prop)
    assert eff_cap == 0
    assert mkt_jeonse == 0
    assert "전세 시세 미확인(수동 조회 필요)" in cap_note

    evaluated = evaluate_and_recommend(prop, history=[], reference_date=ref_today)
    assert evaluated.official_price.can_zero_gap_invest is False

    liq = evaluate_funding_strategies(evaluated, strategies="all", reference_date=ref_today)
    assert liq["jeonse_confirmed"] is False
    assert liq["jeonse_status_label"] == "전세 시세 미확인(수동 조회 필요)"
    scenarios = liq["jeonse_reference_scenarios"]
    assert [s["ratio_pct"] for s in scenarios] == [50, 60, 65]
    # 50% 시나리오 전세가 < 60% < 65%, 반대로 예상 갭은 50% > 60% > 65%
    assert scenarios[0]["assumed_jeonse"] < scenarios[1]["assumed_jeonse"] < scenarios[2]["assumed_jeonse"]
    assert scenarios[0]["estimated_gap"] > scenarios[1]["estimated_gap"] > scenarios[2]["estimated_gap"]

    jeonse_strat = {s["id"]: s for s in liq["strategies"]}["jeonse_126_leverage"]
    assert jeonse_strat["eligible"] is False
    assert jeonse_strat["max_financing"] == 0  # 8억 9,655만원으로 확정 금지!
    assert "전세 시세 미확인(수동 조회 필요)" in jeonse_strat["eligibility_status"]
    assert "8억 9,655만원" not in jeonse_strat["sub_note"]

    report = build_ai_discussion_text(evaluated, include_prompt=True, strategies="all", reference_date=ref_today)
    assert "전세 시세 미확인(수동 조회 필요)" in report
    assert "전세가율 50%" in report
    assert "전세가율 60%" in report
    assert "전세가율 65%" in report
    assert "8억 9,655만원" not in report

    # 파이프라인(analyze_case_on_demand) 자체가 API 미연동 시 68~71% 가짜 전세가를 생성하지 않는지 검증
    official_mock = {
        "court_code": "000210",
        "court_name": "서울중앙지방법원",
        "case_no": "2026타경50101",
        "item_no": 1,
        "address": "서울특별시 서초구 방배동 100-1 방배구축아파트 1동 502호",
        "complex_name": "방배구축아파트",
        "dong_name": "방배동",
        "lawd_cd": "11650",
        "bjdong_cd": "1165010100",
        "property_type": "아파트",
        "exclusive_area_m2": 84.9,
        "land_share_m2": 42.0,
        "appraisal_price": 1_000_000_000,
        "min_bid_price": 800_000_000,
        "failed_count": 0,
        "auction_date": "2026-11-23",
        "approval_date": "1988-05-15",
        "total_floors": 12,
        "remarks": "",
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
    built = collector_pipeline.analyze_case_on_demand("2026타경50101", history=[], overrides={"item_no": 1})
    assert built.failed_count == 1  # 0 -> 1 자동 보정
    assert built.naver_land.asking_jeonse_avg == 0
    assert built.naver_land.jeonse_listing_count == 0
    assert built.naver_land.jeonse_is_verified is False
    assert built.is_estimated_price is True


def test_4_closed_and_expired_auction_switches_to_review_mode_and_excludes_prompts():
    """4. 상태가 낙찰/취하/기각/변경/정지이거나 매각기일 < 기준일이면 종료(복기) 모드로 자동 전환되고,
    신규 입찰 추천 문구 대신 '복기용 가정 시뮬레이션' 표기 및 상담/스크리닝 제외 옵션이 동작하는지 검증."""
    ref_today = date(2026, 12, 25)

    for closed_st in ("낙찰", "취하", "기각", "변경", "정지"):
        p_st = _make_case_50101_property(status=closed_st, auction_date="2027-03-01", api_unlinked=False)
        exp = check_auction_date_expiry(p_st, reference_date=ref_today)
        assert exp["is_closed_mode"] is True, f"Status {closed_st!r} should trigger REVIEW mode"
        assert exp["output_mode"] == "REVIEW"

        # 기본 스크리너에서도 종료 상태는 제외
        scr = SafePropertyScreener().screen(p_st, reference_date=ref_today)
        assert scr.is_safe is False

    # 기일경과(2026-11-23 < 2026-12-25) & 상태 '낙찰'
    prop_closed = _make_case_50101_property(status="낙찰", auction_date="2026-11-23")
    eval_closed = evaluate_and_recommend(prop_closed, history=[], reference_date=ref_today)
    assert eval_closed.is_attractive is False

    # (A) 기본 복기 모드 출력: '종료(복기) 모드', '복기용 가정 시뮬레이션' 표기, 신규 입찰 추천 문구 제거
    review_text = build_ai_discussion_text(
        eval_closed,
        include_prompt=True,
        strategies="all",
        reference_date=ref_today,
        exclude_closed_prompt=False,
    )
    assert "종료(복기) 모드" in review_text
    assert "복기용 가정 시뮬레이션" in review_text
    assert "입찰 당일 필수 현금" not in review_text
    assert "적정 추천 입찰가" not in review_text
    assert "종료 물건 사후 복기(Review) 핵심 질문" in review_text

    # (B) exclude_closed_prompt=True 옵션: 상담 프롬프트 생성 대상에서 제외
    no_prompt_text = build_ai_discussion_text(
        eval_closed,
        include_prompt=True,
        strategies="all",
        reference_date=ref_today,
        exclude_closed_prompt=True,
    )
    assert "상담 프롬프트 생성 제외" in no_prompt_text
    assert "종료 물건 사후 복기(Review) 핵심 질문" not in no_prompt_text
    assert "토론하고 싶은 핵심 질문" not in no_prompt_text

    # (C) 벌크 비교 상담 텍스트: 기본 exclude_closed=True 시 종료 물건 자동 제외
    prop_active = _make_case_50101_property(
        failed_count=1,
        status="진행중",
        auction_date="2027-02-20",
        api_unlinked=False,
        active_listing_count=4,
        jeonse_listing_count=2,
        fake_jeonse_70pct=650_000_000,
    )
    prop_active.case_no = "2026타경50202"
    eval_active = evaluate_and_recommend(prop_active, history=[], reference_date=ref_today)

    bulk_text = build_bulk_ai_discussion_text(
        [eval_closed, eval_active],
        include_prompt=True,
        reference_date=ref_today,
        exclude_closed=True,
    )
    assert "2026타경50202" in bulk_text
    assert "2026타경50101" not in bulk_text
    assert "기일경과·종료 물건 1건 자동 제외" in bulk_text


def test_5_newborn_special_deduplicated_wording_and_full_case_50101_reproduction():
    """5. 신생아 특례 디딤돌 대출 불가 사유 문구 중복 제거(1줄 요약 + 기준값 1회 표기) 및
    2026타경50101(감정가 10억/최저가 8억/API 미연동/기일경과/낙찰/1988년식 160세대) 전체 통합 검증."""
    ref_today = date(2026, 12, 25)
    prop = _make_case_50101_property(
        failed_count=0,
        status="낙찰",
        auction_date="2026-11-23",
        appraisal_price=1_000_000_000,
        min_bid_price=800_000_000,
        estimated_price=1_290_000_000,
        fake_jeonse_70pct=896_550_000,
        active_listing_count=0,
        jeonse_listing_count=0,
        api_unlinked=True,
    )

    evaluated = evaluate_and_recommend(prop, history=[], reference_date=ref_today)
    liq = evaluate_funding_strategies(evaluated, strategies="all", reference_date=ref_today)
    smap = {s["id"]: s for s in liq["strategies"]}
    nb = smap["newborn_special"]

    # (5-A) 신생아 특례 불가 사유 문구: 각 기준값(감정가/기준가/추정시세)이 sub_note와 eligibility_status 안에서 1회씩만 표기
    assert nb["eligible"] is False
    assert nb["max_financing"] == 0
    assert nb["sub_note"].count("감정가") == 1
    assert nb["sub_note"].count("추정시세") == 1
    assert nb["sub_note"].count("10억원") == 1
    assert nb["eligibility_status"].count("감정가") == 1
    assert nb["eligibility_status"].count("추정시세") == 1
    assert "\n" not in nb["sub_note"]  # 1줄 요약

    # (5-B) 2026타경50101 1~4번 통합 검증
    # 1. 유찰 횟수 0 -> 1 자동 보정
    assert evaluated.failed_count == 1
    assert "1회 유찰 (2차 진행)" in evaluated.failed_count_warning
    # 2. 실거래·디스코 API 미연동 플래그 및 감점/보류
    assert evaluated.is_estimated_price is True
    assert evaluated.is_attractive is False
    assert evaluated.attractiveness_score <= 55
    # 3. 전세 시세 미확인 처리 및 50%/60%/65% 참고 시나리오
    assert liq["jeonse_confirmed"] is False
    assert [sc["ratio_pct"] for sc in liq["jeonse_reference_scenarios"]] == [50, 60, 65]
    # 4. 기일경과 + 낙찰 -> 종료(복기) 모드
    assert liq["output_mode"] == "REVIEW"
    assert liq["is_review_mode"] is True

    # 최종 마크다운 리포트 통합 검증
    report = build_ai_discussion_text(evaluated, include_prompt=True, strategies="all", reference_date=ref_today)
    assert "1회 유찰 (2차 진행)" in report
    assert "0회 유찰" not in report
    assert ESTIMATED_PRICE_BANNER in report
    assert "전세 시세 미확인(수동 조회 필요)" in report
    assert "전세가율 50%" in report and "전세가율 60%" in report and "전세가율 65%" in report
    assert "종료(복기) 모드" in report
    assert "복기용 가정 시뮬레이션" in report
    assert "입찰 당일 필수 현금" not in report
    assert "적정 추천 입찰가" not in report
