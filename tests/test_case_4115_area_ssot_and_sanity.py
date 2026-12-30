"""
회귀 테스트: 2025타경4115 (물건번호 1) 방배노블루체서리풀 101동 5층 504호
전용면적(28.31㎡)·대지권(12.09㎡) SSOT 파싱, 임의 폴백 차단(AREA_UNVERIFIED),
평당가 이상치 가드레일(AREA_SANITY_CHECK_FAILED), 국토부 실거래가 매칭 실패 진단 로그,
면적 의존 관리비/동절기 할증 추정 보류 및 리포트 상단 P0 경고 배너 검증.
"""

from __future__ import annotations

from datetime import date
import logging
from typing import Any, Dict

import pytest

from app.analyzer import (
    MGMT_FEE_UNVERIFIED_AREA_HOLD_MSG,
    build_ai_discussion_text,
    check_area_and_price_per_pyeong_sanity,
    estimate_unpaid_mgmt_fee_accrual,
    evaluate_and_recommend,
    evaluate_funding_strategies,
    validate_property_sanity,
)
from app.models import (
    AREA_STATUS_SANITY_FAILED,
    AREA_STATUS_UNVERIFIED,
    AREA_STATUS_VERIFIED,
    AsilData,
    AuctionProperty,
    BdsPlanetData,
    DiscoData,
    MolitData,
    NaverLandData,
    OfficialPriceData,
)
from collector.jobs.residential import _extract_area_from_row
from collector.sources import courtauction as collector_courtauction
from collector.sources import pipeline as collector_pipeline
from collector.sources.courtauction import parse_pgj15b_exclusive_area_and_land_share
from collector.sources.parsers import MolitScraper


# ---------------------------------------------------------------------------
# Fixture: 실제 대법원 PGJ15B 응답 구조 기반 2025타경4115 (물건번호 1) 샘플
# ---------------------------------------------------------------------------
@pytest.fixture
def case_4115_pgj15b_dma() -> Dict[str, Any]:
    """2025타경4115 (물건번호 1) 방배노블루체서리풀 101동 5층 504호 PGJ15B dma_result 픽스처."""
    return {
        "csBaseInfo": {
            "cortOfcNm": "서울중앙지방법원",
            "csNo": "20250130004115",
        },
        "dspslGdsDxdyInfo": {
            "dspslGdsSeq": 1,
            "aeeEvlAmt": 510_000_000,
            "fstPbancLwsDspslPrc": 326_400_000,
            "flbdNcnt": 2,
            "dspslDxdyYmd": "20270128",
            "dspslGdsRmk": "",
        },
        "gdsDspslObjctLst": [
            {
                "cortOfcCd": "B000210",
                "csNo": "20250130004115",
                "dspslGdsSeq": 1,
                "dspslObjctSeq": 1,
                "rletDvsDts": "전유",
                "pjbBuldList": "철근콘크리트구조 28.306㎡ ",
                "objctArDts": "철근콘크리트구조 28.306㎡ ",
                "aeeEvlAmt": 510_000_000,
                "sclDspslGdsLstUsgCd": "20110",
                "rprsAdongSdCd": "11",
                "rprsAdongSggCd": "650",
                "rprsAdongEmdCd": "101",
                "rprsAdongRiCd": "00",
                "adongSdNm": "서울특별시",
                "adongSggNm": "서초구",
                "adongEmdNm": "방배동",
                "rprsLtnoAddr": "426-1",
                "bldNm": "방배노블루체서리풀",
                "bldDtlDts": "101동 5층504호",
                "userPrintSt": "서울특별시 서초구 방배동 426-1 방배노블루체서리풀 101동 5층504호",
            }
        ],
        "bldSdtrDtlLstAll": [
            [
                {
                    "rletDvsDts": "1동",
                    "bldSdtrDtlDts": (
                        "철근콘크리트구조 (철근)콘크리트지붕 12층 \n"
                        "오피스텔(주거용) 및 도시형생활주택(단지형다세대) 및 제1종근린생활시설\n"
                        "1층 269.785㎡\n2층 149.49㎡\n5층 149.49㎡\n12층 110.23㎡"
                    ),
                },
                {
                    "rletDvsDts": "전유",
                    "bldSdtrDtlDts": "철근콘크리트구조 28.306㎡ ",
                },
            ]
        ],
        "rgltLandLstAll": [
            [
                {
                    "rletDvsDts": "전유",
                    "landArDts": "923.3㎡",
                    "landLdcgDts": "대",
                    "rgltRateDnmnVal": "923.3",
                    "rgltRateNmrtVal": "12.0913",
                    "rletIndctDts": "서울특별시 서초구 방배동 426-1",
                }
            ]
        ],
    }


@pytest.fixture
def bangbae_officetel_molit_xml() -> str:
    """방배동 오피스텔 실거래 6건 샘플 XML (전용 24.50~33.10㎡ 분포)."""
    return """
    <response>
      <body>
        <items>
          <item><법정동>방배동</법정동><단지>방배노블루체서리풀</단지><물건종류>오피스텔</물건종류><전용면적>28.31</전용면적><층>6</층><거래금액>49,500</거래금액><년>2026</년><월>11</월><일>12</일></item>
          <item><법정동>방배동</법정동><단지>방배노블루체서리풀</단지><물건종류>오피스텔</물건종류><전용면적>28.31</전용면적><층>4</층><거래금액>48,800</거래금액><년>2026</년><월>10</월><일>20</일></item>
          <item><법정동>방배동</법정동><단지>방배서리풀오피스텔</단지><물건종류>오피스텔</물건종류><전용면적>29.15</전용면적><층>7</층><거래금액>51,000</거래금액><년>2026</년><월>11</월><일>05</일></item>
          <item><법정동>방배동</법정동><단지>방배이수역오피스텔</단지><물건종류>오피스텔</물건종류><전용면적>29.40</전용면적><층>8</층><거래금액>52,000</거래금액><년>2026</년><월>10</월><일>09</일></item>
          <item><법정동>방배동</법정동><단지>방배스퀘어오피스텔</단지><물건종류>오피스텔</물건종류><전용면적>24.50</전용면적><층>3</층><거래금액>42,000</거래금액><년>2026</년><월>11</월><일>18</일></item>
          <item><법정동>방배동</법정동><단지>방배센트럴오피스텔</단지><물건종류>오피스텔</물건종류><전용면적>33.10</전용면적><층>9</층><거래금액>56,000</거래금액><년>2026</년><월>10</월><일>28</일></item>
        </items>
      </body>
    </response>
    """.strip()


def _make_case_4115_property(
    exclusive_area_m2: float,
    land_share_m2: float,
    molit_data: MolitData | None = None,
    appraisal_price: int = 510_000_000,
    min_bid_price: int = 326_400_000,
    auction_date: str = "2027-01-28",
) -> AuctionProperty:
    return AuctionProperty(
        court_code="000210",
        case_no="2025타경4115",
        item_no=1,
        court_name="서울중앙지방법원",
        property_type="오피스텔",
        address="서울특별시 서초구 방배동 426-1 방배노블루체서리풀 101동 5층 504호",
        exclusive_area_m2=exclusive_area_m2,
        ssot_exclusive_area_m2=exclusive_area_m2,
        original_exclusive_area_m2=exclusive_area_m2,
        land_share_m2=land_share_m2,
        appraisal_price=appraisal_price,
        min_bid_price=min_bid_price,
        bid_deposit=int(round(min_bid_price * 0.1, -4)),
        failed_count=2,
        auction_date=auction_date,
        status="진행중",
        has_tenant=False,
        occupant_type="소유자",
        occupancy_detail="소유자 점유(임차인 없음)",
        has_rights_defect=False,
        base_right_info="말소기준권리 이후 권리 소멸",
        assumed_rights_amount=0,
        unpaid_mgmt_fee=0,
        unpaid_mgmt_months=0,
        unpaid_mgmt_note="미납 관리비 총 0만원",
        disco=DiscoData(
            nearby_sold_price_avg=494_700_000,
            recent_sold_case=f"방배동 감정가 기준 추정 ({exclusive_area_m2}㎡ · 디스코 실조회 미연동)",
            price_per_pyeong=(
                int(494_700_000 / (exclusive_area_m2 / 3.3058))
                if exclusive_area_m2 > 0
                else 0
            ),
            distance_m=150,
        ),
        molit=molit_data
        or MolitData(
            dong_name="방배동",
            lawd_cd="11650",
            bjdong_cd="1165010100",
            total_tx_count=0,
            similar_area_avg_price=0,
            min_deal_price=0,
            max_deal_price=0,
            recent_trend="시세 미검증",
            transactions=[],
        ),
        asil=AsilData(
            is_redev_zone=False,
            redev_zone_name="해당없음 (방배동 일반주거권역)",
            redev_stage="일반주거지역",
            asil_case_summary="대법원 공식 물건상세(PGJ15B) 수집 완료",
        ),
        bdsplanet=BdsPlanetData(
            approval_date="2020-06-15",
            built_year=2020,
            building_age_years=6,
            total_floors=12,
            household_count=0,
            structure_type="철근콘크리트조",
            age_condition_grade="신축급",
        ),
        official_price=OfficialPriceData(
            official_price=350_000_000,
            jeonse_insurance_limit=441_000_000,
            can_zero_gap_invest=False,
        ),
        naver_land=NaverLandData(
            complex_or_area_name="방배노블루체서리풀",
            asking_sale_min=0,
            asking_sale_avg=0,
            asking_jeonse_avg=0,
            active_listing_count=0,
            jeonse_listing_count=0,
            jeonse_is_verified=False,
            verified_property_type="오피스텔",
            verification_source="대법원 법원경매정보 공식 용도코드",
        ),
    )


# ---------------------------------------------------------------------------
# 1. PGJ15B 전용면적(28.31㎡)·대지권(12.09㎡) 정확 파싱 및 306.0/137.7 재발 방지
# ---------------------------------------------------------------------------
def test_1_pgj15b_parses_case_4115_exact_area_and_land_share(case_4115_pgj15b_dma):
    parsed = parse_pgj15b_exclusive_area_and_land_share(case_4115_pgj15b_dma)

    assert parsed["exclusive_area_m2"] == pytest.approx(28.31, abs=0.01)
    assert parsed["land_share_m2"] == pytest.approx(12.09, abs=0.01)
    assert parsed["area_verification_status"] == AREA_STATUS_VERIFIED
    assert parsed["land_share_unverified"] is False

    # objctArDts가 비어 있더라도 bldSdtrDtlLstAll의 '전유' 행에서 28.31㎡ 추출 ('1동' 269.785㎡ 혼입 금지)
    dma_only_bld = {
        "gdsDspslObjctLst": [{"rletDvsDts": "전유", "objctArDts": "", "pjbBuldList": ""}],
        "bldSdtrDtlLstAll": case_4115_pgj15b_dma["bldSdtrDtlLstAll"],
        "rgltLandLstAll": case_4115_pgj15b_dma["rgltLandLstAll"],
    }
    parsed_bld = parse_pgj15b_exclusive_area_and_land_share(dma_only_bld)
    assert parsed_bld["exclusive_area_m2"] == pytest.approx(28.31, abs=0.01)
    assert parsed_bld["land_share_m2"] == pytest.approx(12.09, abs=0.01)


def test_2_missing_area_and_land_share_never_fallback_and_mark_unverified(monkeypatch):
    # PGJ15B에 면적·대지권이 모두 누락된 경우: 임의 폴백(59㎡, ×0.45) 금지 -> 0.0 & AREA_UNVERIFIED
    empty_dma = {
        "gdsDspslObjctLst": [{"rletDvsDts": "전유", "objctArDts": "", "pjbBuldList": ""}],
        "bldSdtrDtlLstAll": [
            [{"rletDvsDts": "1동", "bldSdtrDtlDts": "1층 269.785㎡ 2층 149.49㎡"}]
        ],
        "rgltLandLstAll": [],
    }
    parsed = parse_pgj15b_exclusive_area_and_land_share(empty_dma)
    assert parsed["exclusive_area_m2"] == 0.0
    assert parsed["land_share_m2"] == 0.0
    assert parsed["area_verification_status"] == AREA_STATUS_UNVERIFIED
    assert parsed["land_share_unverified"] is True

    # 주거용 목록 행 파서도 누락 시 84.0/45.0 폴백 금지 -> 0.0 반환
    assert _extract_area_from_row({"dspslUsgNm": "아파트", "convAddr": "", "areaList": ""}) == 0.0
    assert _extract_area_from_row({"dspslUsgNm": "오피스텔", "convAddr": "철근콘크리트구조 28.306㎡"}) == pytest.approx(28.31, abs=0.01)

    # 파이프라인(analyze_case_on_demand)에서도 면적 누락 시 59.0㎡ / ×0.45 폴백 금지 및 AREA_UNVERIFIED 마킹
    official_missing = {
        "court_code": "000210",
        "court_name": "서울중앙지방법원",
        "case_no": "2025타경4115",
        "item_no": 1,
        "address": "서울특별시 서초구 방배동 426-1 방배노블루체서리풀 101동 5층 504호",
        "complex_name": "방배노블루체서리풀",
        "dong_name": "방배동",
        "lawd_cd": "11650",
        "bjdong_cd": "1165010100",
        "property_type": "오피스텔",
        "exclusive_area_m2": 0.0,
        "land_share_m2": 0.0,
        "appraisal_price": 510_000_000,
        "min_bid_price": 326_400_000,
        "failed_count": 2,
        "auction_date": "2027-01-28",
        "approval_date": "2020-06-15",
        "total_floors": 12,
        "remarks": "",
    }
    monkeypatch.setattr(
        collector_courtauction,
        "fetch_courtauction_item_detail",
        lambda **kwargs: official_missing,
    )
    monkeypatch.setattr(collector_pipeline.settings, "NAVER_SEARCH_BASE_URL", "")
    monkeypatch.setattr(
        collector_pipeline.MolitScraper,
        "fetch_openapi_xml",
        staticmethod(lambda *args, **kwargs: "<response><body><items></items></body></response>"),
    )
    monkeypatch.setattr(
        collector_pipeline.MolitRentClient,
        "fetch_rent_xml",
        classmethod(lambda cls, *args, **kwargs: ""),
    )
    monkeypatch.setattr(
        collector_pipeline.BuildingRegistryClient,
        "fetch_title_info",
        classmethod(lambda cls, *args, **kwargs: None),
    )
    built = collector_pipeline.analyze_case_on_demand("2025타경4115", history=[], overrides={"item_no": 1})
    assert built.exclusive_area_m2 == 0.0
    assert built.land_share_m2 == 0.0
    assert built.area_verification_status == AREA_STATUS_UNVERIFIED
    assert built.sanity_check_passed is False
    assert built.recommendation is None
    assert built.unpaid_mgmt_note == MGMT_FEE_UNVERIFIED_AREA_HOLD_MSG


# ---------------------------------------------------------------------------
# 3. 306.0㎡ 의도적 주입 시 AREA_SANITY_CHECK_FAILED 트리거 + 관리비·시세·입찰가 보류 + P0 배너
# ---------------------------------------------------------------------------
def test_3_injected_306m2_triggers_area_sanity_failed_and_suspends_all_estimates(
    bangbae_officetel_molit_xml, caplog
):
    ref_winter = date(2026, 12, 26)

    # 3-A) 국토부 실거래가 매칭 실패 진단 로그 검증 (ssot_area=306.0㎡ vs 동네 후보 24.50~33.10㎡)
    with caplog.at_level(logging.WARNING):
        molit_bad = MolitScraper.parse_openapi_xml(
            xml_text=bangbae_officetel_molit_xml,
            dong_name="방배동",
            lawd_cd="11650",
            target_area_m2=306.0,
            bjdong_cd="1165010100",
            target_property_type="오피스텔",
        )

    assert molit_bad.total_tx_count == 0
    assert molit_bad.candidate_total_count == 6
    assert molit_bad.candidate_area_min == pytest.approx(24.50, abs=0.01)
    assert molit_bad.candidate_area_max == pytest.approx(33.10, abs=0.01)
    assert any("28㎡대(2건)" in d for d in molit_bad.candidate_area_distribution)
    assert any("29㎡대(2건)" in d for d in molit_bad.candidate_area_distribution)
    assert "306.00㎡" in molit_bad.mismatch_diagnostic
    assert "24.50~33.10㎡" in molit_bad.mismatch_diagnostic
    assert any("MOLIT_AREA_MISMATCH" in rec.message for rec in caplog.records)

    # 3-B) 평당가 Sanity Check 직접 검증 (서울 오피스텔 5.1억 / 92.6평 ≈ 551만원/평 < 1,000만원/평)
    chk = check_area_and_price_per_pyeong_sanity(
        address="서울특별시 서초구 방배동 426-1 방배노블루체서리풀 101동 5층 504호",
        property_type="오피스텔",
        exclusive_area_m2=306.0,
        appraisal_price=510_000_000,
    )
    assert chk["passed"] is False
    assert chk["status"] == AREA_STATUS_SANITY_FAILED
    assert "1,000만원/평" in chk["warning"]

    ok_sanity, sanity_warns = validate_property_sanity(
        address="서울특별시 서초구 방배동 426-1 방배노블루체서리풀 101동 5층 504호",
        property_type="오피스텔",
        exclusive_area_m2=306.0,
        appraisal_price=510_000_000,
        min_bid_price=326_400_000,
        failed_count=2,
    )
    assert ok_sanity is False
    assert any(AREA_STATUS_SANITY_FAILED in w for w in sanity_warns)

    # 3-C) 전체 평가 파이프라인: 시세·관리비·입찰가 자동 계산 전면 보류 확인
    prop_bad = _make_case_4115_property(
        exclusive_area_m2=306.0,
        land_share_m2=0.0,
        molit_data=molit_bad,
    )
    evaluated = evaluate_and_recommend(prop_bad, history=[], reference_date=ref_winter)

    assert evaluated.area_verification_status == AREA_STATUS_SANITY_FAILED
    assert evaluated.sanity_check_passed is False
    assert evaluated.is_attractive is False
    assert evaluated.attractiveness_score == 0
    assert evaluated.recommendation is None
    assert evaluated.disco.nearby_sold_price_avg == 0
    assert evaluated.disco.price_per_pyeong == 0
    assert evaluated.molit.similar_area_avg_price == 0
    assert evaluated.unpaid_mgmt_note == MGMT_FEE_UNVERIFIED_AREA_HOLD_MSG
    assert "눈덩이" not in evaluated.unpaid_mgmt_note
    assert AREA_STATUS_SANITY_FAILED in evaluated.rejection_reasons[0]

    # 3-D) 면적 의존 관리비·동절기 할증(+35%)·공용부분 누적 추산 전면 차단 검증
    mgmt = estimate_unpaid_mgmt_fee_accrual(
        unpaid_mgmt_fee=0,
        unpaid_mgmt_months=0,
        exclusive_area_m2=306.0,
        auction_date="2027-01-28",
        reference_date=ref_winter,
        area_verification_status=AREA_STATUS_SANITY_FAILED,
    )
    assert mgmt["is_area_suspended"] is True
    assert mgmt["monthly_avg_fee"] == 0
    assert mgmt["additional_accrual_max"] == 0
    assert mgmt["includes_winter"] is False
    assert mgmt["winter_surcharge_estimate"] == 0
    assert mgmt["assumed_common_fee"] == 0
    assert mgmt["liquidity_buffer_common_fee"] == 0
    assert mgmt["summary_note"] == MGMT_FEE_UNVERIFIED_AREA_HOLD_MSG

    # 자금 전략 시뮬레이션도 차단 확인
    liq = evaluate_funding_strategies(evaluated, strategies="all", reference_date=ref_winter)
    assert liq["is_area_blocked"] is True
    assert liq["simulation_blocked"] is True
    assert liq["unpaid_mgmt_accrual"]["is_area_suspended"] is True
    assert all(not s["eligible"] and s["max_financing"] == 0 for s in liq["strategies"])

    # 3-E) 리포트 최상단 P0 경고 배너 + 관리비 보류 문구 + 실거래 면적 미스매치 진단 출력 검증
    report = build_ai_discussion_text(evaluated, include_prompt=True, strategies="all", reference_date=ref_winter)
    first_non_empty_line = next(ln for ln in report.splitlines() if ln.strip())
    assert "P0 최우선 경고" in first_non_empty_line
    assert AREA_STATUS_SANITY_FAILED in first_non_empty_line
    assert MGMT_FEE_UNVERIFIED_AREA_HOLD_MSG in report
    assert "동절기(11~3월) 난방비 할증 안내" not in report
    assert "116만원" not in report
    assert "실거래 매칭 실패 진단" in report
    assert "24.50~33.10㎡" in report


# ---------------------------------------------------------------------------
# 4. 정상 파싱(28.31㎡ / 대지권 12.09㎡) 시 실거래 매칭 성공 및 정상 평가 통과 검증
# ---------------------------------------------------------------------------
def test_4_verified_case_4115_area_28_31_matches_molit_and_passes_sanity(
    case_4115_pgj15b_dma, bangbae_officetel_molit_xml
):
    parsed = parse_pgj15b_exclusive_area_and_land_share(case_4115_pgj15b_dma)
    molit_ok = MolitScraper.parse_openapi_xml(
        xml_text=bangbae_officetel_molit_xml,
        dong_name="방배동",
        lawd_cd="11650",
        target_area_m2=parsed["exclusive_area_m2"],
        bjdong_cd="1165010100",
        target_property_type="오피스텔",
    )
    assert molit_ok.total_tx_count == 6
    assert molit_ok.similar_area_avg_price > 450_000_000
    assert molit_ok.mismatch_diagnostic == ""

    prop_ok = _make_case_4115_property(
        exclusive_area_m2=parsed["exclusive_area_m2"],
        land_share_m2=parsed["land_share_m2"],
        molit_data=molit_ok,
    )
    evaluated = evaluate_and_recommend(prop_ok, history=[], reference_date=date(2026, 12, 26))
    assert evaluated.area_verification_status == AREA_STATUS_VERIFIED
    assert evaluated.sanity_check_passed is True
    assert evaluated.exclusive_area_m2 == pytest.approx(28.31, abs=0.01)
    assert evaluated.land_share_m2 == pytest.approx(12.09, abs=0.01)
    assert evaluated.recommendation is not None
    assert evaluated.recommendation.optimal_bid > 0
