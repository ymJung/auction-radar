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
