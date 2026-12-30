"""Tests for weekly report Honey Deals TOP 10 selection, formatting, ordering, and bot routing."""

from __future__ import annotations

from datetime import date
from unittest.mock import AsyncMock, patch

import pytest

from app.screener import select_honey_deals_top10
from app.telegram_notifier import (
    TelegramBotPoller,
    format_honey_deals_top10_message,
)
from app.weekly_job import run_weekly_report_notify
from shared.models import (
    AsilData,
    AuctionProperty,
    BdsPlanetData,
    DiscoData,
    MolitData,
    NaverLandData,
    OfficialPriceData,
)


def _make_apt(
    case_no: str,
    *,
    address: str = "서울특별시 중구 황학동 2545 롯데캐슬 베네치아 101동 2807호",
    complex_name: str = "롯데캐슬 베네치아",
    property_type: str = "아파트",
    area_m2: float = 84.92,
    households: int = 1870,
    appraisal_price: int = 1_250_000_000,
    min_bid_price: int = 1_000_000_000,
    failed_count: int = 1,
    auction_date: str = "2027-01-13",
    status: str = "유찰(차기진행)",
    has_tenant: bool = False,
    occupant_type: str = "소유자",
    has_rights_defect: bool = False,
    is_share_auction: bool = False,
    base_right_info: str = "말소기준권리 이후 전부 소멸",
    molit_avg: int = 1_350_000_000,
    molit_tx_count: int = 5,
    is_estimated_price: bool = False,
) -> AuctionProperty:
    return AuctionProperty(
        court_code="000210",
        case_no=case_no,
        item_no=1,
        court_name="서울중앙지방법원",
        property_type=property_type,
        address=address,
        exclusive_area_m2=area_m2,
        original_exclusive_area_m2=area_m2,
        appraisal_price=appraisal_price,
        min_bid_price=min_bid_price,
        failed_count=failed_count,
        auction_date=auction_date,
        status=status,
        has_tenant=has_tenant,
        occupant_type=occupant_type,
        occupancy_detail="소유자 거주" if not has_tenant else "임차인 점유",
        has_rights_defect=has_rights_defect,
        base_right_info=base_right_info,
        assumed_rights_amount=0,
        is_share_auction=is_share_auction,
        is_share_sale=is_share_auction,
        is_estimated_price=is_estimated_price,
        unpaid_mgmt_fee=0,
        disco=DiscoData(
            nearby_sold_price_avg=molit_avg,
            recent_sold_case="인근 실매각",
            price_per_pyeong=40_000_000,
        ),
        molit=MolitData(
            dong_name="황학동",
            lawd_cd="11140",
            total_tx_count=molit_tx_count,
            similar_area_avg_price=molit_avg,
            min_deal_price=int(molit_avg * 0.95),
            max_deal_price=int(molit_avg * 1.05),
            recent_trend="강보합",
            transactions=[],
        ),
        asil=AsilData(
            is_redev_zone=False,
            redev_zone_name="해당없음",
            redev_stage="해당없음",
            asil_case_summary="요약",
        ),
        bdsplanet=BdsPlanetData(
            approval_date="2010-01-01",
            built_year=2010,
            building_age_years=16,
            total_floors=30,
            household_count=households,
            age_condition_grade="준신축",
        ),
        official_price=OfficialPriceData(
            official_price=800_000_000,
            jeonse_insurance_limit=1_008_000_000,
            can_zero_gap_invest=True,
        ),
        naver_land=NaverLandData(
            complex_or_area_name=complex_name,
            asking_sale_min=molit_avg,
            asking_sale_avg=molit_avg,
            asking_jeonse_avg=700_000_000,
            active_listing_count=5,
        ),
        is_attractive=not has_tenant and not has_rights_defect,
        attractiveness_score=80 if not has_tenant else 45,
    )


def test_select_honey_deals_top10_filters_and_ranks_large_seoul_apts_first() -> None:
    ref_today = date(2026, 12, 30)
    props = [
        # 1) 최상위 후보: 서울 대단지(1870세대), 10억, 84㎡, 유찰1회, 실거래 13.5억
        _make_apt("2026타경58", households=1870, min_bid_price=1_000_000_000, failed_count=1),
        # 2) 차순위 후보: 서울 중형단지(581세대), 7.6억, 84㎡, 유찰1회
        _make_apt(
            "2026타경50835",
            address="서울특별시 서대문구 연희동 740 연희동성원아파트 104동 1004호",
            complex_name="연희성원",
            households=581,
            appraisal_price=952_000_000,
            min_bid_price=761_600_000,
            molit_avg=910_000_000,
            failed_count=1,
        ),
        # 3) 제외: 12억 초과
        _make_apt("2026타경50070", households=5678, appraisal_price=3_570_000_000, min_bid_price=2_856_000_000),
        # 4) 제외: 지분매각
        _make_apt("2026타경99001", is_share_auction=True),
        # 5) 제외: 권리하자 (유치권)
        _make_apt("2026타경99002", has_rights_defect=True, base_right_info="유치권 신고 있음"),
        # 6) 제외: 소형 면적 (<49㎡)
        _make_apt("2026타경99003", area_m2=28.5),
        # 7) 제외: 비아파트 (오피스텔)
        _make_apt("2026타경99004", property_type="오피스텔"),
        # 8) 제외: 경기권 (서울 필터)
        _make_apt("2026타경99005", address="경기도 성남시 분당구 정자동 100 파크뷰 101동 1001호"),
        # 9) 제외: 기일 경과
        _make_apt("2026타경99006", auction_date="2026-12-01"),
        # 10) 제외: 낙찰 종료
        _make_apt("2026타경99007", status="낙찰"),
    ]

    ranked = select_honey_deals_top10(props, limit=10, reference_date=ref_today)
    assert [r.prop.case_no for r in ranked] == ["2026타경58", "2026타경50835"]
    assert ranked[0].rank == 1
    assert ranked[1].rank == 2
    assert ranked[0].honey_score > ranked[1].honey_score

    msg = format_honey_deals_top10_message(ranked)
    assert "정기리포트 · 꿀매물 TOP 2" in msg
    assert "2026타경58" in msg
    assert "1,870세대" in msg
    assert len(msg) < 3950


@pytest.mark.asyncio
async def test_weekly_report_sends_honey_top10_at_the_very_end() -> None:
    call_order: list[str] = []
    sample_prop = _make_apt("2026타경58")

    async def _mock_report(*args, **kwargs):
        assert kwargs.get("include_honey_top10") is False
        call_order.append("send_telegram_report")
        return {"ok": True, "message_ids": [101, 102]}

    async def _mock_watchlist(*args, **kwargs):
        call_order.append("send_watchlist_new_items_alert")
        return {"ok": True, "message_id": 103}

    async def _mock_failed(*args, **kwargs):
        call_order.append("send_weekly_failed_searched_cases_alert")
        return {"ok": True, "failed_count": 0}

    async def _mock_large_apt(*args, **kwargs):
        call_order.append("send_large_apartment_auction_alert")
        return {"ok": True, "matched_count": 1}

    async def _mock_honey_top10(*args, **kwargs):
        call_order.append("send_honey_deals_top10_alert")
        return {"ok": True, "matched_count": 1, "cases": ["2026타경58"], "message_id": 105}

    with (
        patch("app.weekly_job.load_all_properties", return_value=[sample_prop]),
        patch(
            "app.weekly_job.screen_and_sync_watchlist_pool",
            return_value={
                "safe_count": 1,
                "new_count": 0,
                "updated_count": 1,
                "closed_count": 0,
                "new_items": [],
            },
        ),
        patch("app.weekly_job.load_winning_history", return_value=[]),
        patch("app.weekly_job.send_telegram_report", side_effect=_mock_report),
        patch("app.weekly_job.send_watchlist_new_items_alert", side_effect=_mock_watchlist),
        patch("app.weekly_job.send_weekly_failed_searched_cases_alert", side_effect=_mock_failed),
        patch("app.weekly_job.send_large_apartment_auction_alert", side_effect=_mock_large_apt),
        patch("app.weekly_job.send_honey_deals_top10_alert", side_effect=_mock_honey_top10),
    ):
        res = await run_weekly_report_notify(trigger_source="pytest_weekly")

    assert call_order == [
        "send_telegram_report",
        "send_weekly_failed_searched_cases_alert",
        "send_large_apartment_auction_alert",
        "send_honey_deals_top10_alert",
    ]
    assert res["honey_top10_alert"]["ok"] is True
    assert res["honey_top10_alert"]["matched_count"] == 1


def test_bot_poller_routes_top10_command_and_callback() -> None:
    poller = TelegramBotPoller()
    sample = _make_apt("2026타경58")
    with (
        patch("app.telegram_notifier.ensure_seeded"),
        patch("app.telegram_notifier.load_all_properties", return_value=[sample]),
        patch("app.telegram_notifier.load_property_coords_map", return_value={}),
        patch("app.telegram_notifier.resolve_location_intel_map", return_value={}),
    ):
        text_cmd, kb_cmd = poller.route_message_text("/top10")
        text_cb, kb_cb = poller.route_callback("menu:honey_top10")
    assert "꿀매물 TOP 1" in text_cmd
    assert "2026타경58" in text_cmd
    assert text_cmd == text_cb
    assert any(
        btn.get("callback_data") == "prop:2026타경58"
        for row in kb_cmd["inline_keyboard"]
        for btn in row
    )
    assert kb_cmd == kb_cb


def test_transit_and_school_scoring_boosts_station_chopuma_academy_complex() -> None:
    from shared.location_intel import LocationIntel

    ref_today = date(2026, 12, 30)
    # 동일 스펙 2개 아파트: A는 초역세권+S학군+초품아+대형학원가, B는 비역세권+C학군+학원적음
    apt_a = _make_apt(
        "2026타경10589",
        address="서울특별시 노원구 중계동 504-1 중계그린아파트 122동 1503호",
        complex_name="중계그린아파트",
        households=1000,
        appraisal_price=622_000_000,
        min_bid_price=497_600_000,
        failed_count=1,
    )
    apt_b = _make_apt(
        "2026타경50835",
        address="서울특별시 서대문구 연희동 740 연희동성원아파트 104동 1004호",
        complex_name="연희동성원아파트",
        households=1000,
        appraisal_price=622_000_000,
        min_bid_price=497_600_000,
        failed_count=1,
    )
    intel_map = {
        ("000210", "2026타경10589", 1): LocationIntel(
            station_name="중계역",
            station_lines=["7호선"],
            station_dist_m=280,
            station_walk_min=5,
            is_super_station_area=True,
            is_station_area=True,
            is_near_station_area=True,
            has_golden_line=True,
            nearest_elem_name="서울중원초등학교",
            nearest_elem_dist_m=310,
            is_chopuma=True,
            school_tier="S",
            school_tier_label="중계 은행사거리",
            academy_800m_count=115,
            source="kakao",
        ),
        ("000210", "2026타경50835", 1): LocationIntel(
            station_name="무악재역",
            station_lines=["3호선"],
            station_dist_m=1240,
            station_walk_min=19,
            is_super_station_area=False,
            is_station_area=False,
            is_near_station_area=False,
            has_golden_line=False,
            nearest_elem_name="서울연희초등학교",
            nearest_elem_dist_m=720,
            is_chopuma=False,
            school_tier="C",
            school_tier_label="일반학군",
            academy_800m_count=8,
            source="kakao",
        ),
    }

    ranked = select_honey_deals_top10(
        [apt_b, apt_a],
        limit=10,
        reference_date=ref_today,
        location_intel_map=intel_map,
    )
    assert [r.prop.case_no for r in ranked] == ["2026타경10589", "2026타경50835"]
    assert ranked[0].transit_score > ranked[1].transit_score
    assert ranked[0].school_score > ranked[1].school_score
    assert ranked[0].honey_score > ranked[1].honey_score

    msg = format_honey_deals_top10_message(ranked)
    assert "중계역 280m" in msg
    assert "S학군" in msg
    assert "초품아(중원초 310m)" in msg
    assert "학원115" in msg
    assert len(msg) < 3950
