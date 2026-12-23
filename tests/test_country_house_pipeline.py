import pytest
from app.models import CountryHouseAuction, compute_country_house_age_info
from app.scrapers.country_house_pipeline import (
    _extract_approval_date_from_texts,
    _extract_year_from_registry_no,
    classify_house_category,
    parse_building_text,
)
from app.database import _merge_country_house_preserving_enriched


def test_compute_country_house_age_info():
    assert compute_country_house_age_info(2023, reference_year=2026) == (3, "신축급 (3년차)")
    assert compute_country_house_age_info(2018, reference_year=2026) == (8, "준신축 (8년차)")
    assert compute_country_house_age_info(2013, reference_year=2026) == (13, "양호 (13년차)")
    assert compute_country_house_age_info(2005, reference_year=2026) == (21, "구축 (21년차)")
    assert compute_country_house_age_info(1995, reference_year=2026) == (31, "노후 (31년차)")
    assert compute_country_house_age_info(None, reference_year=2026) == (None, "연식미확인")


def test_parse_building_text():
    raw = "철근콘크리트구조 경사지붕(판넬) 2층 단독주택\n1층 주택 97.92㎡\n2층 주택 90.09㎡\n지1층 차고 49.2㎡"
    area, struct, roof, floors = parse_building_text(raw)
    assert area == pytest.approx(237.21, abs=0.01)
    assert struct == "철근콘크리트조"
    assert roof == "경사지붕"
    assert "지상 2층" in floors
    assert "지하 1층" in floors

    raw_single = "벽돌조 슬래브지붕 단층 주택\n105.12㎡"
    area2, struct2, roof2, floors2 = parse_building_text(raw_single)
    assert area2 == pytest.approx(105.12, abs=0.01)
    assert struct2 == "벽돌/조적조"
    assert roof2 == "슬래브지붕"
    assert floors2 == "단층(1층)"


def test_classify_house_category():
    assert classify_house_category(
        sido="경기도",
        sigungu="양평군",
        dong_myeon="서종면",
        jibun_address="경기도 양평군 서종면 수입리 168-7",
        usage_name="단독주택",
        land_area_m2=550.0,
        residential_land_m2=450.0,
        land_breakdown="대 450㎡, 도로 100㎡",
    ) == "전원주택"

    assert classify_house_category(
        sido="경기도",
        sigungu="용인시 기흥구",
        dong_myeon="동백동",
        jibun_address="경기도 용인시 기흥구 동백동 123 타운하우스",
        usage_name="단독주택",
        land_area_m2=200.0,
        residential_land_m2=200.0,
        land_breakdown="대 200㎡",
    ) == "타운하우스"

    assert classify_house_category(
        sido="서울특별시",
        sigungu="관악구",
        dong_myeon="봉천동",
        jibun_address="서울특별시 관악구 봉천동 66-195",
        usage_name="단독주택",
        land_area_m2=145.0,
        residential_land_m2=145.0,
        land_breakdown="대 145㎡",
    ) == "단독주택"

    assert classify_house_category(
        sido="서울특별시",
        sigungu="종로구",
        dong_myeon="평창동",
        jibun_address="서울특별시 종로구 평창동 100-1",
        usage_name="단독주택",
        land_area_m2=350.0,
        residential_land_m2=350.0,
        land_breakdown="대 350㎡",
    ) == "전원주택"


def test_extract_approval_date_and_registry_year():
    d, y = _extract_approval_date_from_texts(["철근콘크리트조 2층건으로서 2019.07.15 사용승인됨."])
    assert d == "2019-07-15"
    assert y == 2019

    d2, y2 = _extract_approval_date_from_texts(["사용승인일: 2015-03-02, 남향"])
    assert d2 == "2015-03-02"
    assert y2 == 2015

    reg_y = _extract_year_from_registry_no([[{"rletCarUnqNo": "13432009007678"}]])
    assert reg_y == 2009


def test_merge_preserves_enriched_and_manual():
    existing = CountryHouseAuction(
        court_code="B000214",
        case_no="2025타경1705",
        item_no=1,
        jibun_address="경기도 의정부시 녹양동 83-11",
        lat=37.759,
        lng=127.031,
        built_year=2018,
        built_year_source="수동입력",
        building_age_years=8,
        age_grade="준신축 (8년차)",
        detail_fetched=True,
        location_summary="주위는 전원주택 지대",
        user_memo="남향 마당 좋음",
        house_category="전원주택",
        thumbnail_file="B000214_1_1.jpg",
    )
    incoming = CountryHouseAuction(
        court_code="B000214",
        case_no="2025타경1705",
        item_no=1,
        jibun_address="경기도 의정부시 녹양동 83-11",
        min_bid_price=50_000_000,
        failed_count=6,
        detail_fetched=False,
        house_category="단독주택",
    )
    merged = _merge_country_house_preserving_enriched(existing, incoming)
    assert merged.min_bid_price == 50_000_000
    assert merged.failed_count == 6
    assert merged.lat == 37.759
    assert merged.lng == 127.031
    assert merged.built_year == 2018
    assert merged.built_year_source == "수동입력"
    assert merged.detail_fetched is True
    assert merged.user_memo == "남향 마당 좋음"
    assert merged.house_category == "전원주택"
    assert merged.thumbnail_file == "B000214_1_1.jpg"
