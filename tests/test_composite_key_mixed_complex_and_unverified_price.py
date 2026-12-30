"""
AuctionRadar 경매 사건 매칭·시세 교차검증·대출 요건 판별 파이프라인 4대 버그 수정 검증 단위 테스트:
1. 2025타경1373 (수원동마을쌍용스윗닷홈):
   - (법원코드, 사건번호, 물건번호) 복합키 통일 및 병합 시 법원코드·법정동코드·주소 불일치 assertion 중단 + 에러 로그
   - 수원지방법원(000250) vs 인천지방법원(000240) 혼선 차단
   - 매각기일 경과(2026-12-09) 또는 매각/종결/취하/정지/기각 상태 사건의 활성 추천 목록 하드 필터링 제외
2. 2025타경13415 (동대문구 장안삼성쉐르빌 16층 1607호, 아파트+오피스텔 혼합단지):
   - 대법원 SSOT 전용면적(119.78㎡) 고정, 외부 매칭 ±5㎡ 초과(오피스텔 33.78㎡ 등) 및 유형 불일치 폐기
   - SSOT 119.78㎡ 기준 신생아 특례 디딤돌 대출(85㎡ 이하) '불가' 판정
   - 대형 평형(119.78㎡) 미납관리비 fallback이 고정 15만원이 아닌 면적 비례 산출 + 동절기 보수 할증(+35%) + '※ 면적 기준 추정치(실조회 필요)' 배지 표기
3. 2026타경179 (신당동 290-90 201호):
   - 디스코/국토부 실거래가 중 1곳 이상 실데이터 부재 시 '시세 미검증' 마킹, 매력도 감점/상한 제한, 선정 제외
   - 최상단 요약표/리포트에 '⚠️ 시세 검증 필요' 경고 플래그 표시
   - 감정가 단순 비율 추정 가짜 표본 행([2026-12-01] 감정가기준추정)을 실거래 표본 개수(최근 0건)에서 분리
"""
from __future__ import annotations

import logging
from datetime import date

import pytest

from app.analyzer import (
    MARKET_UNVERIFIED_STATUS,
    MARKET_VERIFICATION_WARNING,
    MGMT_FEE_ESTIMATE_BADGE,
    build_ai_discussion_text,
    build_bulk_ai_discussion_text,
    detect_estimated_price_sources,
    estimate_fallback_monthly_mgmt_fee,
    estimate_unpaid_mgmt_fee_accrual,
    evaluate_and_recommend,
    evaluate_funding_strategies,
    filter_active_recommended_properties,
    get_ssot_exclusive_area_m2,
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
from shared.auction_utils import (
    AuctionMergeIntegrityError,
    assert_auction_merge_integrity,
    is_mixed_complex_or_area_compatible,
    make_auction_composite_key,
)


def _make_case_1373_suwon_fixture(*, status: str = "매각", auction_date: str = "2026-12-09") -> AuctionProperty:
    """2025타경1373 (물건번호 1) — 수원지방법원(000250) 수원동마을쌍용스윗닷홈 실제 원천 픽스처"""
    return AuctionProperty(
        court_code="000250",
        case_no="2025타경1373",
        item_no=1,
        court_name="수원지방법원",
        property_type="아파트",
        address="경기도 용인시 수지구 상현동 865 수원동마을쌍용스윗닷홈 101동 802호",
        exclusive_area_m2=84.87,
        ssot_exclusive_area_m2=84.87,
        land_share_m2=45.2,
        appraisal_price=364_000_000,
        min_bid_price=254_800_000,
        bid_deposit=25_480_000,
        failed_count=1,
        auction_date=auction_date,
        status=status,
        has_tenant=False,
        occupant_type="소유자",
        occupancy_detail="소유자 세대 직접 점유 (임차인 없음)",
        has_rights_defect=False,
        base_right_info="2020-02-10 근저당권 말소기준권리 이후 전부 소멸 (인수권리 없음)",
        assumed_rights_amount=0,
        unpaid_mgmt_fee=450_000,
        unpaid_mgmt_months=2,
        unpaid_mgmt_note="관리사무소 확인 45만원 미납 (2개월분)",
        disco=DiscoData(
            nearby_sold_price_avg=380_000_000,
            recent_sold_case="2026-10 상현동 수원동마을쌍용스윗닷홈 (84.87㎡) 38,000만원 실거래",
            price_per_pyeong=14_800_000,
            distance_m=60,
            matched_area_m2=84.87,
            matched_property_type="아파트",
        ),
        molit=MolitData(
            dong_name="상현동",
            lawd_cd="41465",
            bjdong_cd="4146510400",
            total_tx_count=2,
            similar_area_avg_price=385_000_000,
            min_deal_price=378_000_000,
            max_deal_price=392_000_000,
            recent_trend="강보합 (최근 3개월 실거래 지지)",
            transactions=[
                MolitTransactionItem(
                    contract_date="2026-11-12",
                    building_name="수원동마을쌍용스윗닷홈",
                    exclusive_area_m2=84.87,
                    floor=9,
                    deal_amount=385_000_000,
                    property_type="아파트",
                )
            ],
        ),
        asil=AsilData(
            is_redev_zone=False,
            redev_zone_name="일반주거지역",
            redev_stage="비해당",
            asil_case_summary="수원지방법원 2025타경1373 아파트",
        ),
        bdsplanet=BdsPlanetData(
            approval_date="2002-08-20",
            built_year=2002,
            building_age_years=24,
            total_floors=20,
            household_count=510,
            structure_type="철근콘크리트조",
            age_condition_grade="구축",
        ),
        official_price=OfficialPriceData(
            official_price=255_000_000,
            reference_year=2026,
            rule_multiplier=1.26,
            jeonse_insurance_limit=321_300_000,
            can_zero_gap_invest=False,
        ),
        naver_land=NaverLandData(
            complex_or_area_name="수원동마을쌍용스윗닷홈",
            asking_sale_min=385_000_000,
            asking_sale_avg=395_000_000,
            asking_jeonse_avg=280_000_000,
            active_listing_count=4,
            jeonse_listing_count=2,
            jeonse_is_verified=True,
            matched_area_m2=84.87,
            verified_property_type="아파트",
            verification_source="네이버부동산 단지 확인",
        ),
    )


def _make_case_13415_mixed_complex_fixture() -> AuctionProperty:
    """2025타경13415 (물건번호 1) — 동대문구 장안삼성쉐르빌 16층 1607호 (아파트 119.78㎡ + 오피스텔 공존 혼합단지)"""
    return AuctionProperty(
        court_code="000213",
        case_no="2025타경13415",
        item_no=1,
        court_name="서울북부지방법원",
        property_type="아파트",
        address="서울특별시 동대문구 장안동 366-7 장안삼성쉐르빌 16층 1607호",
        exclusive_area_m2=119.78,
        ssot_exclusive_area_m2=119.78,
        land_share_m2=31.5,
        appraisal_price=820_000_000,
        min_bid_price=656_000_000,
        bid_deposit=65_600_000,
        failed_count=1,
        auction_date="2027-01-25",
        status="진행중",
        has_tenant=False,
        occupant_type="소유자",
        occupancy_detail="소유자 세대 직접 거주 (임차인 없음)",
        has_rights_defect=False,
        base_right_info="2021-03-05 근저당권 말소기준권리 이후 전부 소멸 (인수권리 없음)",
        assumed_rights_amount=0,
        # 현황조사서 미납관리비 실조회 값 없음(0원) → 면적 비례 fallback 검증 대상
        unpaid_mgmt_fee=0,
        unpaid_mgmt_months=0,
        unpaid_mgmt_note="현황조사서 미납관리비 실조회 미확인",
        # 오피스텔 33.78㎡가 잘못 매칭된 오염 시나리오
        disco=DiscoData(
            nearby_sold_price_avg=280_000_000,
            recent_sold_case="2026-10 장안삼성쉐르빌 오피스텔 (33.78㎡) 28,000만원 실거래",
            price_per_pyeong=27_400_000,
            distance_m=10,
            matched_area_m2=33.78,
            matched_property_type="오피스텔",
        ),
        molit=MolitData(
            dong_name="장안동",
            lawd_cd="11230",
            bjdong_cd="1123010600",
            total_tx_count=2,
            similar_area_avg_price=550_000_000,
            min_deal_price=275_000_000,
            max_deal_price=840_000_000,
            recent_trend="강보합",
            transactions=[
                # 오피스텔 33.78㎡ 오매칭 건 -> 폐기되어야 함
                MolitTransactionItem(
                    contract_date="2026-11-03",
                    building_name="장안삼성쉐르빌 오피스텔",
                    exclusive_area_m2=33.78,
                    floor=5,
                    deal_amount=275_000_000,
                    property_type="오피스텔",
                ),
                # 동일 단지 아파트 119.78㎡ 정상 매칭 건 -> 유지되어야 함
                MolitTransactionItem(
                    contract_date="2026-11-18",
                    building_name="장안삼성쉐르빌",
                    exclusive_area_m2=119.78,
                    floor=14,
                    deal_amount=840_000_000,
                    property_type="아파트",
                ),
            ],
        ),
        asil=AsilData(
            is_redev_zone=False,
            redev_zone_name="일반주거지역",
            redev_stage="비해당",
            asil_case_summary="장안삼성쉐르빌 주상복합 (아파트 254세대 + 오피스텔 96세대 혼합단지)",
        ),
        bdsplanet=BdsPlanetData(
            approval_date="2005-06-30",
            built_year=2005,
            building_age_years=21,
            total_floors=20,
            household_count=254,
            structure_type="철근콘크리트조",
            age_condition_grade="구축",
        ),
        official_price=OfficialPriceData(
            official_price=580_000_000,
            reference_year=2026,
            rule_multiplier=1.26,
            jeonse_insurance_limit=730_800_000,
            can_zero_gap_invest=False,
        ),
        # 네이버부동산에 오피스텔 33.78㎡ 호가가 잘못 매칭된 시나리오 -> 폐기되어야 함
        naver_land=NaverLandData(
            complex_or_area_name="장안삼성쉐르빌 오피스텔",
            asking_sale_min=285_000_000,
            asking_sale_avg=295_000_000,
            asking_jeonse_avg=220_000_000,
            active_listing_count=3,
            jeonse_listing_count=1,
            jeonse_is_verified=True,
            matched_area_m2=33.78,
            verified_property_type="오피스텔",
            verification_source="외부 매칭 오피스텔 평형",
        ),
    )


def _make_case_179_unverified_fixture() -> AuctionProperty:
    """2026타경179 (물건번호 1) — 서울 중구 신당동 290-90 201호 (디스코·국토부 API 미연동 추정치)"""
    return AuctionProperty(
        court_code="000210",
        case_no="2026타경179",
        item_no=1,
        court_name="서울중앙지방법원",
        property_type="다세대(빌라)",
        address="서울특별시 중구 신당동 290-90 201호",
        exclusive_area_m2=48.5,
        ssot_exclusive_area_m2=48.5,
        land_share_m2=24.0,
        appraisal_price=420_000_000,
        min_bid_price=336_000_000,
        bid_deposit=33_600_000,
        failed_count=1,
        auction_date="2027-02-18",
        status="진행중",
        has_tenant=False,
        occupant_type="소유자",
        occupancy_detail="소유자 직접 점유 (임차인 없음)",
        has_rights_defect=False,
        base_right_info="2021-01-15 근저당권 말소기준권리 이후 전부 소멸 (인수권리 없음)",
        assumed_rights_amount=0,
        unpaid_mgmt_fee=300_000,
        unpaid_mgmt_months=2,
        unpaid_mgmt_note="소액 미납",
        disco=DiscoData(
            nearby_sold_price_avg=407_400_000,
            recent_sold_case="신당동 감정가 기준 추정 (48.5㎡ · 디스코 실조회 미연동)",
            price_per_pyeong=27_700_000,
            distance_m=150,
        ),
        molit=MolitData(
            dong_name="신당동",
            lawd_cd="11140",
            bjdong_cd="1114016200",
            total_tx_count=1,  # 오염된 가짜 표본 카운트 입력
            similar_area_avg_price=407_400_000,
            min_deal_price=407_400_000,
            max_deal_price=407_400_000,
            recent_trend="실거래 API 미연동 (감정가 기준 추정치 · 국토부 공식 실거래가 확인 필요)",
            transactions=[
                MolitTransactionItem(
                    contract_date="2026-12-01",
                    building_name="신당동 감정가기준추정(실거래API미연동)",
                    exclusive_area_m2=48.5,
                    floor=1,
                    deal_amount=407_400_000,
                )
            ],
        ),
        asil=AsilData(
            is_redev_zone=True,
            redev_zone_name="신당동 모아타운 후보지",
            redev_stage="추진중",
            asil_case_summary="신당동 정비권역 인접",
        ),
        bdsplanet=BdsPlanetData(
            approval_date="2001-05-10",
            built_year=2001,
            building_age_years=25,
            total_floors=5,
            household_count=12,
            structure_type="철근콘크리트조",
            age_condition_grade="노후-재개발기대",
        ),
        official_price=OfficialPriceData(
            official_price=290_000_000,
            reference_year=2026,
            rule_multiplier=1.26,
            jeonse_insurance_limit=365_400_000,
            can_zero_gap_invest=True,
        ),
        naver_land=NaverLandData(
            complex_or_area_name="신당동 (다세대(빌라) 48.5㎡ 인근 참고)",
            asking_sale_min=0,
            asking_sale_avg=0,
            asking_jeonse_avg=0,
            active_listing_count=0,
            jeonse_listing_count=0,
            jeonse_is_verified=False,
            verified_property_type="다세대(빌라)",
            verification_source="소재지/건축물대장 확인",
        ),
    )


def test_1_case_1373_composite_key_blocks_court_mismatch_and_excludes_closed_from_recommendations(
    caplog, monkeypatch
):
    """[케이스 1: 2025타경1373]
    1) (법원코드, 사건번호, 물건번호) 복합키로 수원(000250)과 인천(000240)이 구분되고,
       법원코드·법정동코드·주소 불일치 병합 시도 시 AssertionError(AuctionMergeIntegrityError) 및 에러 로그 기록
    2) analyze_case_on_demand에서 수원지방법원 요청 시 인천지방법원 응답이 돌아오면 병합 중단
    3) 매각기일 경과(2026-12-09) 및 매각/종결/취하/정지/기각 사건은 활성 추천 목록('✅ 선정')에서 하드 필터링 제외
    """
    suwon_key = make_auction_composite_key("000250", "2025타경1373", 1, "수원지방법원")
    incheon_key = make_auction_composite_key("000240", "2025타경1373", 1, "인천지방법원")
    assert suwon_key == ("000250", "2025타경1373", 1)
    assert incheon_key == ("000240", "2025타경1373", 1)
    assert suwon_key != incheon_key

    # 병합 시 법원코드 불일치(수원 000250 vs 인천 000240) -> 병합 중단 + ERROR 로그
    with caplog.at_level(logging.ERROR):
        with pytest.raises(AuctionMergeIntegrityError):
            assert_auction_merge_integrity(
                base_court_code="000250",
                incoming_court_code="000240",
                base_court_name="수원지방법원",
                incoming_court_name="인천지방법원",
                base_lawd_cd="41465",
                incoming_lawd_cd="28185",
                base_address="경기도 용인시 수지구 상현동 865 수원동마을쌍용스윗닷홈",
                incoming_address="인천광역시 연수구 송도동 12-3 오피스텔",
                case_no="2025타경1373",
                item_no=1,
                context="test_1373_merge",
            )
    assert any("COMPOSITE_KEY_MERGE_ABORT" in rec.message for rec in caplog.records)

    # 동일 법원코드라 하더라도 법정동코드/주소 불일치 시에도 병합 중단
    with pytest.raises(AssertionError):
        assert_auction_merge_integrity(
            base_court_code="000250",
            incoming_court_code="000250",
            base_lawd_cd="41465",
            incoming_lawd_cd="41115",
            base_address="경기도 용인시 수지구 상현동 865",
            incoming_address="경기도 수원시 팔달구 인계동 100",
            case_no="2025타경1373",
            item_no=1,
        )

    # analyze_case_on_demand에서 수원지방법원 2025타경1373 조회 시 인천지방법원(000240) 응답이 오면 차단
    wrong_incheon_mock = {
        "court_code": "000240",
        "court_name": "인천지방법원",
        "case_no": "2025타경1373",
        "item_no": 1,
        "address": "인천광역시 연수구 송도동 100 송도오피스텔 42.5㎡",
        "dong_name": "송도동",
        "lawd_cd": "28185",
        "bjdong_cd": "2818510600",
        "property_type": "오피스텔",
        "exclusive_area_m2": 42.5,
        "appraisal_price": 940_000_000,
        "min_bid_price": 658_000_000,
        "failed_count": 1,
        "auction_date": "2027-01-20",
    }
    monkeypatch.setattr(
        collector_courtauction,
        "fetch_courtauction_item_detail",
        lambda **kwargs: wrong_incheon_mock,
    )
    with pytest.raises(AuctionMergeIntegrityError):
        collector_pipeline.analyze_case_on_demand(
            "2025타경1373",
            history=[],
            overrides={"court_code": "000250", "court_name": "수원지방법원", "item_no": 1},
        )

    # 매각기일 경과(2026-12-09 < 2026-12-25) 및 매각/종결/취하/정지/기각 상태 하드 필터링 제외 검증
    ref_today = date(2026, 12, 25)
    closed_cases = [
        evaluate_and_recommend(
            _make_case_1373_suwon_fixture(status=st, auction_date="2027-02-01"),
            history=[],
            reference_date=ref_today,
        )
        for st in ("매각", "종결", "취하", "정지", "기각")
    ]
    expired_case = evaluate_and_recommend(
        _make_case_1373_suwon_fixture(status="진행중", auction_date="2026-12-09"),
        history=[],
        reference_date=ref_today,
    )
    active_case = evaluate_and_recommend(
        _make_case_1373_suwon_fixture(status="진행중", auction_date="2027-02-10"),
        history=[],
        reference_date=ref_today,
    )

    for c in closed_cases + [expired_case]:
        assert c.is_attractive is False
    assert active_case.is_attractive is True

    recommended = filter_active_recommended_properties(
        closed_cases + [expired_case, active_case], reference_date=ref_today
    )
    assert len(recommended) == 1
    assert recommended[0].auction_date == "2027-02-10"


def test_2_case_13415_mixed_complex_ssot_area_blocks_officetel_override_and_newborn_loan():
    """[케이스 2: 2025타경13415 장안삼성쉐르빌 119.78㎡ 아파트+오피스텔 혼합단지]
    1) 대법원 SSOT 전용면적(119.78㎡)이 외부 오피스텔 매칭(33.78㎡)으로 절대 덮어씌워지지 않음
    2) ±5㎡ 초과 또는 물건종류 불일치(아파트 vs 오피스텔) 외부 매칭(디스코/국토부/네이버) 자동 폐기
    3) 신생아 특례 디딤돌 대출(전용 85㎡ 이하)이 SSOT 119.78㎡ 기준으로 정확히 '불가' 판별
    4) 전용 119.78㎡ 대형 평형의 미납관리비 fallback이 고정 15만원이 아닌 면적 비례 산출 +
       동절기 보수 할증(+35%) + '※ 면적 기준 추정치(실조회 필요)' 배지 표기
    """
    ref_today = date(2026, 12, 25)

    # 단위 헬퍼 검증: ±5㎡ 초과 & 혼합단지 유형 불일치
    ok_diff, reason_diff = is_mixed_complex_or_area_compatible(
        ssot_area_m2=119.78,
        ssot_property_type="아파트",
        candidate_area_m2=33.78,
        candidate_property_type="오피스텔",
        candidate_label="장안삼성쉐르빌 오피스텔",
    )
    assert ok_diff is False
    assert "불일치" in reason_diff

    ok_area_only, _ = is_mixed_complex_or_area_compatible(
        ssot_area_m2=119.78,
        ssot_property_type="아파트",
        candidate_area_m2=112.0,  # 차이 7.78㎡ > 5㎡
        candidate_property_type="아파트",
    )
    assert ok_area_only is False

    ok_match, _ = is_mixed_complex_or_area_compatible(
        ssot_area_m2=119.78,
        ssot_property_type="아파트",
        candidate_area_m2=119.5,  # 차이 0.28㎡ <= 5㎡
        candidate_property_type="아파트",
    )
    assert ok_match is True

    # Molit XML 파서에서 33.78㎡ 오피스텔은 버리고 119.78㎡ 아파트만 매칭하는지 검증
    mixed_xml = """
    <response><body><items>
      <item><법정동>장안동</법정동><아파트>장안삼성쉐르빌 오피스텔</아파트><전용면적>33.78</전용면적><층>5</층><거래금액>27,500</거래금액><년>2026</년><월>11</월><일>03</일></item>
      <item><법정동>장안동</법정동><아파트>장안삼성쉐르빌</아파트><전용면적>119.78</전용면적><층>14</층><거래금액>84,000</거래금액><년>2026</년><월>11</월><일>18</일></item>
    </items></body></response>
    """
    parsed_molit = collector_parsers.MolitScraper.parse_openapi_xml(
        xml_text=mixed_xml,
        dong_name="장안동",
        lawd_cd="11230",
        target_area_m2=119.78,
        target_property_type="아파트",
    )
    assert parsed_molit.total_tx_count == 1
    assert len(parsed_molit.transactions) == 1
    assert parsed_molit.transactions[0].exclusive_area_m2 == pytest.approx(119.78)
    assert parsed_molit.similar_area_avg_price == 840_000_000

    # 전체 파이프라인 평가 검증
    prop = _make_case_13415_mixed_complex_fixture()
    evaluated = evaluate_and_recommend(prop, history=[], reference_date=ref_today)

    # 1) SSOT 전용면적 119.78㎡ 불변 유지
    assert get_ssot_exclusive_area_m2(evaluated) == pytest.approx(119.78)
    assert evaluated.exclusive_area_m2 == pytest.approx(119.78)

    # 2) 오피스텔 33.78㎡ 오매칭(디스코·국토부 오피스텔·네이버) 폐기 & 아파트 119.78㎡ 실거래만 유지
    assert evaluated.disco.nearby_sold_price_avg == 0
    assert evaluated.naver_land.asking_sale_min == 0
    assert evaluated.molit.total_tx_count == 1
    assert evaluated.molit.similar_area_avg_price == 840_000_000
    assert len(evaluated.area_matching_warnings) >= 3
    # 디스코 매칭이 폐기되어 실데이터가 부족하므로 '시세 미검증' 마킹
    assert evaluated.market_price_status == MARKET_UNVERIFIED_STATUS

    # 3) 신생아 특례 디딤돌 대출: SSOT 119.78㎡ > 85㎡ → 반드시 '불가' 판정!
    liq = evaluate_funding_strategies(evaluated, strategies="all", reference_date=ref_today)
    nb = {s["id"]: s for s in liq["strategies"]}["newborn_special"]
    assert nb["eligible"] is False
    assert nb["max_financing"] == 0
    assert "119.78" in nb["eligibility_status"]
    assert "85㎡" in nb["eligibility_status"]

    # 4) 대형 평형(119.78㎡) 미납관리비 fallback: 고정 15만원이 아닌 면적 비례 + 동절기 보수 할증(+35%) + 추정 배지
    fee_small, _, _ = estimate_fallback_monthly_mgmt_fee(55.0)
    fee_mid, _, _ = estimate_fallback_monthly_mgmt_fee(84.0)
    fee_large, _, is_est = estimate_fallback_monthly_mgmt_fee(119.78)
    assert fee_small < fee_mid < fee_large
    assert fee_large >= 400_000  # 119.78㎡ 대형 평형은 15만원이 아닌 ~46만원 수준
    assert is_est is True

    # K-apt 평균값이 있으면 우선 적용되고 추정치 플래그 해제
    fee_kapt, src_kapt, is_est_kapt = estimate_fallback_monthly_mgmt_fee(119.78, kapt_monthly_avg_fee=420_000)
    assert fee_kapt == 420_000
    assert "K-apt" in src_kapt
    assert is_est_kapt is False

    mgmt = estimate_unpaid_mgmt_fee_accrual(
        unpaid_mgmt_fee=0,
        unpaid_mgmt_months=0,
        exclusive_area_m2=119.78,
        auction_date="2027-01-25",
        reference_date=ref_today,
    )
    assert mgmt["monthly_avg_fee"] == fee_large
    assert mgmt["is_area_estimated"] is True
    assert mgmt["estimate_badge"] == MGMT_FEE_ESTIMATE_BADGE
    assert mgmt["includes_winter"] is True
    assert mgmt["winter_surcharge_rate"] == pytest.approx(0.35)
    assert mgmt["liquidity_buffer_common_fee"] > mgmt["assumed_common_fee"] > 0

    report = build_ai_discussion_text(evaluated, include_prompt=True, strategies="all", reference_date=ref_today)
    assert MGMT_FEE_ESTIMATE_BADGE in report
    assert "119.78㎡" in report


def test_3_case_179_unverified_market_penalizes_score_removes_fake_tx_and_flags_warning():
    """[케이스 3: 2026타경179 신당동 290-90 201호]
    1) 디스코·국토부 실거래 API 미연동 시 '시세 미검증' 마킹, 매력도 94점/'✅ 선정' 차단(감점·상한<=55, is_attractive=False)
    2) 감정가 단순 추정 가짜 표본 행([2026-12-01] 감정가기준추정)을 실거래 표본 개수(total_tx_count=0, transactions=[])에서 분리
    3) 단건 리포트 및 최상단 비교 요약표에 '⚠️ 시세 검증 필요' 경고 플래그 표시
    """
    ref_today = date(2026, 12, 25)

    # MolitScraper.parse_openapi_xml 자체도 가짜 추정 행을 표본 개수(total_tx_count)에 포함하지 않는지 검증
    fake_xml = """
    <response><body><items>
      <item><법정동>신당동</법정동><아파트>신당동 감정가기준추정(실거래API미연동)</아파트><전용면적>48.5</전용면적><층>1</층><거래금액>40,740</거래금액><년>2026</년><월>12</월><일>01</일></item>
    </items></body></response>
    """
    parsed_fake = collector_parsers.MolitScraper.parse_openapi_xml(
        xml_text=fake_xml,
        dong_name="신당동",
        lawd_cd="11140",
        target_area_m2=48.5,
    )
    assert parsed_fake.total_tx_count == 0
    assert parsed_fake.transactions == []
    assert MARKET_UNVERIFIED_STATUS in parsed_fake.recent_trend

    # 2026타경179 전체 평가 검증
    prop_179 = _make_case_179_unverified_fixture()
    est_pre = detect_estimated_price_sources(prop_179)
    assert est_pre["is_estimated_price"] is True
    assert est_pre["market_price_status"] == MARKET_UNVERIFIED_STATUS
    assert est_pre["verification_warning_flag"] == MARKET_VERIFICATION_WARNING
    assert est_pre["real_molit_tx_count"] == 0

    evaluated = evaluate_and_recommend(prop_179, history=[], reference_date=ref_today)
    assert evaluated.is_estimated_price is True
    assert evaluated.market_price_status == MARKET_UNVERIFIED_STATUS
    assert evaluated.is_attractive is False  # '✅ 선정' 절대 금지
    assert evaluated.attractiveness_score <= 55  # 기존 94점 과대 산출 차단
    # 가짜 표본 행 분리 검증: 최근 1건이 아니라 0건!
    assert evaluated.molit.total_tx_count == 0
    assert evaluated.molit.transactions == []

    # 단건 리포트 검증
    report = build_ai_discussion_text(evaluated, include_prompt=True, strategies="all", reference_date=ref_today)
    assert MARKET_VERIFICATION_WARNING in report
    assert MARKET_UNVERIFIED_STATUS in report
    assert "최근 0건" in report
    assert "[2026-12-01] 신당동 감정가기준추정" not in report
    assert "✅ 선정" not in report

    # 최상단 요약 비교표(bulk)에도 '⚠️ 시세 검증 필요' 플래그 노출 검증
    bulk_report = build_bulk_ai_discussion_text(
        [evaluated],
        include_prompt=True,
        reference_date=ref_today,
        exclude_closed=True,
    )
    summary_table = bulk_report.split("\n---\n")[1] if "\n---\n" in bulk_report else bulk_report
    assert MARKET_VERIFICATION_WARNING in summary_table
    assert "2026타경179" in summary_table
