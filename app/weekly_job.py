"""
App-side notification jobs (DB-read + screening + Telegram delivery only).

Data collection is owned exclusively by the standalone `collector` process.
These jobs read freshly collected rows from MySQL, update watchlist_pool,
and deliver user-facing Telegram alerts.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path

from app.database import (
    load_all_properties,
    load_winning_history,
    screen_and_sync_watchlist_pool,
)
from app.screener import format_watchlist_alert_message
from app.telegram_notifier import (
    send_honey_deals_top10_alert,
    send_large_apartment_auction_alert,
    send_telegram_report,
    send_watchlist_new_items_alert,
    send_weekly_failed_searched_cases_alert,
)

LOG_PATH = Path(__file__).resolve().parent.parent / "logs" / "weekly_cron.log"


async def run_daily_alert_batch(
    send_alert: bool = True,
    trigger_source: str = "app_daily_alert",
) -> dict:
    """
    수집기 워커가 DB에 적재한 최신 경매 데이터를 읽어:
    1) SafePropertyScreener로 안전 매물 관심 풀(watchlist_pool)을 갱신하고
    2) 신규 안전 매물('NEW') 및 500세대 이상 대단지 미발송 건을 텔레그램으로 알립니다.
    """
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

    all_props = load_all_properties(attractive_only=False)
    watchlist_sync = screen_and_sync_watchlist_pool(all_props)
    new_items = watchlist_sync["new_items"]

    if send_alert and new_items:
        alert_res = await send_watchlist_new_items_alert(new_items)
    elif new_items:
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
        "scraped_count": len(all_props),
        "safe_count": watchlist_sync["safe_count"],
        "new_count": watchlist_sync["new_count"],
        "updated_count": watchlist_sync["updated_count"],
        "closed_count": watchlist_sync["closed_count"],
        "new_items": [item.model_dump() for item in new_items],
        "watchlist_alert": alert_res,
        "large_apt_alert": large_apt_alert_res,
    }


async def run_weekly_report_notify(trigger_source: str = "app_weekly_report") -> dict:
    """
    주 1회(월요일 09:05) 수집기 워커가 갱신해 둔 DB 데이터를 바탕으로
    매력 매물 리포트·신규 안전 매물·추가 유찰 조회사건·500세대+ 대단지 알림을 발송하고,
    정기리포트 맨 마지막에 서울·대단지·12억 이하 꿀매물 TOP 10을 함께 발송합니다.
    """
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

    all_props = load_all_properties(attractive_only=False)
    watchlist_sync = screen_and_sync_watchlist_pool(all_props)
    history = load_winning_history()
    attractive = [p for p in all_props if p.is_attractive]

    tg_res = await send_telegram_report(attractive, history, include_honey_top10=False)
    watchlist_alert_res = None
    if watchlist_sync["new_items"]:
        watchlist_alert_res = await send_watchlist_new_items_alert(watchlist_sync["new_items"])

    failed_searched_alert_res = await send_weekly_failed_searched_cases_alert(
        only_newly_failed=True,
        only_unnotified=True,
        mark_notified=True,
    )
    large_apt_alert_res = await send_large_apartment_auction_alert(
        only_unnotified=True,
        mark_notified=True,
        include_share_auction=False,
    )
    honey_top10_alert_res = await send_honey_deals_top10_alert(all_props=all_props)

    log_line = (
        f"[{now_str}] source={trigger_source} | props={len(all_props)} | "
        f"attractive={len(attractive)} | safe_pool={watchlist_sync['safe_count']} "
        f"(new={watchlist_sync['new_count']}) | newly_failed_searched={failed_searched_alert_res.get('failed_count', 0)} | "
        f"large_apt_notified={large_apt_alert_res.get('matched_count', 0)} | "
        f"honey_top10={honey_top10_alert_res.get('matched_count', 0)} | "
        f"history={len(history)} | telegram_ok={tg_res.get('ok')} | msg_ids={tg_res.get('message_ids')}\n"
    )
    with open(LOG_PATH, "a", encoding="utf-8") as f:
        f.write(log_line)

    return {
        "timestamp": now_str,
        "trigger_source": trigger_source,
        "scraped_count": len(all_props),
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
        "honey_top10_alert": honey_top10_alert_res,
    }


# ---- Backward-compatible aliases (no direct scraping inside app) ----
async def run_daily_scrape_and_screen_batch(
    send_alert: bool = True,
    trigger_source: str = "daily_batch",
    enable_network: bool = False,
) -> dict:
    return await run_daily_alert_batch(send_alert=send_alert, trigger_source=trigger_source)


async def run_weekly_scrape_and_notify(trigger_source: str = "cron") -> dict:
    return await run_weekly_report_notify(trigger_source=trigger_source)


def main() -> None:
    res = asyncio.run(run_weekly_report_notify(trigger_source="cli_notify"))
    print(res)


if __name__ == "__main__":
    main()
