import asyncio
from datetime import datetime, timezone
from pathlib import Path

from app.database import (
    load_winning_history,
    reverify_and_sync_all_stored_properties,
    save_pipeline_results,
    screen_and_sync_watchlist_pool,
    sync_searched_cases_auction_status,
)
from app.scrapers.pipeline import run_scraping_and_analysis_pipeline
from app.telegram_notifier import (
    send_large_apartment_auction_alert,
    send_telegram_report,
    send_watchlist_new_items_alert,
    send_weekly_failed_searched_cases_alert,
)

LOG_PATH = Path(__file__).resolve().parent.parent / "logs" / "weekly_cron.log"


async def run_daily_scrape_and_screen_batch(
    send_alert: bool = True,
    trigger_source: str = "daily_batch",
    enable_network: bool = False,
) -> dict:
    """
    일일 경매 데이터 수집 배치(Batch) 직후 자동 실행되어:
    1) 경매 데이터 수집·재검증 및 DB 저장
    2) SafePropertyScreener를 통한 안전 매물 필터링 및 관심 매물 풀(watchlist_pool) Upsert 적재
    3) 'NEW' 상태로 신규 적재된 물건이 있을 경우 요약 리스트(사건번호, 단지명, 전용면적, 감정가/최저가, 매각기일, 안전 태그)를 알림(Telegram)으로 발송합니다.
    """
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

    props, history = run_scraping_and_analysis_pipeline()
    save_pipeline_results(props, history)
    live_collect_res = None
    if enable_network:
        try:
            from app.scrapers.live_auction_collector import collect_live_residential_auctions

            live_collect_res = collect_live_residential_auctions(min_failed_count=1)
        except Exception as exc:
            live_collect_res = {"ok": False, "error": str(exc)}
    all_synced = reverify_and_sync_all_stored_properties(enable_network=enable_network)
    sync_searched_cases_auction_status(enable_network=enable_network)

    watchlist_sync = screen_and_sync_watchlist_pool(all_synced)
    new_items = watchlist_sync["new_items"]

    alert_res = None
    if send_alert and new_items:
        alert_res = await send_watchlist_new_items_alert(new_items)
    elif new_items:
        from app.screener import format_watchlist_alert_message
        alert_res = {
            "ok": True,
            "skipped": True,
            "new_count": len(new_items),
            "formatted_text": format_watchlist_alert_message(new_items),
        }
    else:
        alert_res = {
            "ok": True,
            "skipped": True,
            "new_count": 0,
            "formatted_text": "",
        }

    if send_alert:
        large_apt_alert_res = await send_large_apartment_auction_alert(
            only_unnotified=True,
            mark_notified=True,
            include_share_auction=False,
        )
    else:
        large_apt_alert_res = {
            "ok": True,
            "skipped": True,
            "matched_count": 0,
            "formatted_text": "",
        }

    return {
        "timestamp": now_str,
        "trigger_source": trigger_source,
        "scraped_count": len(all_synced),
        "live_collect": live_collect_res,
        "safe_count": watchlist_sync["safe_count"],
        "new_count": watchlist_sync["new_count"],
        "updated_count": watchlist_sync["updated_count"],
        "closed_count": watchlist_sync["closed_count"],
        "new_items": [item.model_dump() for item in new_items],
        "watchlist_alert": alert_res,
        "large_apt_alert": large_apt_alert_res,
    }


async def run_weekly_scrape_and_notify(trigger_source: str = "cron") -> dict:
    """
    주 1회(또는 스케줄러 호출 시) 6대 부동산 사이트 재스크래핑·권리분석·물건종류 재검증·입찰가 추천 및
    안전 매물 관심 풀(watchlist_pool) 자동 적재를 수행하고 TELEGRAM_BOT_2로 리포트 및 신규 안전 매물 알림을 발송합니다.
    """
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

    props, history = run_scraping_and_analysis_pipeline()
    save_pipeline_results(props, history)
    live_collect_res = None
    try:
        from app.scrapers.live_auction_collector import collect_live_residential_auctions

        live_collect_res = collect_live_residential_auctions(min_failed_count=1)
    except Exception as exc:
        live_collect_res = {"ok": False, "error": str(exc)}
    all_synced = reverify_and_sync_all_stored_properties(enable_network=True)
    sync_searched_cases_auction_status(enable_network=True)
    watchlist_sync = screen_and_sync_watchlist_pool(all_synced)
    history = load_winning_history()
    attractive = [p for p in all_synced if p.is_attractive]

    tg_res = await send_telegram_report(attractive, history)
    watchlist_alert_res = None
    if watchlist_sync["new_items"]:
        watchlist_alert_res = await send_watchlist_new_items_alert(watchlist_sync["new_items"])

    # 내가 조회했던 사건 중 이번 주 새롭게(또는 추가로) 유찰된 매물들을 모아서 텔레그램 알림 발송
    failed_searched_alert_res = await send_weekly_failed_searched_cases_alert(
        only_newly_failed=True,
        only_unnotified=True,
        mark_notified=True,
    )

    # 500세대 이상 대단지 아파트 경매 전용 알림 (신규 또는 추가 유찰 물건만 중복 없이 발송)
    large_apt_alert_res = await send_large_apartment_auction_alert(
        only_unnotified=True,
        mark_notified=True,
        include_share_auction=False,
    )

    log_line = (
        f"[{now_str}] source={trigger_source} | scraped={len(props)} | "
        f"attractive={len(attractive)} | safe_pool={watchlist_sync['safe_count']} "
        f"(new={watchlist_sync['new_count']}) | newly_failed_searched={failed_searched_alert_res.get('failed_count', 0)} | "
        f"large_apt_notified={large_apt_alert_res.get('matched_count', 0)} | "
        f"history={len(history)} | telegram_ok={tg_res.get('ok')} | msg_ids={tg_res.get('message_ids')}\n"
    )
    with open(LOG_PATH, "a", encoding="utf-8") as f:
        f.write(log_line)

    return {
        "timestamp": now_str,
        "trigger_source": trigger_source,
        "scraped_count": len(props),
        "attractive_count": len(attractive),
        "watchlist_sync": {
            "safe_count": watchlist_sync["safe_count"],
            "new_count": watchlist_sync["new_count"],
            "updated_count": watchlist_sync["updated_count"],
            "closed_count": watchlist_sync["closed_count"],
        },
        "telegram": tg_res,
        "watchlist_alert": watchlist_alert_res,
        "failed_searched_alert": failed_searched_alert_res,
        "large_apt_alert": large_apt_alert_res,
    }


def main() -> None:
    res = asyncio.run(run_weekly_scrape_and_notify(trigger_source="system_crontab"))
    print(res)


if __name__ == "__main__":
    main()
