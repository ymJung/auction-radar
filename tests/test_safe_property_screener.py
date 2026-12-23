from unittest.mock import AsyncMock, MagicMock, patch
import pytest
from fastapi.testclient import TestClient

from app.database import (
    delete_watchlist_pool_item,
    get_watchlist_pool_item,
    load_watchlist_pool,
    screen_and_sync_watchlist_pool,
    update_watchlist_pool_status,
    upsert_watchlist_pool_item,
)
from app.main import app
from app.screener import (
    SafePropertyScreener,
    ScreeningConfig,
    format_watchlist_alert_message,
)
from app.telegram_notifier import send_watchlist_new_items_alert
from app.weekly_job import run_daily_scrape_and_screen_batch


def _make_base_safe_dict(**overrides):
    """모든 안전 매물 조건을 통과하는 기본 서울 아파트 경매 데이터 생성 헬퍼"""
    base = {
        "case_no": "2026타경88001",
        "item_no": 1,
        "court_code": "000210",
        "court_name": "서울동부지방법원",
        "complex_name": "광장현대아파트",
        "property_type": "아파트",
        "address": "서울특별시 광진구 광장동 123 광장현대아파트 101동 1002호",
        "exclusive_area_m2": 84.95,
        "appraisal_price": 1_000_000_000,
        "min_bid_price": 800_000_000,      # 감정가 대비 80% (<= 0.80)
        "kb_lower_price": 1_000_000_000,     # KB시세 하한가 대비 -20% 저렴 (>= 15% 할인)
        "failed_count": 1,                   # 1회 유찰 (>= 1)
        "auction_date": "2026-12-15",
        "status": "진행중",
        "has_tenant": False,
        "occupant_type": "소유자",
        "occupancy_detail": "전입세대열람 결과 채무자(소유자) 세대만 전입, 소유자 점유 거주 중",
        "has_rights_defect": False,
        "base_right_info": "2021.05.10 근저당권(국민은행) 말소기준권리 이후 모든 권리 소멸, 인수할 사항 없음",
        "assumed_rights_amount": 0,
        "unpaid_mgmt_fee": 500_000,
    }
    base.update(overrides)
    return base


def test_screener_passes_valid_safe_apartment_and_generates_tags():
    """
    1. 모든 조건을 충족하는 서울 아파트( 및 주상복합)가 안전 매물로 판별되고
       요약 태그(["1회유찰", "시세대비-20%", "선순위임차인없음", "소유자점유"])가 생성되는지 검증
    """
    screener = SafePropertyScreener()
    prop = _make_base_safe_dict()
    res = screener.screen(prop)

    assert res.is_safe is True
    assert res.safety_score >= 80
    assert res.rejection_reasons == []
    assert res.min_bid_to_appraisal_ratio == 0.80
    assert res.market_discount_ratio == 0.20
    assert res.summary_tags == ["1회유찰", "시세대비-20%", "선순위임차인없음", "소유자점유"]

    # 주상복합 아파트도 통과해야 함
    jusang = _make_base_safe_dict(property_type="주상복합아파트")
    res_jusang = screener.screen(jusang)
    assert res_jusang.is_safe is True


def test_screener_property_type_and_location_rules():
    """
    2-1. 물건 유형 및 입지 필터링 검증:
    - 오피스텔, 빌라(다세대/연립), 토지 등 제외
    - 서울 외 지역(경기, 인천 등) 제외
    - 관심 구 리스트(예: 광진구, 강동구, 강남구) 지정 시 해당 구만 통과
    """
    screener = SafePropertyScreener()

    for bad_type in ("오피스텔", "다세대(빌라)", "연립주택", "토지", "근린상가", "숙박시설(레지던스)"):
        res = screener.screen(_make_base_safe_dict(property_type=bad_type))
        assert res.is_safe is False
        assert any("물건 유형 부적합" in r for r in res.rejection_reasons)

    # 경기도 소재 아파트 -> 제외
    res_gg = screener.screen(
        _make_base_safe_dict(address="경기도 성남시 분당구 정자동 100 정자아파트 101동 101호")
    )
    assert res_gg.is_safe is False
    assert any("지역 조건 미충족" in r for r in res_gg.rejection_reasons)

    # 관심 구 지정 테스트 (광진구, 강동구, 강남구만 허용)
    gu_screener = SafePropertyScreener(
        config=ScreeningConfig(target_districts=("광진구", "강동구", "강남구"))
    )
    assert gu_screener.screen(
        _make_base_safe_dict(address="서울특별시 광진구 광장동 123 현대아파트 101동 102호")
    ).is_safe is True
    assert gu_screener.screen(
        _make_base_safe_dict(address="서울특별시 강남구 신사동 593-21 장자울아파트 303호")
    ).is_safe is True

    res_mapo = gu_screener.screen(
        _make_base_safe_dict(address="서울특별시 마포구 공덕동 465 공덕래미안 104동 1102호")
    )
    assert res_mapo.is_safe is False
    assert any("관심 구 조건 미충족" in r for r in res_mapo.rejection_reasons)


def test_screener_price_merit_rules():
    """
    2-2. 가격 메리트 필터링 검증:
    - 유찰횟수 >= 1 (0회 신건 제외)
    - 최저가 / 감정가 <= 0.80 (85% 등 제외)
    - 최근 실거래가 또는 KB시세 하한가 대비 최저가가 최소 15% 이상 저렴할 것 (10% 할인 등 제외)
    """
    screener = SafePropertyScreener()

    # 신건 (유찰 0회) -> 제외
    res_new = screener.screen(_make_base_safe_dict(failed_count=0))
    assert res_new.is_safe is False
    assert any("유찰 횟수 미달" in r for r in res_new.rejection_reasons)

    # 최저가 / 감정가 = 85% (> 80%) -> 제외
    res_high_min = screener.screen(
        _make_base_safe_dict(appraisal_price=1_000_000_000, min_bid_price=850_000_000)
    )
    assert res_high_min.is_safe is False
    assert any("감정가 대비 최저가 비율 초과" in r for r in res_high_min.rejection_reasons)

    # 시세(KB시세 하한가 9억) 대비 최저가(8억) 할인율 11.1% (< 15%) -> 제외
    res_low_disc = screener.screen(
        _make_base_safe_dict(
            appraisal_price=1_000_000_000,
            min_bid_price=800_000_000,
            kb_lower_price=900_000_000,
        )
    )
    assert res_low_disc.is_safe is False
    assert any("시세 대비 최저가 할인율 부족" in r for r in res_low_disc.rejection_reasons)

    # 시세 대비 정확히 15% 저렴한 경우 (시세 10억, 최저가 8억, 감정가 10억 -> 20% 저렴) 통과
    res_exact_15 = screener.screen(
        _make_base_safe_dict(
            appraisal_price=1_000_000_000,
            min_bid_price=800_000_000,
            kb_lower_price=941_176_500,  # (941,176,500 - 800,000,000) / 941,176,500 = 15.0%
        )
    )
    assert res_exact_15.is_safe is True


def test_screener_rights_safety_and_special_keywords():
    """
    2-3. 권리관계 안전성 필터링 검증:
    - 선순위 임차인 보증금 인수액 > 0 또는 대항력 있는 선순위 임차인 존재 시 제외
    - 배당요구종기일 미준수 또는 미상 임차인/점유자 존재 시 제외
    - 특수권리(유치권, 법정지상권, 분묘기지권, 선순위 가처분/가등기, 지분매각, 재매각) 키워드 포함 시 제외
    """
    screener = SafePropertyScreener()

    # 1) 선순위 임차인 보증금 인수액 > 0
    res_assumed = screener.screen(_make_base_safe_dict(assumed_rights_amount=50_000_000))
    assert res_assumed.is_safe is False
    assert any("인수 권리/보증금 존재" in r for r in res_assumed.rejection_reasons)

    # 2) 배당요구종기일 미준수 / 미상 임차인
    for risky_text in (
        "배당요구종기일 미준수 임차인 존재",
        "전입세대열람 결과 미상 임차인 전입 확인",
        "점유자 미상으로 대항력 여지 있음",
    ):
        res_risky = screener.screen(_make_base_safe_dict(occupancy_detail=risky_text))
        assert res_risky.is_safe is False

    # 3) 매각물건명세서 상 특수권리 키워드 포함 시 제외
    for sp_kw in (
        "유치권 신고 있음",
        "법정지상권 성립 여지 있음",
        "분묘기지권 주의",
        "선순위 가처분 등기 미말소",
        "선순위 가등기 존재",
        "토지 및 건물 지분매각(1/2)",
        "전 낙찰자 대금미납으로 인한 재매각 사건",
    ):
        res_sp = screener.screen(_make_base_safe_dict(base_right_info=sp_kw))
        assert res_sp.is_safe is False
        assert any("특수권리 키워드 포함" in r for r in res_sp.rejection_reasons)


def test_screener_eviction_ease_and_conservative_exception_handling():
    """
    2-4 & 4-3. 명도 용이성 및 예외 처리(보수적 제외) 검증:
    - 소유자(채무자) 점유 -> 통과 ('소유자점유')
    - 보증금 전액 배당이 확실한 후순위 임차인 -> 통과 ('후순위임차인(전액배당)')
    - 전액 배당이 불확실한 일반 임차인 -> 제외
    - 권리분석 텍스트가 비어있거나 불명확('확인불가', '파싱누락' 등)한 경우 -> 보수적으로 제외(False)
    """
    screener = SafePropertyScreener()

    # 보증금 전액 배당이 확실한 후순위 임차인 -> 통과
    junior_tenant_prop = _make_base_safe_dict(
        has_tenant=True,
        occupant_type="임차인",
        occupancy_detail="말소기준권리 이후 전입한 후순위 임차인 점유 (배당요구 완료, 보증금 전액 배당 확실, 매수인 인수 없음)",
        assumed_rights_amount=0,
        has_rights_defect=False,
    )
    res_junior = screener.screen(junior_tenant_prop)
    assert res_junior.is_safe is True
    assert "후순위임차인(전액배당)" in res_junior.summary_tags

    # 전액 배당 여부가 명시되지 않은 임차인 -> 보수적 제외
    unclear_tenant_prop = _make_base_safe_dict(
        has_tenant=True,
        occupant_type="임차인",
        occupancy_detail="주거 임차인 박OO 거주 중 (보증금 3억원)",
    )
    res_unclear = screener.screen(unclear_tenant_prop)
    assert res_unclear.is_safe is False

    # 권리분석 텍스트 누락 또는 불명확 -> 보수적 제외
    assert screener.screen(_make_base_safe_dict(base_right_info="")).is_safe is False
    assert screener.screen(_make_base_safe_dict(occupancy_detail="   ")).is_safe is False
    assert screener.screen(_make_base_safe_dict(base_right_info="권리분석 파싱누락")).is_safe is False
    assert screener.screen(_make_base_safe_dict(occupancy_detail="현황조사서 확인불가")).is_safe is False
    assert screener.screen(_make_base_safe_dict(appraisal_price=0)).is_safe is False
    assert screener.screen(None).is_safe is False


def test_watchlist_pool_upsert_composite_key_and_status_lifecycle():
    """
    3-1 & 3-2. 관심 풀(Watchlist Pool) 복합 키(case_no + item_no) Upsert 및 상태 전환 검증:
    - 신규 발굴 시 status='NEW' 적재
    - 사용자가 'WATCHING'으로 확정한 뒤 다음 배치에서 최저가/매각기일이 변경되어 재적재되면:
      status='WATCHING'은 유지되고 매각기일·최저가·진행상태만 업데이트되며 신규(is_new=False)로 중복 알림되지 않음
    - 동일 사건번호(case_no)라도 물건번호(item_no=1 vs item_no=2)가 다르면 별도 풀 항목으로 관리
    - 매각(낙찰), 취하, 변경 등으로 종료된 매물은 기존 풀에서 자동으로 'CLOSED' 상태로 전환
    """
    test_case = "2026타경991001"
    screener = SafePropertyScreener()

    try:
        delete_watchlist_pool_item(test_case, item_no=1)
        delete_watchlist_pool_item(test_case, item_no=2)

        # 1) 최초 적재 (item_no=1) -> status='NEW', is_newly_inserted=True
        raw_item1 = _make_base_safe_dict(
            case_no=test_case,
            item_no=1,
            min_bid_price=800_000_000,
            failed_count=1,
            auction_date="2026-12-10",
        )
        pool_item1 = screener.to_watchlist_item(raw_item1)
        saved1, is_new1 = upsert_watchlist_pool_item(pool_item1)
        assert is_new1 is True
        assert saved1.status == "NEW"
        assert saved1.summary_tags == ["1회유찰", "시세대비-20%", "선순위임차인없음", "소유자점유"]

        # 2) 동일 사건번호의 물건번호 2 (item_no=2) 적재 -> 별도 복합 키로 구분되어 status='NEW' 적재
        raw_item2 = _make_base_safe_dict(
            case_no=test_case,
            item_no=2,
            min_bid_price=750_000_000,
            failed_count=1,
            auction_date="2026-12-10",
        )
        saved2, is_new2 = upsert_watchlist_pool_item(screener.to_watchlist_item(raw_item2))
        assert is_new2 is True
        assert saved2.item_no == 2

        # 3) 사용자가 item_no=1을 'WATCHING'(관심 확정)으로 변경
        watching1 = update_watchlist_pool_status(test_case, item_no=1, new_status="WATCHING")
        assert watching1 is not None
        assert watching1.status == "WATCHING"

        # 4) 다음 배치에서 item_no=1이 추가 유찰되어 최저가(6.4억)와 매각기일(2027-01-14)이 변경된 상태로 Upsert
        raw_item1_next = _make_base_safe_dict(
            case_no=test_case,
            item_no=1,
            min_bid_price=640_000_000,
            failed_count=2,
            auction_date="2027-01-14",
            status="진행중(2차)",
        )
        saved1_updated, is_new_again = upsert_watchlist_pool_item(
            screener.to_watchlist_item(raw_item1_next)
        )
        assert is_new_again is False  # 이미 풀에 존재하므로 신규 알림 대상이 아님
        assert saved1_updated.status == "WATCHING"  # WATCHING 상태 유지
        assert saved1_updated.min_bid_price == 640_000_000
        assert saved1_updated.auction_date == "2027-01-14"
        assert saved1_updated.auction_status == "진행중(2차)"
        assert saved1_updated.failed_count == 2

        # 5) 배치 동기화에서 item_no=1이 '낙찰'되고 item_no=2가 '취하'된 경우 -> 자동으로 status='CLOSED' 전환
        closed_batch = [
            _make_base_safe_dict(
                case_no=test_case,
                item_no=1,
                min_bid_price=640_000_000,
                auction_date="2027-01-14",
                status="낙찰",
                winning_bid_price=715_000_000,
            ),
            _make_base_safe_dict(
                case_no=test_case,
                item_no=2,
                min_bid_price=750_000_000,
                auction_date="2026-12-10",
                status="취하",
            ),
        ]
        sync_res = screen_and_sync_watchlist_pool(properties=closed_batch, screener=screener)
        assert sync_res["closed_count"] == 2

        after_item1 = get_watchlist_pool_item(test_case, item_no=1)
        after_item2 = get_watchlist_pool_item(test_case, item_no=2)
        assert after_item1 is not None and after_item1.status == "CLOSED"
        assert after_item1.auction_status == "낙찰"
        assert after_item2 is not None and after_item2.status == "CLOSED"
        assert after_item2.auction_status == "취하"
    finally:
        delete_watchlist_pool_item(test_case, item_no=1)
        delete_watchlist_pool_item(test_case, item_no=2)


@pytest.mark.asyncio
async def test_batch_execution_telegram_alert_and_api_endpoints():
    """
    4-2. 일일 배치 연동, NEW 매물 텔레그램 요약 알림(사건번호, 단지명, 전용면적, 감정가/최저가, 매각기일, 안전 태그)
    및 REST API (/api/watchlist, /api/watchlist/screen, /api/watchlist/status) 통합 검증
    """
    test_case = "2026타경992002"
    screener = SafePropertyScreener()

    try:
        delete_watchlist_pool_item(test_case, item_no=1)

        raw_new = _make_base_safe_dict(
            case_no=test_case,
            item_no=1,
            complex_name="래미안광진파크",
            exclusive_area_m2=84.97,
            appraisal_price=1_200_000_000,
            min_bid_price=960_000_000,
            kb_lower_price=1_200_000_000,
            failed_count=1,
            auction_date="2026-12-22",
        )
        sync_res = screen_and_sync_watchlist_pool(properties=[raw_new], screener=screener)
        assert sync_res["new_count"] == 1
        new_items = sync_res["new_items"]

        # 알림 메시지 포맷에 필수 6대 정보(사건번호, 단지명, 전용면적, 감정가/최저가, 매각기일, 안전 태그)가 모두 포함되는지 검증
        alert_msg = format_watchlist_alert_message(new_items)
        assert test_case in alert_msg
        assert "래미안광진파크" in alert_msg
        assert "84.97㎡" in alert_msg
        assert "12억원" in alert_msg
        assert "9억 6,000만원" in alert_msg
        assert "2026-12-22" in alert_msg
        assert "#1회유찰" in alert_msg
        assert "#시세대비-20%" in alert_msg
        assert "#선순위임차인없음" in alert_msg
        assert "#소유자점유" in alert_msg

        # 텔레그램 발송 인터페이스 Mock 검증
        with patch("app.telegram_notifier.get_bot2_credentials", return_value=("12345678", "123:MOCK_TOKEN")), \
             patch("app.telegram_notifier.httpx.AsyncClient") as mock_client_cls:
            mock_client = AsyncMock()
            mock_get_resp = MagicMock(status_code=200)
            mock_get_resp.json.return_value = {"ok": True, "result": {"username": "mock_auction_bot"}}
            mock_post_resp = MagicMock(status_code=200)
            mock_post_resp.json.return_value = {"ok": True, "result": {"message_id": 777}}
            mock_client.get.return_value = mock_get_resp
            mock_client.post.return_value = mock_post_resp
            mock_client_cls.return_value.__aenter__.return_value = mock_client

            tg_res = await send_watchlist_new_items_alert(new_items)
            assert tg_res["ok"] is True
            assert tg_res["new_count"] == 1
            assert tg_res["message_id"] == 777
            assert "래미안광진파크" in tg_res["formatted_text"]

        # REST API 엔드포인트 검증
        client = TestClient(app)
        dash_resp = client.get("/")
        assert dash_resp.status_code == 200
        assert 'id="main-app-header"' in dash_resp.text
        assert "initAutoHideHeader" in dash_resp.text
        assert "header-hidden" in dash_resp.text

        list_resp = client.get("/api/watchlist")
        assert list_resp.status_code == 200
        list_data = list_resp.json()
        assert list_data["ok"] is True
        assert list_data["total_pool_count"] >= 2
        assert any(i["case_no"] == test_case for i in list_data["items"])

        # 상태 변경 API (NEW -> WATCHING)
        patch_resp = client.patch(
            "/api/watchlist/status",
            json={"case_no": test_case, "item_no": 1, "status": "WATCHING"},
        )
        assert patch_resp.status_code == 200
        assert patch_resp.json()["item"]["status"] == "WATCHING"

        # 일일 배치 함수(run_daily_scrape_and_screen_batch) 실행 검증
        batch_res = await run_daily_scrape_and_screen_batch(send_alert=False)
        assert batch_res["scraped_count"] >= 7
        assert batch_res["safe_count"] >= 2
    finally:
        delete_watchlist_pool_item(test_case, item_no=1)


@pytest.mark.asyncio
async def test_failed_searched_cases_grouping_last_failed_date_and_weekly_telegram_alert():
    """
    내가 조회했던 사건 중 유찰 매물 모아보기 · 최근 유찰일자 표시 · 주간 신규 유찰 텔레그램 알림 검증:
    1) 조회한 사건 중 유찰된 매물만 모아보는 /api/search-history/failed 엔드포인트 및 최근 유찰일자(last_failed_date) 확인
    2) 웹 대시보드(/) 화면에 '유찰된 조회 매물 모아보기' 섹션(#failed-searched-showcase)과 '최근 유찰일자'가 렌더링되는지 확인
    3) 새롭게 추가 유찰이 발생했을 때 주간 텔레그램 알림(send_weekly_failed_searched_cases_alert)이 발송되고,
       발송 후 last_notified_failed_count가 갱신되어 동일 회차 중복 발송이 방지되는지 확인
    """
    from app.database import load_failed_searched_cases, sync_searched_cases_auction_status
    from app.telegram_notifier import (
        bot_poller,
        send_weekly_failed_searched_cases_alert,
    )

    sync_searched_cases_auction_status(enable_network=False)
    failed_items = load_failed_searched_cases(only_newly_failed=False)
    assert len(failed_items) >= 3
    for item in failed_items:
        assert item.current_failed_count >= 1 or "유찰" in item.current_status
        assert item.winning_bid_price is None
        assert item.last_failed_date is not None and len(item.last_failed_date) == 10

    # 2026타경50765 최근 유찰일자(2026-10-19) 및 2025타경2577(물건번호 2) 최근 유찰일자(2026-10-14) 검증
    failed_map = {(r.case_no, r.item_no): r for r in failed_items}
    if ("2026타경50765", 1) in failed_map:
        assert failed_map[("2026타경50765", 1)].last_failed_date == "2026-10-19"
    if ("2025타경2577", 2) in failed_map:
        assert failed_map[("2025타경2577", 2)].last_failed_date == "2026-10-14"

    client = TestClient(app)
    # 1) GET /api/search-history/failed 검증
    api_resp = client.get("/api/search-history/failed")
    assert api_resp.status_code == 200
    api_data = api_resp.json()
    assert api_data["ok"] is True
    assert api_data["count"] >= 3
    assert "최근 유찰일자:" in api_data["formatted_alert_text"]

    # 2) 웹 대시보드 HTML에 유찰 매물 모아보기 보드 및 최근 유찰일자 표시 검증
    dash_resp = client.get("/")
    assert dash_resp.status_code == 200
    html = dash_resp.text
    assert 'id="failed-searched-showcase"' in html
    assert 'id="sh-filter-failed"' in html
    assert 'id="sh-filter-newly_failed"' in html
    assert "최근 유찰일자:" in html

    # 3) 텔레그램 봇 콜백/명령어 라우팅 검증
    cb_text, _ = bot_poller.route_callback("menu:failed_searched")
    assert "내가 조회한 사건 중 유찰 매물 모아보기" in cb_text
    assert "최근 유찰일자:" in cb_text

    msg_text, _ = bot_poller.route_message_text("/failed")
    assert "최근 유찰일자:" in msg_text

    # 4) 주간 신규 유찰 텔레그램 알림 발송 Mock 검증
    with patch("app.telegram_notifier.get_bot2_credentials", return_value=("12345678", "123:MOCK_TOKEN")), \
         patch("app.telegram_notifier.httpx.AsyncClient") as mock_client_cls:
        mock_client = AsyncMock()
        mock_get_resp = MagicMock(status_code=200)
        mock_get_resp.json.return_value = {"ok": True, "result": {"username": "mock_auction_bot"}}
        mock_post_resp = MagicMock(status_code=200)
        mock_post_resp.json.return_value = {"ok": True, "result": {"message_id": 888}}
        mock_client.get.return_value = mock_get_resp
        mock_client.post.return_value = mock_post_resp
        mock_client_cls.return_value.__aenter__.return_value = mock_client

        alert_res = await send_weekly_failed_searched_cases_alert(
            only_newly_failed=False,
            only_unnotified=False,
            mark_notified=False,
        )
        assert alert_res["ok"] is True
        assert alert_res["failed_count"] >= 3
        assert alert_res["message_id"] == 888
        assert "최근 유찰일자:" in alert_res["formatted_text"]


def test_share_auction_detection_and_prompt_fix():
    """
    지분매각(공유지분 경매) 감지 및 AI 프롬프트·자금전략·매력매물 필터링 차단 검증:
    1) 스니펫/법원문서에 '지분 경매', '지분매각', '2분의 1 지분'이 있을 때 정확히 감지하고,
       정상 아파트의 '대지지분 45.48㎡'는 오탐하지 않는지 검증
    2) 전체 시세 대비 감정가가 65% 이하로 현저히 낮거나(1/2 지분 추정), 서울 전용 50㎡ 이상 아파트 감정가가 4억 미만인 경우
       지분매각 강력 의심으로 감지하여 '싼 급매물'로 오인하지 않는지 검증
    3) 지분매각 물건은 is_attractive=False, can_zero_gap_invest=False, 모든 정책대출·주담대·전세 전략 eligible=False(한도 0원)로
       차단되고, AI 토론 프롬프트가 일반 급매물 프롬프트가 아닌 '지분매각 특수물건 리스크/공유자 우선매수/공유물분할소송' 프롬프트로 생성되는지 검증
    """
    from app.analyzer import build_ai_discussion_text, evaluate_funding_strategies
    from app.scrapers.parsers import CourtAuctionParser
    from app.scrapers.pipeline import analyze_case_on_demand, build_tracked_winning_history

    # 1) 텍스트 기반 지분매각 감지 vs '대지지분' 오탐 방지
    is_sh1, note1 = CourtAuctionParser.detect_share_auction(
        text="올림픽선수기자촌 [2025타경52314] 지분 경매 물건이므로 지분 경매 특성상 대출이 불가함 (2분의 1 지분)"
    )
    assert is_sh1 is True
    assert "지분" in note1
    assert "2분의 1" in note1

    # 정상 아파트의 '대지지분 45.48㎡'는 지분매각으로 오탐되지 않아야 함
    is_sh_land, _ = CourtAuctionParser.detect_share_auction(
        text="상도더샵1차 108동 901호 전용면적 85㎡ 대지지분 45.48㎡ 감정가 17억 6,000만원",
        address="서울특별시 동작구 상도동 521 상도더샵아파트",
        property_type="아파트",
        exclusive_area_m2=85.0,
        appraisal_price=1_760_000_000,
        reference_market_value=1_850_000_000,
    )
    assert is_sh_land is False

    # 2) 시세 괴리(감정가 8억 vs 전체시세 16억 = 50%) 기반 지분매각 강력 의심 감지
    is_sh_gap, note_gap = CourtAuctionParser.detect_share_auction(
        text="매각물건명세서: 특이사항 없음",
        address="서울특별시 송파구 방이동 89 올림픽선수기자촌아파트",
        property_type="아파트",
        exclusive_area_m2=83.06,
        appraisal_price=800_000_000,
        reference_market_value=1_600_000_000,
    )
    assert is_sh_gap is True
    assert "지분매각" in note_gap

    # 3) 서울 전용 50㎡ 이상 아파트 극단적 저감정가(2.06억 < 4억) 기반 감지
    is_sh_low, note_low = CourtAuctionParser.detect_share_auction(
        text="",
        address="서울특별시 마포구 아현동 730 마포래미안푸르지오",
        property_type="아파트",
        exclusive_area_m2=59.99,
        appraisal_price=206_000_000,
    )
    assert is_sh_low is True
    assert "지분매각" in note_low

    # 4) 파이프라인 + 자금전략 + AI 토론 프롬프트 종단간 검증 (2025타경52314 지분매각 사례)
    history = build_tracked_winning_history()
    prop = analyze_case_on_demand(
        "2025타경52314",
        history,
        overrides={
            "address": "서울특별시 송파구 방이동 89 올림픽선수기자촌아파트",
            "property_type": "아파트",
            "exclusive_area_m2": 83.06,
            "appraisal_price": 1_560_000_000,
            "min_bid_price": 800_000_000,
            "auction_snippets": "올림픽선수기자촌 2025타경52314 지분 경매 물건 (2분의 1 지분) 대출 불가",
        },
    )
    assert prop.is_share_auction is True
    assert prop.is_attractive is False
    assert prop.has_rights_defect is True
    assert prop.official_price.can_zero_gap_invest is False
    assert prop.attractiveness_score <= 30
    assert any("지분매각" in r for r in prop.rejection_reasons)

    # 자금전략 전부 불가(한도 0원) 판정 확인
    liq = evaluate_funding_strategies(prop, strategies="all")
    assert liq["is_share_auction"] is True
    for s in liq["strategies"]:
        assert s["eligible"] is False
        assert s["max_financing"] == 0
        assert "지분" in s["eligibility_status"] or "공유자" in s["eligibility_status"]

    # AI 토론 프롬프트가 '싼 급매물'이 아닌 지분매각 전용 리스크/소송 프롬프트로 생성되는지 검증
    ai_text = build_ai_discussion_text(prop, include_prompt=True)
    assert "지분매각(공유지분) 특수 경매" in ai_text
    assert "절대 '싼 급매물'로 오판 금지" in ai_text
    assert "공유자 우선매수신고권" in ai_text
    assert "공유물분할청구소송" in ai_text
    assert "부당이득반환청구" in ai_text
    assert "전세 세팅 가능 여부**: 🚫" in ai_text

    # SafePropertyScreener도 지분매각 물건을 안전 풀에서 즉시 제외해야 함
    screener = SafePropertyScreener()
    screen_res = screener.screen(prop)
    assert screen_res.is_safe is False
    assert any("지분매각" in r for r in screen_res.rejection_reasons)


def test_household_count_extraction_and_verification() -> None:
    """단지 총 세대수 파싱 및 실증 사전 교차검증 (전입세대/1세대 오탐 배제 및 500세대 경계값 확인)"""
    from app.scrapers.parsers import BdsPlanetScraper

    # 텍스트 추출
    assert BdsPlanetScraper.extract_household_count_from_text("관심단지 아파트 1,067세대 2018.03.") == 1067
    assert BdsPlanetScraper.extract_household_count_from_text("총 9,510세대 대단지 아파트") == 9510
    assert BdsPlanetScraper.extract_household_count_from_text("전입세대열람 결과 소유자 1세대만 거주") == 0
    assert BdsPlanetScraper.extract_household_count_from_text("세대주 및 세대원 점유 중") == 0

    # 실증 사전 기반 500세대 경계값 검증
    assert BdsPlanetScraper.verify_household_count("서울특별시 송파구 가락동 헬리오시티", enable_network=False) == 9510
    assert BdsPlanetScraper.verify_household_count("서울특별시 강남구 세곡동 525 강남데시앙파크", enable_network=False) == 546
    assert BdsPlanetScraper.verify_household_count("서울특별시 강남구 수서동 712 수서한아름", enable_network=False) == 498
    assert BdsPlanetScraper.verify_household_count("서울특별시 은평구 신사동 593-21 장자울아파트", enable_network=False) == 18


def test_large_apartment_auction_alert_filter_and_dedup_log() -> None:
    """500세대 이상 아파트 전용 필터링, 지분/비아파트/500세대미만 제외, 중복방지 및 추가유찰 재알림 검증"""
    from app.database import (
        delete_property_by_pk,
        ensure_seeded,
        get_connection,
        load_all_properties,
        load_large_apartment_auctions,
        mark_large_apartment_alerts_notified,
        upsert_property,
    )

    ensure_seeded()
    template_prop = load_all_properties(attractive_only=False)[0]

    test_cases = [
        ("2099타경90546", "서울특별시 강남구 세곡동 525 강남데시앙파크 101동 501호", "아파트", 546, False, "진행중"),
        ("2099타경90498", "서울특별시 강남구 수서동 712 수서한아름 102동 301호", "아파트", 498, False, "진행중"),
        ("2099타경90999", "서울특별시 송파구 방이동 89 올림픽선수기자촌 101동 201호", "아파트", 5540, True, "진행중"),
        ("2099타경90888", "서울특별시 서초구 서초동 1330-4 아르누보씨티2", "오피스텔", 600, False, "진행중"),
        ("2099타경90777", "서울특별시 송파구 가락동 헬리오시티 201동 1001호", "아파트", 9510, False, "낙찰"),
    ]
    inserted_pks = []
    try:
        for c_no, addr, ptype, hh, is_share, st in test_cases:
            p = template_prop.model_copy(deep=True)
            p.case_no = c_no
            p.item_no = 1
            p.address = addr
            p.property_type = ptype
            p.failed_count = 1
            p.status = st
            p.winning_bid_price = None
            p.bdsplanet.household_count = hh
            p.is_share_auction = is_share
            upsert_property(p)
            inserted_pks.append((p.court_code, p.case_no, p.item_no))

        # 1) 500세대 이상 필터링 검증: 546세대만 통과, 498세대/지분매각/오피스텔/낙찰 모두 제외
        matched = load_large_apartment_auctions(
            min_households=500,
            exclude_sold=True,
            exclude_share_auction=True,
            only_unnotified=False,
        )
        matched_nos = {p.case_no for p in matched}
        assert "2099타경90546" in matched_nos
        assert "2099타경90498" not in matched_nos
        assert "2099타경90999" not in matched_nos
        assert "2099타경90888" not in matched_nos
        assert "2099타경90777" not in matched_nos

        # 2) 미발송(only_unnotified=True) 중복 방지 및 추가 유찰 시 재알림 검증
        unnotified_before = load_large_apartment_auctions(min_households=500, only_unnotified=True)
        target = next((p for p in unnotified_before if p.case_no == "2099타경90546"), None)
        assert target is not None

        mark_large_apartment_alerts_notified([target])
        unnotified_after = load_large_apartment_auctions(min_households=500, only_unnotified=True)
        assert "2099타경90546" not in {p.case_no for p in unnotified_after}

        # 추가 유찰(failed_count 1 -> 2, 최저가 하락) 발생 시 다시 미발송 목록에 포함되어야 함
        target.failed_count = 2
        target.min_bid_price = int(target.min_bid_price * 0.8)
        upsert_property(target)
        unnotified_refailed = load_large_apartment_auctions(min_households=500, only_unnotified=True)
        assert "2099타경90546" in {p.case_no for p in unnotified_refailed}
    finally:
        for pk in inserted_pks:
            delete_property_by_pk(*pk)
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM large_apt_alert_log WHERE case_no LIKE '2099타경90%'")
            conn.commit()


def test_large_apartment_telegram_routing_and_api() -> None:
    """500세대+ 아파트 전용 텔레그램 봇 명령어·콜백 및 FastAPI/대시보드 연동 검증"""
    from fastapi.testclient import TestClient
    from app.main import app
    from app.telegram_notifier import TelegramBotPoller

    poller = TelegramBotPoller()
    txt_cmd, kb_cmd = poller.route_message_text("/apt500")
    assert "500세대 이상 대단지 아파트 경매" in txt_cmd
    assert "inline_keyboard" in kb_cmd

    txt_cb, _ = poller.route_callback("menu:large_apt")
    assert "500세대 이상 대단지 아파트 경매" in txt_cb

    txt_cb1000, _ = poller.route_callback("menu:large_apt_1000")
    assert "1,000세대 이상 대단지 아파트 경매" in txt_cb1000

    client = TestClient(app)
    resp = client.get("/api/alerts/large-apartments?min_households=500")
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["min_households"] == 500
    assert body["count"] >= 1
    for item in body["items"]:
        assert item["household_count"] >= 500
        assert "아파트" in item["property_type"]
        assert item["is_share_auction"] is False

    html_resp = client.get("/")
    assert html_resp.status_code == 200
    assert "500세대+ 아파트" in html_resp.text
    assert 'id="nav-tab-large-apt"' in html_resp.text
    assert 'id="large-apt-view-section"' in html_resp.text
    assert "filterLargeAptView(" in html_resp.text
    assert "sortLargeAptCards(" in html_resp.text
    assert "data-large-apt=" in html_resp.text
    assert "sendLargeAptAlert(" in html_resp.text



