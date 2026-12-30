"""1순위 공공데이터 OpenAPI 3종 연동 단위 테스트.

검증 범위:
1. 국토부 전월세 실거래가 3종 (MolitRentClient)
   - 순수 전세(monthlyRent==0) 필터링, 반전세/월세 및 해제(cdealType='O') 제외
   - 신규 vs 갱신 계약 구분 (jeonse_new_contract_avg)
   - SSOT 전용면적(±5㎡) 및 혼합단지(아파트 vs 오피스텔) 불일치 차단
   - 네이버 전세 표본 0건이어도 국토부 순수 전세 실거래가 있으면 실효 전세 레버리지 상한선(min[공시가×126%, 실거래 전세가]) 정상 산출
2. 국토부 건축물대장 표제부 (BuildingRegistryClient)
   - 지번 주소 → (본번 4자리, 부번 4자리, 대지구분코드) 파싱 (일반/부번/산)
   - violtYn='Y' / vltnBldYn='Y' 위반건축물 자동 감지
   - 위반건축물 감지 시 Hard Warning, 점수 감점/상한, 모든 정책대출·일반경락대출·HUG 126% 차단, SafePropertyScreener 제외, 리포트 반영
3. K-apt 공동주택 관리정보 (KaptClient)
   - 법정동 단지 목록 매칭, 기본/상세정보(세대수/난방방식/총주차/세대당주차) 파싱
   - 공용관리비 응답 → 세대별 월평균 공용관리비 산출 및 estimate_unpaid_mgmt_fee_accrual 면적 추정 대체(is_area_estimated=False)
4. 미승인 키(HTTP 403 SERVICE_KEY_IS_NOT_REGISTERED_ERROR) 우아한 폴백(Graceful Degradation) 검증
"""

from __future__ import annotations

from datetime import date
import json
from unittest.mock import MagicMock, patch

import pytest

from app.analyzer import (
    build_ai_discussion_text,
    build_hidden_risk_checklist,
    evaluate_funding_strategies,
    get_effective_jeonse_leverage_cap,
    is_jeonse_market_confirmed,
)
from app.screener import SafePropertyScreener
from collector.sources.pipeline import build_property_from_raw_dict, build_tracked_winning_history
from collector.sources.public_data import (
    BuildingRegistryClient,
    KaptClient,
    MolitRentClient,
)


def _base_raw_case(**overrides) -> dict:
    base = {
        "court_code": "000210",
        "case_no": "2026타경77001",
        "item_no": 1,
        "court_name": "서울중앙지방법원",
        "property_type": "아파트",
        "property_type_locked": True,
        "address": "서울특별시 강남구 일원동 679 목련타운 103동 902호",
        "exclusive_area_m2": 84.90,
        "ssot_exclusive_area_m2": 84.90,
        "land_share_m2": 39.2,
        "appraisal_price": 1_200_000_000,
        "min_bid_price": 960_000_000,
        "bid_deposit": 96_000_000,
        "failed_count": 1,
        "auction_date": "2027-02-15",
        "status": "진행중",
        "court_doc_html": (
            "<div class='court-doc'>"
            "<p>현황조사서: 채무자(소유자) 점유, 임차인 없음.</p>"
            "<p>매각물건명세서: 말소기준권리 이후 전부 소멸, 인수할 사항 없음.</p>"
            "</div>"
        ),
        "occupancy_detail": "소유자 직접 거주 중 (임차인 없음)",
        "base_right_info": "2021.05.10 근저당권 이후 전부 소멸 (인수권리 없음)",
        "assumed_rights_amount": 0,
        "unpaid_mgmt_note": "관리비 미납 내역 미확인",
        "disco_payload": {
            "nearby_sales": [
                {
                    "date": "2026-11",
                    "name": "목련타운 아파트 84㎡",
                    "area_m2": 84.90,
                    "property_type": "아파트",
                    "price": 1_260_000_000,
                    "distance_m": 60,
                }
            ]
        },
        "molit_xml": """
            <response><body><items>
                <item><umdNm>일원동</umdNm><aptNm>목련타운</aptNm><excluUseAr>84.90</excluUseAr><floor>9</floor><dealAmount>126,000</dealAmount><dealYear>2026</dealYear><dealMonth>11</dealMonth><dealDay>12</dealDay></item>
                <item><umdNm>일원동</umdNm><aptNm>목련타운</aptNm><excluUseAr>84.85</excluUseAr><floor>11</floor><dealAmount>128,000</dealAmount><dealYear>2026</dealYear><dealMonth>10</dealMonth><dealDay>25</dealDay></item>
            </items></body></response>
        """,
        "dong_name": "일원동",
        "lawd_cd": "11680",
        "bjdong_cd": "1168011400",
        "asil_html": "<div><span class='zone-name'>해당없음</span><span class='zone-stage'>일반주거지역</span></div>",
        "approval_date": "1993-07-15",
        "total_floors": 15,
        "household_count": 650,
        "official_price": 850_000_000,  # 공시가×126% = 10억 7,100만원
        "naver_complex": "목련타운",
        "naver_sales": [1_280_000_000, 1_310_000_000],
        "naver_jeonses": [],  # 네이버 전세 표본 0건으로 설정
    }
    base.update(overrides)
    return base


# ---------------------------------------------------------------------------
# 1. 국토부 전월세 실거래가 3종 (MolitRentClient)
# ---------------------------------------------------------------------------


def test_molit_rent_parser_filters_pure_jeonse_ssot_and_new_vs_renewal():
    rent_xml = """
    <response><body><items>
        <!-- 정상: 일원동 84.90㎡ 신규 순수 전세 7.8억 -->
        <item>
            <umdNm>일원동</umdNm><aptNm>목련타운</aptNm><excluUseAr>84.90</excluUseAr>
            <floor>10</floor><deposit>78,000</deposit><monthlyRent>0</monthlyRent>
            <contractType>신규</contractType><dealYear>2026</dealYear><dealMonth>11</dealMonth><dealDay>20</dealDay>
        </item>
        <!-- 정상: 일원동 84.70㎡ 신규 순수 전세 8.2억 -->
        <item>
            <umdNm>일원동</umdNm><aptNm>목련타운</aptNm><excluUseAr>84.70</excluUseAr>
            <floor>12</floor><deposit>82,000</deposit><monthlyRent>0</monthlyRent>
            <contractType>신규</contractType><dealYear>2026</dealYear><dealMonth>11</dealMonth><dealDay>05</dealDay>
        </item>
        <!-- 정상: 일원동 84.90㎡ 갱신 순수 전세 6.2억 (신규 평균에서는 제외되어야 함) -->
        <item>
            <umdNm>일원동</umdNm><aptNm>목련타운</aptNm><excluUseAr>84.90</excluUseAr>
            <floor>5</floor><deposit>62,000</deposit><monthlyRent>0</monthlyRent>
            <contractType>갱신</contractType><dealYear>2026</dealYear><dealMonth>10</dealMonth><dealDay>18</dealDay>
        </item>
        <!-- 제외: 반전세/월세 (monthlyRent=120) -->
        <item>
            <umdNm>일원동</umdNm><aptNm>목련타운</aptNm><excluUseAr>84.90</excluUseAr>
            <floor>7</floor><deposit>40,000</deposit><monthlyRent>120</monthlyRent>
            <contractType>신규</contractType><dealYear>2026</dealYear><dealMonth>11</dealMonth><dealDay>14</dealDay>
        </item>
        <!-- 제외: 면적 ±5㎡ 초과 (59.9㎡) -->
        <item>
            <umdNm>일원동</umdNm><aptNm>목련타운</aptNm><excluUseAr>59.90</excluUseAr>
            <floor>8</floor><deposit>55,000</deposit><monthlyRent>0</monthlyRent>
            <contractType>신규</contractType><dealYear>2026</dealYear><dealMonth>11</dealMonth><dealDay>11</dealDay>
        </item>
        <!-- 제외: 오피스텔 (혼합단지 유형 불일치) -->
        <item>
            <umdNm>일원동</umdNm><offiNm>일원오피스텔</offiNm><excluUseAr>84.50</excluUseAr>
            <floor>4</floor><deposit>50,000</deposit><monthlyRent>0</monthlyRent>
            <contractType>신규</contractType><dealYear>2026</dealYear><dealMonth>11</dealMonth><dealDay>10</dealDay>
        </item>
        <!-- 제외: 해제 거래 (cdealType='O') -->
        <item>
            <umdNm>일원동</umdNm><aptNm>목련타운</aptNm><excluUseAr>84.90</excluUseAr>
            <floor>3</floor><deposit>90,000</deposit><monthlyRent>0</monthlyRent>
            <cdealType>O</cdealType>
            <contractType>신규</contractType><dealYear>2026</dealYear><dealMonth>11</dealMonth><dealDay>02</dealDay>
        </item>
    </items></body></response>
    """
    parsed = MolitRentClient.parse_rent_xml(
        xml_text=rent_xml,
        dong_name="일원동",
        target_area_m2=84.90,
        target_property_type="아파트",
    )
    assert parsed["jeonse_tx_count"] == 3
    assert parsed["jeonse_min_deposit"] == 620_000_000
    assert parsed["jeonse_max_deposit"] == 820_000_000
    assert parsed["jeonse_new_contract_avg"] == 800_000_000  # (7.8억 + 8.2억) / 2
    assert len(parsed["jeonse_transactions"]) == 3


def test_molit_jeonse_feeds_effective_jeonse_cap_when_naver_jeonse_is_empty():
    history = build_tracked_winning_history()
    rent_xml = """
    <response><body><items>
        <item>
            <umdNm>일원동</umdNm><aptNm>목련타운</aptNm><excluUseAr>84.90</excluUseAr>
            <floor>10</floor><deposit>78,000</deposit><monthlyRent>0</monthlyRent>
            <contractType>신규</contractType><dealYear>2026</dealYear><dealMonth>11</dealMonth><dealDay>20</dealDay>
        </item>
        <item>
            <umdNm>일원동</umdNm><aptNm>목련타운</aptNm><excluUseAr>84.70</excluUseAr>
            <floor>12</floor><deposit>82,000</deposit><monthlyRent>0</monthlyRent>
            <contractType>신규</contractType><dealYear>2026</dealYear><dealMonth>11</dealMonth><dealDay>05</dealDay>
        </item>
    </items></body></response>
    """
    prop = build_property_from_raw_dict(_base_raw_case(molit_rent_xml=rent_xml), history)

    assert prop.molit.jeonse_tx_count == 2
    assert prop.molit.jeonse_new_contract_avg == 800_000_000
    assert is_jeonse_market_confirmed(prop) is True

    eff_cap, ins_limit, mkt_jeonse, note = get_effective_jeonse_leverage_cap(prop)
    # 공시가 8.5억 × 126% = 10.71억 > 실거래 전세 신규 평균 8.0억 → 실효 전세상한 8.0억 캡 적용
    assert ins_limit == 1_071_000_000
    assert mkt_jeonse == 800_000_000
    assert eff_cap == 800_000_000
    assert "국토부 순수 전세 실거래" in note

    funding = evaluate_funding_strategies(prop, strategies=["jeonse_126_leverage"], reference_date=date(2026, 12, 26))
    assert funding["jeonse_confirmed"] is True
    assert funding["strategies"][0]["max_financing"] == 800_000_000

    report = build_ai_discussion_text(prop, reference_date=date(2026, 12, 26))
    assert "국토부 순수 전세 실거래" in report
    assert "8억원" in report


# ---------------------------------------------------------------------------
# 2. 국토부 건축물대장 표제부 (BuildingRegistryClient — 위반건축물 감지)
# ---------------------------------------------------------------------------


def test_building_registry_jibun_parser_and_violation_detection():
    assert BuildingRegistryClient.parse_jibun_from_address("서울특별시 강남구 일원동 679 목련타운 103동 902호") == (
        "0679",
        "0000",
        "0",
    )
    assert BuildingRegistryClient.parse_jibun_from_address("서울특별시 강남구 일원동 679 호정빌라트 301호") == (
        "0679",
        "0000",
        "0",
    )
    assert BuildingRegistryClient.parse_jibun_from_address("서울특별시 마포구 공덕동 104동 1102호") == (
        "",
        "",
        "0",
    )
    assert BuildingRegistryClient.parse_jibun_from_address("서울특별시 중구 신당동 290-90 201호") == (
        "0290",
        "0090",
        "0",
    )
    assert BuildingRegistryClient.parse_jibun_from_address("경기도 양평군 서종면 문호리 산 12-3") == (
        "0012",
        "0003",
        "1",
    )

    sample_json = json.dumps(
        {
            "response": {
                "header": {"resultCode": "00", "resultMsg": "NORMAL SERVICE."},
                "body": {
                    "items": {
                        "item": [
                            {
                                "bldNm": "신당빌라",
                                "dongNm": "1동",
                                "violtYn": "Y",
                                "mainPurpsCdNm": "공동주택",
                                "etcPurps": "다세대주택(위반건축물)",
                                "strctCdNm": "철근콘크리트구조",
                                "useAprDay": "20160422",
                                "grndFlrCnt": 5,
                                "hhldCnt": 12,
                                "indrAutoUtcnt": 8,
                                "oudrAutoUtcnt": 2,
                            }
                        ]
                    }
                },
            }
        }
    )
    parsed = BuildingRegistryClient.parse_title_response(sample_json)
    assert parsed is not None
    assert parsed["building_registry_verified"] is True
    assert parsed["is_violation_building"] is True
    assert "violtYn=Y" in parsed["violation_building_note"]
    assert parsed["approval_date"] == "2016-04-22"
    assert parsed["total_floors"] == 5
    assert parsed["household_count"] == 12
    assert parsed["total_parking_count"] == 10


def test_violation_building_blocks_loans_hug_screener_and_adds_hard_warning():
    history = build_tracked_winning_history()
    bld_raw = json.dumps(
        {
            "response": {
                "header": {"resultCode": "00", "resultMsg": "NORMAL SERVICE."},
                "body": {
                    "items": {
                        "item": {
                            "bldNm": "목련타운",
                            "vltnBldYn": "Y",
                            "mainPurpsCdNm": "공동주택",
                            "strctCdNm": "철근콘크리트조",
                            "useAprDay": "19930715",
                            "grndFlrCnt": 15,
                            "hhldCnt": 650,
                        }
                    }
                },
            }
        }
    )
    prop = build_property_from_raw_dict(
        _base_raw_case(
            building_registry_raw=bld_raw,
            naver_jeonses=[780_000_000, 800_000_000],
        ),
        history,
    )

    assert prop.bdsplanet.building_registry_verified is True
    assert prop.bdsplanet.is_violation_building is True
    assert prop.is_attractive is False
    assert prop.attractiveness_score <= 35
    assert prop.official_price.jeonse_insurance_limit == 0
    assert prop.official_price.can_zero_gap_invest is False
    assert is_jeonse_market_confirmed(prop) is False
    assert any("위반건축물" in r for r in prop.rejection_reasons)

    # 대출·전세 전략 전면 차단 검증
    funding = evaluate_funding_strategies(
        prop,
        strategies=[
            "newborn_special",
            "first_time_buyer",
            "auction_balance_loan",
            "jeonse_126_leverage",
            "policy_mortgage",
        ],
        reference_date=date(2026, 12, 26),
    )
    assert funding["is_violation_building"] is True
    assert funding["loan_simulation_blocked"] is True
    assert funding["jeonse_126_simulation_blocked"] is True
    for strat in funding["strategies"]:
        assert strat["eligible"] is False
        assert strat["max_financing"] == 0
        assert "위반건축물" in strat["eligibility_status"]

    # 숨은 리스크 체크리스트 최상단 경고
    risks = build_hidden_risk_checklist(prop)
    assert "위반건축물" in risks[0]

    # SafePropertyScreener 하드 탈락 검증
    screener = SafePropertyScreener()
    res = screener.screen(prop, reference_date=date(2026, 12, 26))
    assert res.is_safe is False
    assert any("위반건축물" in r for r in res.rejection_reasons)

    # 리포트에 위반건축물 경고 및 HUG 차단 반영
    report = build_ai_discussion_text(prop, reference_date=date(2026, 12, 26))
    assert "위반건축물 등재 확인" in report
    assert "가입 불가 (건축물대장 위반건축물 등재)" in report


# ---------------------------------------------------------------------------
# 3. K-apt 공동주택 관리정보 (KaptClient — 세대수/난방/주차/공용관리비)
# ---------------------------------------------------------------------------


def test_kapt_parsers_and_official_mgmt_fee_replaces_area_fallback():
    list_xml = """
    <response><header><resultCode>00</resultCode></header>
    <body><items>
        <item><kaptCode>A13523001</kaptCode><kaptName>샘터마을아파트</kaptName><bjdCode>1168011400</bjdCode></item>
        <item><kaptCode>A13523002</kaptCode><kaptName>목련타운아파트</kaptName><bjdCode>1168011400</bjdCode></item>
    </items></body></response>
    """
    items = KaptClient.parse_complex_list_response(list_xml)
    matched = KaptClient.match_kapt_code(items, complex_name="목련타운", address="서울특별시 강남구 일원동 679 목련타운")
    assert matched is not None
    assert matched["kaptCode"] == "A13523002"

    basis_xml = """
    <response><header><resultCode>00</resultCode></header>
    <body><item>
        <kaptCode>A13523002</kaptCode>
        <kaptName>목련타운아파트</kaptName>
        <kaptdaCnt>650</kaptdaCnt>
        <codeHeatNm>지역난방</codeHeatNm>
        <kaptUsedate>19930715</kaptUsedate>
        <kaptMarea>65000.0</kaptMarea>
    </item></body></response>
    """
    detail_xml = """
    <response><header><resultCode>00</resultCode></header>
    <body><item>
        <kaptCode>A13523002</kaptCode>
        <kaptdPcnt>210</kaptdPcnt>
        <kaptdPcntu>570</kaptdPcntu>
    </item></body></response>
    """
    basis_parsed = KaptClient.parse_kapt_basis_response(basis_xml, detail_xml)
    assert basis_parsed is not None
    assert basis_parsed["household_count"] == 650
    assert basis_parsed["heating_type"] == "지역난방"
    assert basis_parsed["total_parking_count"] == 780
    assert basis_parsed["parking_per_household"] == 1.2

    # 단지 월 공용관리비 합계 2억 2,000만원 / 부과면적 65,000㎡ × 전용 84.9㎡ ≈ 287,354원 → 287,000원
    cost_json = json.dumps(
        {
            "response": {
                "header": {"resultCode": "00"},
                "body": {
                    "items": {
                        "item": {
                            "lbrCost": 90_000_000,
                            "clnCost": 35_000_000,
                            "guardCost": 45_000_000,
                            "elevCost": 15_000_000,
                            "repCost": 20_000_000,
                            "trustCost": 15_000_000,
                        }
                    }
                },
            }
        }
    )
    per_unit_fee = KaptClient.parse_kapt_common_cost_response(
        cost_json,
        exclusive_area_m2=84.9,
        household_count=650,
        total_area_m2=65000.0,
    )
    assert per_unit_fee == 287_000

    # 파이프라인 주입 시 K-apt 공식 관리비가 면적 기준 추정을 대체(is_area_estimated=False)
    basis_parsed["kapt_monthly_common_mgmt_fee"] = per_unit_fee
    history = build_tracked_winning_history()
    prop = build_property_from_raw_dict(_base_raw_case(kapt_info=basis_parsed), history)

    assert prop.bdsplanet.kapt_verified is True
    assert prop.bdsplanet.heating_type == "지역난방"
    assert prop.bdsplanet.parking_per_household == 1.2
    assert prop.bdsplanet.kapt_monthly_common_mgmt_fee == 287_000

    funding = evaluate_funding_strategies(prop, reference_date=date(2026, 12, 26))
    accrual = funding["unpaid_mgmt_accrual"]
    assert accrual["monthly_avg_fee"] == 287_000
    assert accrual["is_area_estimated"] is False
    assert "K-apt" in accrual["monthly_fee_source"]

    report = build_ai_discussion_text(prop, reference_date=date(2026, 12, 26))
    assert "K-apt 공동주택 공식 정보" in report
    assert "지역난방" in report
    assert "세대당 1.20대" in report
    assert "28만원" in report or "287" in report


# ---------------------------------------------------------------------------
# 4. 미승인 키(HTTP 403) 우아한 폴백(Graceful Degradation)
# ---------------------------------------------------------------------------


def test_public_data_clients_degrade_gracefully_on_http_403():
    mock_resp = MagicMock()
    mock_resp.status_code = 403
    mock_resp.text = "<OpenAPI_ServiceResponse><returnAuthMsg>SERVICE_KEY_IS_NOT_REGISTERED_ERROR</returnAuthMsg></OpenAPI_ServiceResponse>"

    mock_client = MagicMock()
    mock_client.__enter__.return_value = mock_client
    mock_client.__exit__.return_value = None
    mock_client.get.return_value = mock_resp

    with patch("collector.sources.public_data.httpx.Client", return_value=mock_client):
        xml_res = MolitRentClient.fetch_rent_xml(lawd_cd="11680", property_type="아파트", api_key="dummy_key")
        assert xml_res == "<response><body><items></items></body></response>"

        bld_res = BuildingRegistryClient.fetch_title_info(
            sigungu_cd="11680", bjdong_cd="1168011400", bun="0679", api_key="dummy_key"
        )
        assert bld_res is None

        kapt_res = KaptClient.fetch_complex_info(
            bjdong_cd="1168011400", complex_name="목련타운", api_key="dummy_key"
        )
        assert kapt_res is None
