from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Optional
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from app.analyzer import (
    DEFAULT_FUNDING_STRATEGIES,
    FUNDING_STRATEGY_CATALOG,
    build_ai_discussion_text,
    build_bulk_ai_discussion_text,
    build_country_house_ai_discussion_text,
    evaluate_funding_strategies,
    parse_strategy_list,
    simulate_bid_for_property,
    simulate_custom_bid_on_history,
)
from app.config import settings
from app.database import (
    CollectorJobPendingError,
    count_country_houses,
    ensure_seeded,
    get_country_house,
    get_or_analyze_property_by_case_no,
    get_watchlist_pool_item,
    load_all_properties,
    load_case_search_history,
    load_country_houses,
    load_failed_searched_cases,
    load_large_apartment_auctions,
    load_property_by_case_no,
    load_property_coords_map,
    load_watchlist_pool,
    load_winning_history,
    load_winning_record_by_case_no,
    record_new_winning_bid,
    screen_and_sync_watchlist_pool,
    update_country_house_coords,
    update_country_house_manual,
    update_property_coords,
    update_searched_case_outcome,
    update_watchlist_pool_status,
)
from app.models import (
    AuctionProperty,
    CaseSearchHistoryRecord,
    CountryHouseAuction,
    JOB_STATUS_DONE,
    JOB_TYPE_COUNTRY_HOUSE_SYNC,
    JOB_TYPE_FULL_REFRESH,
    JOB_TYPE_RESIDENTIAL_SYNC,
    JOB_TYPE_STATUS_SYNC,
    WatchlistPoolItem,
    WinningBidRecord,
)
from app.screener import (
    SafePropertyScreener,
    ScreeningConfig,
    format_watchlist_alert_message,
    is_auction_closed_or_expired,
)
from app.services.collector_trigger import (
    execute_job_inline_if_worker_offline,
    get_collector_status_summary,
    get_country_house_sync_state,
    get_residential_sync_state,
    trigger_country_house_enrich,
    trigger_country_house_sync,
    trigger_full_refresh,
    trigger_residential_sync,
    trigger_status_sync,
)
from shared.auction_utils import (
    build_pipeline_execution_steps,
    clean_address_for_kakao,
    format_kakao_map_url,
    normalize_case_no,
)
from shared.jobs_store import get_collector_health, get_collector_job, list_collector_jobs
from shared.subway_stations import STATION_AREA_RADIUS_M, find_nearest_subway_station
import asyncio
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from app.telegram_notifier import (
    bot_poller,
    build_honey_deals_top10_view,
    format_eok_man,
    format_failed_searched_cases_message,
    format_large_apartment_alert_message,
    send_honey_deals_top10_alert,
    send_large_apartment_auction_alert,
    send_telegram_case_analysis,
    send_telegram_report,
    send_telegram_summary_table,
    send_watchlist_new_items_alert,
    send_weekly_failed_searched_cases_alert,
)
from app.weekly_job import (
    run_daily_alert_batch,
    run_weekly_report_notify,
)

app = FastAPI(
    title=settings.PROJECT_NAME,
    version=settings.VERSION,
    description="경매 매력매물(임차인無·소유자거주·권리하자無·미납관리비검증) 서비스 · 입찰가 추천 · 텔레그램 봇 서버 (수집기는 독립 collector 워커로 분리)",
)

scheduler = AsyncIOScheduler()


TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
templates.env.filters["eok_man"] = format_eok_man
templates.env.filters["kakao_map_url"] = format_kakao_map_url


class BidSimulationRequest(BaseModel):
    case_no: str
    bid_amount: int


class CaseAnalyzeRequest(BaseModel):
    case_no: str
    item_no: Optional[int] = None
    send_telegram: bool = False
    force_reanalyze: bool = True
    court_name: Optional[str] = None
    address: Optional[str] = None
    property_type: Optional[str] = None
    exclusive_area_m2: Optional[float] = None
    appraisal_price: Optional[int] = None
    min_bid_price: Optional[int] = None
    occupant_type: Optional[str] = None
    has_tenant: Optional[bool] = None
    has_rights_defect: Optional[bool] = None
    is_share_auction: Optional[bool] = None
    unpaid_mgmt_fee: Optional[int] = None
    is_redev_zone: Optional[bool] = None
    built_year: Optional[int] = None
    total_floors: Optional[int] = None
    strategies: Optional[List[str]] = None
    available_cash: Optional[int] = None
    annual_income: Optional[int] = None


class NewWinningBidInput(BaseModel):
    case_no: str
    court_name: str = "서울서부지방법원"
    property_type: str = "아파트"
    region_name: str
    exclusive_area_m2: float = 59.9
    building_age_years: int = 12
    is_redev_zone: bool = False
    unpaid_mgmt_fee: int = 500_000
    failed_count: int = 1
    appraisal_price: int
    min_bid_price: int
    market_value_at_bid: int
    official_price: int
    winning_bid_price: int
    second_bid_price: int = 0
    bidders_count: int = 8
    sold_date: str = "2026-10-17"


class SearchHistorySyncRequest(BaseModel):
    case_no: Optional[str] = None
    item_no: Optional[int] = None
    enable_network: bool = True


class SearchedCaseOutcomeUpdateRequest(BaseModel):
    case_no: str
    item_no: int = 1
    status: str = "낙찰"
    winning_bid_price: Optional[int] = None
    second_bid_price: Optional[int] = None
    bidders_count: Optional[int] = None
    sold_date: Optional[str] = None
    min_bid_price: Optional[int] = None
    failed_count: Optional[int] = None
    auction_date: Optional[str] = None
    last_failed_date: Optional[str] = None
    outcome_note: Optional[str] = None


@app.on_event("startup")
async def startup_event() -> None:
    ensure_seeded()
    asyncio.create_task(bot_poller.start())
    if not scheduler.running:
        # 앱은 수집을 직접 수행하지 않고, 수집기 워커(collector)가 DB에 적재한 데이터를 읽어 알림만 발송합니다.
        scheduler.add_job(
            run_weekly_report_notify,
            CronTrigger(day_of_week="mon", hour=9, minute=5),
            id="weekly_auction_scrape_notify",
            replace_existing=True,
            kwargs={"trigger_source": "app_weekly_report"},
        )
        scheduler.add_job(
            run_daily_alert_batch,
            CronTrigger(hour=9, minute=15),
            id="daily_large_apt_auction_alert",
            replace_existing=True,
            kwargs={
                "send_alert": True,
                "trigger_source": "app_daily_alert",
            },
        )
        scheduler.start()


@app.get("/api/cron/status")
async def get_cron_status() -> Dict[str, Any]:
    job = scheduler.get_job("weekly_auction_scrape_notify")
    daily_job = scheduler.get_job("daily_large_apt_auction_alert")
    collector_health = get_collector_health()
    return {
        "scheduler_running": scheduler.running,
        "architecture": "separated_collector_worker",
        "job_id": job.id if job else None,
        "cron_expression": "5 9 * * 1 (매주 월요일 09:05 · DB 기반 주간 리포트 발송)",
        "next_run_time": str(job.next_run_time) if job else None,
        "daily_large_apt_job": {
            "job_id": daily_job.id if daily_job else None,
            "cron_expression": "15 9 * * * (매일 09:15 · DB 기반 안전관심풀 & 500세대+ 알림)",
            "next_run_time": str(daily_job.next_run_time) if daily_job else None,
            "min_households": settings.LARGE_APT_MIN_HOUSEHOLDS,
        },
        "collector": collector_health,
    }


class CollectorTriggerRequest(BaseModel):
    job_type: str
    payload: Dict[str, Any] = {}
    requested_by: str = "web"


@app.get("/api/collector/status")
async def get_collector_status_endpoint(
    limit: int = Query(default=15, ge=1, le=100),
) -> Dict[str, Any]:
    """독립 수집기 워커 생존 상태, 대기/실행 중 트리거 큐, 작업별 최근 수집 이력을 반환합니다."""
    return get_collector_status_summary(recent_limit=limit)


@app.get("/api/jobs")
async def list_collector_jobs_endpoint(
    limit: int = Query(default=30, ge=1, le=200),
    job_type: Optional[str] = Query(default=None),
    status: Optional[str] = Query(default=None),
) -> Dict[str, Any]:
    jobs = list_collector_jobs(limit=limit, job_type=job_type, status=status)
    return {
        "ok": True,
        "count": len(jobs),
        "items": [j.model_dump() for j in jobs],
    }


@app.get("/api/jobs/{job_id}")
async def get_collector_job_endpoint(job_id: int) -> Dict[str, Any]:
    job = get_collector_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail=f"수집 작업(#{job_id})을 찾을 수 없습니다.")
    return {"ok": True, "job": job.model_dump()}


@app.post("/api/collector/trigger")
async def trigger_collector_job_endpoint(payload: CollectorTriggerRequest) -> Dict[str, Any]:
    allowed = {
        JOB_TYPE_RESIDENTIAL_SYNC,
        JOB_TYPE_COUNTRY_HOUSE_SYNC,
        JOB_TYPE_STATUS_SYNC,
        JOB_TYPE_FULL_REFRESH,
    }
    if payload.job_type not in allowed:
        raise HTTPException(
            status_code=400,
            detail=f"허용된 job_type: {sorted(allowed)}",
        )
    if payload.job_type == JOB_TYPE_RESIDENTIAL_SYNC:
        job, created = trigger_residential_sync(
            min_failed_count=int(payload.payload.get("min_failed_count", 1)),
            requested_by=payload.requested_by,
        )
    elif payload.job_type == JOB_TYPE_COUNTRY_HOUSE_SYNC:
        job, created = trigger_country_house_sync(
            sido=payload.payload.get("sido"),
            max_pages_per_sido=int(payload.payload.get("max_pages_per_sido", 25)),
            enrich_limit=int(payload.payload.get("enrich_limit", 20)),
            skip_list_fetch=bool(payload.payload.get("skip_list_fetch", False)),
            requested_by=payload.requested_by,
        )
    elif payload.job_type == JOB_TYPE_STATUS_SYNC:
        job, created = trigger_status_sync(
            case_no=payload.payload.get("case_no"),
            item_no=payload.payload.get("item_no"),
            enable_network=bool(payload.payload.get("enable_network", True)),
            requested_by=payload.requested_by,
        )
    else:
        job, created = trigger_full_refresh(
            enable_network=bool(payload.payload.get("enable_network", True)),
            min_failed_count=int(payload.payload.get("min_failed_count", 1)),
            requested_by=payload.requested_by,
        )
    return {
        "ok": True,
        "created": created,
        "worker_alive": get_collector_health()["worker_alive"],
        "job": job.model_dump(),
    }


def build_summary_rows(
    all_props: List[AuctionProperty],
    history: List[WinningBidRecord],
) -> List[Dict[str, Any]]:
    """
    간편 요약 탭용 통합 행 데이터 생성:
    사건번호 / 경매일 / 위치 / 타입(아파트, 오피스텔 등) / 평수 / 최저금액 / 추천낙찰가(보수적) / 낙찰금액(지난경우에)
    """
    today_str = date.today().isoformat()
    history_by_case: Dict[str, WinningBidRecord] = {
        normalize_case_no(h.case_no): h for h in history
    }
    rows: List[Dict[str, Any]] = []
    seen_cases: set[str] = set()

    for p in all_props:
        is_share_excl = bool(
            p.is_share_sale or p.is_share_auction or p.filter_status == "EXCLUDED_SHARE_SALE"
        )
        if is_share_excl:
            # 지분매각(EXCLUDED_SHARE_SALE) 원천 제외: 추천/요약 리스트에 포함하지 않음
            continue
        norm_c = normalize_case_no(p.case_no)
        seen_cases.add(norm_c)
        matched_h = history_by_case.get(norm_c)

        auction_dt = matched_h.sold_date if matched_h else p.auction_date
        win_price = (
            p.winning_bid_price
            if p.winning_bid_price
            else (matched_h.winning_bid_price if matched_h else None)
        )
        win_ratio = (
            p.winning_bid_ratio
            if p.winning_bid_ratio
            else (matched_h.winning_bid_ratio_appraisal if matched_h else None)
        )
        cons_bid = (
            p.recommendation.conservative_bid
            if p.recommendation
            else (matched_h.suggested_conservative_bid if matched_h else p.min_bid_price)
        )
        opt_bid = (
            p.recommendation.optimal_bid
            if p.recommendation
            else (matched_h.suggested_optimal_bid if matched_h else p.min_bid_price)
        )
        is_past = bool(win_price is not None or p.status == "낙찰" or auction_dt < today_str)
        pyeong = round(p.exclusive_area_m2 / 3.3058, 1)

        rows.append(
            {
                "court_code": p.court_code,
                "case_no": p.case_no,
                "item_no": p.item_no,
                "case_with_item": f"{p.case_no} (물건번호 {p.item_no})",
                "court_name": p.court_name,
                "auction_date": auction_dt,
                "location": p.address,
                "property_type": p.property_type,
                "exclusive_area_m2": p.exclusive_area_m2,
                "pyeong": pyeong,
                "min_bid_price": p.min_bid_price,
                "conservative_bid": cons_bid,
                "optimal_bid": opt_bid,
                "winning_bid_price": win_price,
                "winning_bid_ratio": win_ratio,
                "is_past": is_past,
                "is_attractive": p.is_attractive,
                "attractiveness_score": p.attractiveness_score,
                "status": "낙찰완료" if win_price else ("기일경과" if is_past else "진행중"),
            }
        )

    for h in history:
        norm_c = normalize_case_no(h.case_no)
        if norm_c in seen_cases:
            continue
        seen_cases.add(norm_c)
        pyeong = round(h.exclusive_area_m2 / 3.3058, 1)
        rows.append(
            {
                "court_code": h.court_code,
                "case_no": h.case_no,
                "item_no": h.item_no,
                "case_with_item": f"{h.case_no} (물건번호 {h.item_no})",
                "court_name": h.court_name,
                "auction_date": h.sold_date,
                "location": h.region_name,
                "property_type": h.property_type,
                "exclusive_area_m2": h.exclusive_area_m2,
                "pyeong": pyeong,
                "min_bid_price": h.min_bid_price,
                "conservative_bid": h.suggested_conservative_bid,
                "optimal_bid": h.suggested_optimal_bid,
                "winning_bid_price": h.winning_bid_price,
                "winning_bid_ratio": h.winning_bid_ratio_appraisal,
                "is_past": True,
                "is_attractive": True,
                "attractiveness_score": 88,
                "status": "낙찰완료",
            }
        )

    return rows


@app.get("/", response_class=HTMLResponse)
async def dashboard(request: Request) -> HTMLResponse:
    ensure_seeded()
    all_props = load_all_properties(attractive_only=False)
    attractive_props = [p for p in all_props if p.is_attractive]
    rejected_props = [p for p in all_props if not p.is_attractive]
    history = load_winning_history()
    search_history = load_case_search_history()
    failed_search_history = load_failed_searched_cases(only_newly_failed=False)
    newly_failed_search_history = load_failed_searched_cases(only_newly_failed=True)
    searched_sold_count = sum(1 for s in search_history if s.winning_bid_price or s.current_status == "낙찰")
    searched_active_count = len(search_history) - searched_sold_count
    searched_failed_count = len(failed_search_history)
    searched_newly_failed_count = len(newly_failed_search_history)

    avg_market_ratio = (
        round(sum(h.winning_bid_ratio_market for h in history) / len(history), 1)
        if history
        else 86.3
    )
    avg_appraisal_ratio = (
        round(sum(h.winning_bid_ratio_appraisal for h in history) / len(history), 1)
        if history
        else 82.9
    )
    avg_suggested_profit = (
        int(round(sum(h.suggested_optimal_net_profit for h in history) / len(history), -4))
        if history
        else 0
    )
    avg_actual_profit = (
        int(round(sum(h.actual_winner_net_profit for h in history) / len(history), -4))
        if history
        else 0
    )
    avg_gap_1st_2nd = (
        int(round(sum(h.gap_1st_to_2nd_price for h in history) / len(history), -4))
        if history
        else 0
    )
    beat_2nd_count = sum(1 for h in history if h.would_beat_2nd_with_optimal)
    won_1st_opt_count = sum(1 for h in history if h.would_win_with_optimal)
    won_1st_agg_count = sum(1 for h in history if h.would_win_with_aggressive)

    zero_gap_count = sum(
        1 for p in attractive_props if p.official_price.can_zero_gap_invest
    )
    redev_count = sum(1 for p in attractive_props if p.asil.is_redev_zone)
    large_apt_props = load_large_apartment_auctions(
        min_households=settings.LARGE_APT_MIN_HOUSEHOLDS,
        exclude_sold=True,
        exclude_share_auction=True,
        only_unnotified=False,
    )
    coords_map = load_property_coords_map()
    large_apt_map_items: List[Dict[str, Any]] = []
    large_apt_station_map: Dict[str, Dict[str, Any]] = {}
    for lp in large_apt_props:
        cc = lp.court_code or ""
        la_key = f"{cc}_{lp.case_no}_{int(lp.item_no)}"
        lat, lng = coords_map.get((cc, lp.case_no, int(lp.item_no)), (None, None))
        if lat is None and lng is None:
            for (_cc, cn, ino), val in coords_map.items():
                if cn == lp.case_no and ino == int(lp.item_no) and val[0] is not None:
                    lat, lng = val
                    break
        st_info = find_nearest_subway_station(lat, lng)
        is_station_area = bool(st_info and st_info["is_station_area"])
        if st_info:
            large_apt_station_map[la_key] = st_info
        ratio_pct = round((lp.min_bid_price / lp.appraisal_price) * 100) if lp.appraisal_price > 0 else 100
        pyeong = round(lp.exclusive_area_m2 / 3.3058, 1) if lp.exclusive_area_m2 > 0 else 0.0
        large_apt_map_items.append(
            {
                "key": la_key,
                "court_code": cc,
                "court_name": lp.court_name,
                "case_no": lp.case_no,
                "item_no": int(lp.item_no),
                "address": lp.address,
                "clean_address": clean_address_for_kakao(lp.address),
                "kakao_map_url": format_kakao_map_url(lp.address),
                "property_type": lp.property_type,
                "household_count": lp.bdsplanet.household_count if lp.bdsplanet else 0,
                "exclusive_area_m2": lp.exclusive_area_m2,
                "pyeong": pyeong,
                "appraisal_price": lp.appraisal_price,
                "min_bid_price": lp.min_bid_price,
                "ratio_pct": ratio_pct,
                "optimal_bid": lp.recommendation.optimal_bid if lp.recommendation else 0,
                "conservative_bid": lp.recommendation.conservative_bid if lp.recommendation else 0,
                "auction_date": lp.auction_date,
                "failed_count": lp.failed_count,
                "is_clean": (not lp.has_tenant) and (not lp.has_rights_defect),
                "is_seoul": "서울" in (lp.address or ""),
                "is_station_area": is_station_area,
                "nearest_station_name": st_info["station_name"] if st_info else "",
                "nearest_station_lines": st_info["station_line_summary"] if st_info else "",
                "nearest_station_distance_m": st_info["station_distance_m"] if st_info else None,
                "nearest_station_walk_min": st_info["station_walk_min"] if st_info else None,
                "station_badge": st_info["station_badge"] if st_info else "",
                "is_attractive": lp.is_attractive,
                "attractiveness_score": lp.attractiveness_score,
                "lat": lat,
                "lng": lng,
            }
        )

    today_str = date.today().isoformat()
    active_non_share_props = [
        p
        for p in all_props
        if not (
            p.is_share_sale
            or p.is_share_auction
            or p.filter_status == "EXCLUDED_SHARE_SALE"
            or is_auction_closed_or_expired(p.status, p.auction_date, p.winning_bid_price, today_str=today_str)
        )
    ]
    curated_good_count = sum(
        1 for p in active_non_share_props if p.is_attractive or (not p.has_rights_defect and p.failed_count >= 1)
    )
    # 메인 상세화면은 렌더링 속도를 위해 우선순위 상위 45건(매력·활성·주요 검색건)만 풀카드로 렌더링하고 전체 목록은 큐레이션/지도/요약 탭에서 조회
    main_display_props = sorted(
        all_props,
        key=lambda p: (
            0 if not is_auction_closed_or_expired(p.status, p.auction_date, p.winning_bid_price, today_str=today_str) else 1,
            0 if (1 <= p.failed_count <= 4 and not p.has_rights_defect) else 1,
            0 if p.is_attractive else 1,
            -int(p.attractiveness_score or 0),
        ),
    )[:45]
    summary_rows = build_summary_rows(main_display_props, history)

    return templates.TemplateResponse(
        request=request,
        name="index.html",
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
            "Expires": "0",
        },
        context={
            "kakao_js_key": settings.KAKAO_JS_KEY,
            "all_props": main_display_props,
            "attractive_props": attractive_props,
            "rejected_props": rejected_props,
            "large_apt_props": large_apt_props,
            "large_apt_map_items": large_apt_map_items,
            "large_apt_station_map": large_apt_station_map,
            "station_area_radius_m": STATION_AREA_RADIUS_M,
            "history": history,
            "search_history": search_history,
            "failed_search_history": failed_search_history,
            "newly_failed_search_history": newly_failed_search_history,
            "summary_rows": summary_rows,
            "stats": {
                "total_count": len(all_props),
                "attractive_count": len(attractive_props),
                "rejected_count": len(rejected_props),
                "zero_gap_count": zero_gap_count,
                "redev_count": redev_count,
                "large_apt_count": len(large_apt_props),
                "large_apt_station_count": sum(1 for x in large_apt_map_items if x["is_station_area"]),
                "large_apt_min_households": settings.LARGE_APT_MIN_HOUSEHOLDS,
                "country_house_count": count_country_houses(),
                "curated_good_count": curated_good_count,
                "map_property_count": len(active_non_share_props),
                "history_count": len(history),
                "search_history_count": len(search_history),
                "searched_sold_count": searched_sold_count,
                "searched_active_count": searched_active_count,
                "searched_failed_count": searched_failed_count,
                "searched_newly_failed_count": searched_newly_failed_count,
                "summary_count": len(summary_rows),
                "avg_market_ratio": avg_market_ratio,
                "avg_appraisal_ratio": avg_appraisal_ratio,
                "avg_suggested_profit": avg_suggested_profit,
                "avg_actual_profit": avg_actual_profit,
                "avg_gap_1st_2nd": avg_gap_1st_2nd,
                "beat_2nd_count": beat_2nd_count,
                "won_1st_opt_count": won_1st_opt_count,
                "won_1st_agg_count": won_1st_agg_count,
            },
        },
    )


@app.get("/api/summary")
async def get_summary_table() -> Dict[str, Any]:
    """
    간편 요약 탭용 전체 물건(진행중 + 과거 낙찰) 리스트 반환
    """
    ensure_seeded()
    all_props = load_all_properties(attractive_only=False)
    history = load_winning_history()
    rows = build_summary_rows(all_props, history)
    return {
        "ok": True,
        "count": len(rows),
        "items": rows,
    }


@app.get("/api/properties", response_model=List[AuctionProperty])
async def get_properties(
    attractive_only: bool = Query(default=False, description="매력 매물만 필터링 여부"),
) -> List[AuctionProperty]:
    ensure_seeded()
    return load_all_properties(attractive_only=attractive_only)


@app.get("/api/funding-strategies")
async def get_funding_strategies() -> Dict[str, Any]:
    """
    제미나이(Gemini) 상담 export 시 자금 유동성 및 가용 수단 확인을 위해 선택할 수 있는
    자금 조달/대출/레버리지 전략 목록을 반환합니다.
    """
    return {
        "ok": True,
        "default_strategies": DEFAULT_FUNDING_STRATEGIES,
        "strategies": list(FUNDING_STRATEGY_CATALOG.values()),
    }


@app.get("/api/properties/{case_no}/ai-text")
async def get_property_ai_discussion_text(
    case_no: str,
    item_no: Optional[int] = Query(
        default=None,
        description="물건번호 (병합/다중 물건 사건 구분용, 예: 1, 2)",
    ),
    include_prompt: bool = Query(
        default=True,
        description="제미나이 등 생성형 AI 역할/질문 프롬프트 포함 여부",
    ),
    strategies: Optional[str] = Query(
        default=None,
        description="자금 유동성 확인용 선택 전략 (쉼표 구분: newborn_special,first_time_buyer,auction_balance_loan,jeonse_126_leverage,policy_mortgage,short_term_flipping / 전체: all / 미선택: none)",
    ),
    available_cash: Optional[int] = Query(
        default=None,
        description="보유 가용 현금(자기자본, 원 단위)",
    ),
    annual_income: Optional[int] = Query(
        default=None,
        description="차주 연소득(원 단위, 입력 시 스트레스 DSR +3.0%p 한도 자동 적용)",
    ),
    exclude_closed_prompt: bool = Query(
        default=False,
        description="True이면 기일경과/낙찰 등 종료(복기) 물건에 대한 신규 상담 프롬프트 생성을 제외",
    ),
) -> Dict[str, Any]:
    """
    특정 경매 매물(사건번호)의 상세 내용과 선택한 자금 유동성/대출 전략 시뮬레이션을
    생성형 AI(제미나이, ChatGPT, Claude 등)와 토론하기 좋은 구조화된 텍스트로 추출하여 반환합니다.
    """
    ensure_seeded()
    norm_case = normalize_case_no(case_no)
    if not norm_case:
        raise HTTPException(status_code=400, detail="유효한 사건번호를 입력해주세요.")
    overrides = {"item_no": item_no} if item_no is not None else None
    try:
        prop = get_or_analyze_property_by_case_no(case_no, overrides=overrides)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    liquidity = evaluate_funding_strategies(
        prop,
        strategies=strategies,
        available_cash=available_cash,
        annual_income=annual_income,
    )
    text = build_ai_discussion_text(
        prop,
        include_prompt=include_prompt,
        strategies=strategies,
        available_cash=available_cash,
        annual_income=annual_income,
        exclude_closed_prompt=exclude_closed_prompt,
    )
    return {
        "ok": True,
        "court_code": prop.court_code,
        "case_no": prop.case_no,
        "item_no": prop.item_no,
        "case_with_item": f"{prop.case_no} (물건번호 {prop.item_no})",
        "address": prop.address,
        "property_type": prop.property_type,
        "is_attractive": prop.is_attractive,
        "attractiveness_score": prop.attractiveness_score,
        "is_estimated_price": liquidity.get("is_estimated_price", False),
        "output_mode": liquidity.get("output_mode", "ACTIVE"),
        "is_review_mode": liquidity.get("is_review_mode", False),
        "jeonse_confirmed": liquidity.get("jeonse_confirmed", True),
        "include_prompt": include_prompt,
        "exclude_closed_prompt": exclude_closed_prompt,
        "selected_strategies": liquidity["selected_strategy_ids"],
        "available_cash": available_cash,
        "liquidity_analysis": liquidity,
        "text": text,
    }


@app.get("/api/properties-ai-text")
async def get_bulk_properties_ai_discussion_text(
    attractive_only: bool = Query(
        default=True,
        description="조건 충족 매력 매물만 추출할지 여부 (False면 전체 매물 추출)",
    ),
    include_prompt: bool = Query(
        default=True,
        description="제미나이 등 생성형 AI 비교 토론 프롬프트 포함 여부",
    ),
    strategies: Optional[str] = Query(
        default=None,
        description="자금 유동성 확인용 선택 전략 (쉼표 구분)",
    ),
    available_cash: Optional[int] = Query(
        default=None,
        description="보유 가용 현금(자기자본, 원 단위)",
    ),
    exclude_closed: bool = Query(
        default=True,
        description="True(기본값)이면 낙찰·취하·기일경과 등 종료 물건을 비교 상담 프롬프트에서 자동 제외",
    ),
) -> Dict[str, Any]:
    """
    추출된 매력 매물 전체(또는 전체 수집 매물)의 상세 내용과 자금 유동성 전략을 한 번에 생성형 AI와
    비교·토론할 수 있도록 구조화된 통합 텍스트로 반환합니다.
    """
    ensure_seeded()
    props = load_all_properties(attractive_only=attractive_only)
    selected_ids = parse_strategy_list(strategies)
    text = build_bulk_ai_discussion_text(
        props,
        include_prompt=include_prompt,
        strategies=selected_ids,
        available_cash=available_cash,
        exclude_closed=exclude_closed,
    )
    return {
        "ok": True,
        "count": len(props),
        "attractive_only": attractive_only,
        "include_prompt": include_prompt,
        "selected_strategies": selected_ids,
        "available_cash": available_cash,
        "text": text,
    }


@app.post("/api/analyze-case")
async def analyze_case_endpoint(payload: CaseAnalyzeRequest) -> Dict[str, Any]:
    """
    사건번호(예: '2025타경 2768')를 입력받아 권리관계, 매력도 점수, 6대 사이트 추정 시세 및
    적정 경매 입찰가(보수/적정/공격 3단계)와 AI 토론용 상세 텍스트를 즉석 산출하여 반환하고,
    선택적으로 텔레그램으로도 발송합니다.
    """
    ensure_seeded()
    norm_case = normalize_case_no(payload.case_no)
    if not norm_case:
        raise HTTPException(status_code=400, detail="유효한 사건번호를 입력해주세요. (예: 2025타경 2768)")

    overrides = {
        "item_no": payload.item_no,
        "court_name": payload.court_name,
        "address": payload.address,
        "property_type": payload.property_type,
        "exclusive_area_m2": payload.exclusive_area_m2,
        "appraisal_price": payload.appraisal_price,
        "min_bid_price": payload.min_bid_price,
        "occupant_type": payload.occupant_type,
        "has_tenant": payload.has_tenant,
        "has_rights_defect": payload.has_rights_defect,
        "is_share_auction": payload.is_share_auction,
        "unpaid_mgmt_fee": payload.unpaid_mgmt_fee,
        "is_redev_zone": payload.is_redev_zone,
        "built_year": payload.built_year,
        "total_floors": payload.total_floors,
    }
    try:
        prop = get_or_analyze_property_by_case_no(
            payload.case_no,
            overrides=overrides,
            force_reanalyze=payload.force_reanalyze,
        )
    except CollectorJobPendingError as pending_exc:
        return {
            "ok": True,
            "queued": True,
            "case_no": norm_case,
            "job_id": pending_exc.job_id,
            "job_status": pending_exc.job_status,
            "message": str(pending_exc),
        }
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    tg_result: Optional[Dict[str, Any]] = None
    if payload.send_telegram:
        tg_result = await send_telegram_case_analysis(prop.case_no)

    liquidity = evaluate_funding_strategies(
        prop,
        strategies=payload.strategies,
        available_cash=payload.available_cash,
        annual_income=payload.annual_income,
    )

    return {
        "ok": True,
        "court_code": prop.court_code,
        "case_no": prop.case_no,
        "item_no": prop.item_no,
        "case_with_item": f"{prop.case_no} (물건번호 {prop.item_no})",
        "pipeline_steps": build_pipeline_execution_steps(prop),
        "property": prop.model_dump(),
        "liquidity_analysis": liquidity,
        "ai_discussion_text": build_ai_discussion_text(
            prop,
            include_prompt=True,
            strategies=payload.strategies,
            available_cash=payload.available_cash,
            annual_income=payload.annual_income,
        ),
        "telegram": tg_result,
    }


@app.get("/api/history", response_model=List[WinningBidRecord])
async def get_winning_history() -> List[WinningBidRecord]:
    ensure_seeded()
    return load_winning_history()


@app.get("/api/search-history")
async def get_case_search_history() -> Dict[str, Any]:
    """
    사건번호로 검색했던 모든 경매 매물의 히스토리 및 이후 진행/유찰/낙찰 상황 추적 목록을 반환합니다.
    """
    ensure_seeded()
    records = load_case_search_history()
    failed_records = load_failed_searched_cases(only_newly_failed=False)
    newly_failed_records = load_failed_searched_cases(only_newly_failed=True)
    sold_cnt = sum(1 for r in records if r.winning_bid_price or r.current_status == "낙찰")
    return {
        "ok": True,
        "count": len(records),
        "sold_count": sold_cnt,
        "active_count": len(records) - sold_cnt,
        "failed_count": len(failed_records),
        "newly_failed_count": len(newly_failed_records),
        "items": [r.model_dump() for r in records],
    }


@app.get("/api/search-history/failed")
async def get_failed_case_search_history(
    only_newly_failed: bool = Query(
        default=False,
        description="True이면 조회 이후 추가/신규 유찰된 사건만 필터링",
    ),
) -> Dict[str, Any]:
    """
    내가 조회했던 경매 사건 중 유찰된 매물만 모아서 최근 유찰일자(last_failed_date) 순으로 반환합니다.
    """
    ensure_seeded()
    records = load_failed_searched_cases(only_newly_failed=only_newly_failed)
    alert_text = format_failed_searched_cases_message(
        records,
        is_weekly_new_alert=only_newly_failed,
    )
    return {
        "ok": True,
        "count": len(records),
        "only_newly_failed": only_newly_failed,
        "formatted_alert_text": alert_text,
        "items": [r.model_dump() for r in records],
    }


@app.post("/api/telegram/send-failed-searched")
async def trigger_telegram_failed_searched_cases_alert(
    only_newly_failed: bool = Query(
        default=False,
        description="True이면 신규/추가 유찰된 조회 사건만, False이면 유찰된 조회 사건 전체를 텔레그램으로 전송",
    ),
) -> Dict[str, Any]:
    """
    내가 조회했던 경매 사건 중 유찰된(또는 새롭게 유찰된) 매물 요약 리스트를 즉시 텔레그램으로 전송합니다.
    """
    ensure_seeded()
    result = await send_weekly_failed_searched_cases_alert(
        only_newly_failed=only_newly_failed,
        only_unnotified=False,
        mark_notified=True,
    )
    if not result.get("ok"):
        raise HTTPException(
            status_code=500,
            detail=result.get("error", "유찰된 조회 사건 텔레그램 전송 실패"),
        )
    return result


@app.post("/api/search-history/sync")
async def sync_case_search_history_endpoint(
    payload: Optional[SearchHistorySyncRequest] = None,
) -> Dict[str, Any]:
    """
    검색 히스토리 최신 경매 상태 동기화를 수집기 워커(`collector_jobs`)에 트리거합니다.
    """
    ensure_seeded()
    req = payload or SearchHistorySyncRequest()
    job, created = trigger_status_sync(
        case_no=req.case_no,
        item_no=req.item_no,
        enable_network=req.enable_network,
        requested_by="web",
    )
    records = load_case_search_history()
    sold_cnt = sum(1 for r in records if r.winning_bid_price or r.current_status == "낙찰")
    return {
        "ok": True,
        "queued": True,
        "created": created,
        "job_id": job.id,
        "job_status": job.status,
        "synced_count": len(records),
        "sold_count": sold_cnt,
        "active_count": len(records) - sold_cnt,
        "items": [r.model_dump() for r in records],
    }


@app.post("/api/search-history/update-outcome")
async def update_searched_case_outcome_endpoint(
    payload: SearchedCaseOutcomeUpdateRequest,
) -> Dict[str, Any]:
    """
    특정 검색 사건의 이후 개찰/낙찰 결과(실제 1등 낙찰가, 2등 차순위 입찰가, 응찰자 수, 매각일자) 또는
    추가 유찰(차기 최저매각가, 유찰횟수, 차기 매각기일)을 반영하여
    검색 히스토리·매물 DB·낙찰 백테스팅 DB 3곳에 동시 업데이트합니다.
    """
    ensure_seeded()
    updated = update_searched_case_outcome(
        case_no=payload.case_no,
        item_no=payload.item_no,
        status=payload.status,
        winning_bid_price=payload.winning_bid_price,
        second_bid_price=payload.second_bid_price,
        bidders_count=payload.bidders_count,
        sold_date=payload.sold_date,
        min_bid_price=payload.min_bid_price,
        failed_count=payload.failed_count,
        auction_date=payload.auction_date,
        last_failed_date=payload.last_failed_date,
        outcome_note=payload.outcome_note,
    )
    return {
        "ok": True,
        "record": updated.model_dump(),
    }


@app.post("/api/scrape")
async def trigger_scrape_and_analyze(send_telegram: bool = False) -> Dict[str, Any]:
    """수집기 워커에 전체 데이터 최신화(full_refresh) 트리거를 등록하고 현재 DB 현황을 반환합니다."""
    ensure_seeded()
    job, created = trigger_full_refresh(enable_network=True, requested_by="web")
    all_props = load_all_properties(attractive_only=False)
    watchlist_sync = screen_and_sync_watchlist_pool(all_props)
    history = load_winning_history()
    searched = load_case_search_history()
    attractive = [p for p in all_props if p.is_attractive]

    tg_result: Optional[Dict[str, Any]] = None
    watchlist_alert: Optional[Dict[str, Any]] = None
    if send_telegram:
        tg_result = await send_telegram_report(attractive, history)
        if watchlist_sync["new_items"]:
            watchlist_alert = await send_watchlist_new_items_alert(watchlist_sync["new_items"])

    return {
        "ok": True,
        "queued": True,
        "created": created,
        "job_id": job.id,
        "job_status": job.status,
        "total_scraped": len(all_props),
        "attractive_count": len(attractive),
        "watchlist_safe_count": watchlist_sync["safe_count"],
        "watchlist_new_count": watchlist_sync["new_count"],
        "history_count": len(history),
        "search_history_count": len(searched),
        "telegram": tg_result,
        "watchlist_alert": watchlist_alert,
    }


class WatchlistScreenRequest(BaseModel):
    target_districts: Optional[List[str]] = None
    min_failed_count: Optional[int] = None
    max_min_bid_to_appraisal_ratio: Optional[float] = None
    min_market_discount_ratio: Optional[float] = None
    send_telegram: bool = False


class WatchlistStatusUpdateRequest(BaseModel):
    case_no: str
    item_no: int = 1
    status: str = "WATCHING"
    auction_date: Optional[str] = None
    min_bid_price: Optional[int] = None
    auction_status: Optional[str] = None


@app.get("/api/watchlist")
async def get_watchlist_pool_endpoint(
    status: Optional[str] = Query(
        default=None,
        description="관심 풀 상태 필터 (NEW / WATCHING / CLOSED, 미지정 시 전체)",
    ),
) -> Dict[str, Any]:
    """
    안전 경매 매물 스크리닝을 통과하여 관심 풀(watchlist_pool)에 적재된 매물 목록 및 상태별 통계를 반환합니다.
    """
    ensure_seeded()
    all_items = load_watchlist_pool()
    filtered_items = load_watchlist_pool(status=status) if status else all_items
    new_cnt = sum(1 for i in all_items if i.status == "NEW")
    watching_cnt = sum(1 for i in all_items if i.status == "WATCHING")
    closed_cnt = sum(1 for i in all_items if i.status == "CLOSED")
    return {
        "ok": True,
        "count": len(filtered_items),
        "total_pool_count": len(all_items),
        "new_count": new_cnt,
        "watching_count": watching_cnt,
        "closed_count": closed_cnt,
        "items": [item.model_dump() for item in filtered_items],
    }


@app.post("/api/watchlist/screen")
async def trigger_watchlist_screening_endpoint(
    payload: Optional[WatchlistScreenRequest] = None,
) -> Dict[str, Any]:
    """
    수집된 경매 매물에 대해 SafePropertyScreener를 실행하여 관심 풀(watchlist_pool)에 Upsert 적재하고,
    'NEW' 상태로 신규 적재된 물건이 있을 경우 요약 알림 텍스트(및 선택적 텔레그램 알림)를 반환합니다.
    """
    ensure_seeded()
    req = payload or WatchlistScreenRequest()
    cfg = ScreeningConfig()
    if req.target_districts is not None:
        cfg.target_districts = tuple(req.target_districts)
    if req.min_failed_count is not None:
        cfg.min_failed_count = req.min_failed_count
    if req.max_min_bid_to_appraisal_ratio is not None:
        cfg.max_min_bid_to_appraisal_ratio = req.max_min_bid_to_appraisal_ratio
    if req.min_market_discount_ratio is not None:
        cfg.min_market_discount_ratio = req.min_market_discount_ratio

    screener = SafePropertyScreener(config=cfg)
    sync_res = screen_and_sync_watchlist_pool(screener=screener)
    new_items: List[WatchlistPoolItem] = sync_res["new_items"]
    alert_text = format_watchlist_alert_message(new_items)

    tg_alert_res: Optional[Dict[str, Any]] = None
    if req.send_telegram and new_items:
        tg_alert_res = await send_watchlist_new_items_alert(new_items)

    return {
        "ok": True,
        "total_evaluated": sync_res["total_evaluated"],
        "safe_count": sync_res["safe_count"],
        "new_count": sync_res["new_count"],
        "updated_count": sync_res["updated_count"],
        "closed_count": sync_res["closed_count"],
        "new_items": [i.model_dump() for i in new_items],
        "alert_summary_text": alert_text,
        "telegram": tg_alert_res,
    }


@app.post("/api/watchlist/status")
@app.patch("/api/watchlist/status")
async def update_watchlist_item_status_endpoint(
    payload: WatchlistStatusUpdateRequest,
) -> Dict[str, Any]:
    """
    관심 매물 풀(watchlist_pool)에 등록된 물건의 상태(NEW / WATCHING / CLOSED) 또는 진행 상태값을 업데이트합니다.
    """
    ensure_seeded()
    try:
        updated = update_watchlist_pool_status(
            case_no=payload.case_no,
            item_no=payload.item_no,
            new_status=payload.status,
            auction_date=payload.auction_date,
            min_bid_price=payload.min_bid_price,
            auction_status=payload.auction_status,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if not updated:
        raise HTTPException(
            status_code=404,
            detail=f"관심 매물 풀에서 [{payload.case_no} (물건번호 {payload.item_no})] 매물을 찾을 수 없습니다.",
        )

    return {
        "ok": True,
        "item": updated.model_dump(),
    }


@app.get("/api/alerts/large-apartments")
async def get_large_apartment_auctions_endpoint(
    min_households: int = Query(
        default=settings.LARGE_APT_MIN_HOUSEHOLDS,
        ge=1,
        description="최소 세대수 기준 (기본 500세대)",
    ),
    include_share_auction: bool = Query(
        default=False,
        description="True이면 지분매각(공유지분) 매물도 포함, False(기본)이면 제외",
    ),
    only_unnotified: bool = Query(
        default=False,
        description="True이면 아직 미발송 또는 추가 유찰된 매물만 반환",
    ),
) -> Dict[str, Any]:
    """
    500세대 이상(또는 지정 세대수 이상) 대단지 아파트 경매 물건만 필터링하여 반환합니다.
    """
    ensure_seeded()
    props = load_large_apartment_auctions(
        min_households=min_households,
        exclude_sold=True,
        exclude_share_auction=not include_share_auction,
        only_unnotified=only_unnotified,
    )
    formatted_text = format_large_apartment_alert_message(
        props,
        min_households=min_households,
        is_new_only=only_unnotified,
    )
    return {
        "ok": True,
        "min_households": min_households,
        "include_share_auction": include_share_auction,
        "only_unnotified": only_unnotified,
        "count": len(props),
        "formatted_alert_text": formatted_text,
        "items": [
            {
                "case_no": p.case_no,
                "item_no": p.item_no,
                "court_name": p.court_name,
                "address": p.address,
                "property_type": p.property_type,
                "household_count": p.bdsplanet.household_count,
                "exclusive_area_m2": p.exclusive_area_m2,
                "appraisal_price": p.appraisal_price,
                "min_bid_price": p.min_bid_price,
                "failed_count": p.failed_count,
                "auction_date": p.auction_date,
                "status": p.status,
                "is_attractive": p.is_attractive,
                "is_share_auction": p.is_share_auction,
                "optimal_bid": p.recommendation.optimal_bid if p.recommendation else None,
                "conservative_bid": p.recommendation.conservative_bid if p.recommendation else None,
            }
            for p in props
        ],
    }


@app.post("/api/alerts/large-apartments/send")
async def send_large_apartment_auctions_alert_endpoint(
    min_households: int = Query(
        default=settings.LARGE_APT_MIN_HOUSEHOLDS,
        ge=1,
        description="최소 세대수 기준 (기본 500세대)",
    ),
    only_unnotified: bool = Query(
        default=False,
        description="False(수동 발송 기본값)이면 진행 중인 500세대+ 아파트 전체, True이면 신규/추가유찰만 발송",
    ),
    include_share_auction: bool = Query(
        default=False,
        description="True이면 지분매각 포함, False(기본)이면 제외",
    ),
) -> Dict[str, Any]:
    """
    500세대 이상 대단지 아파트 경매 전용 텔레그램 알림을 즉시 발송합니다.
    """
    ensure_seeded()
    result = await send_large_apartment_auction_alert(
        min_households=min_households,
        only_unnotified=only_unnotified,
        mark_notified=True,
        include_share_auction=include_share_auction,
    )
    if not result.get("ok"):
        raise HTTPException(
            status_code=500,
            detail=result.get("error", "500세대+ 아파트 전용 알림 발송 실패"),
        )
    return result


@app.post("/api/telegram/send")
async def trigger_telegram_notification(request: Request) -> Dict[str, Any]:
    ensure_seeded()
    attractive = load_all_properties(attractive_only=True)
    history = load_winning_history()
    base_url = str(request.base_url).rstrip("/")
    result = await send_telegram_report(attractive, history, dashboard_url=base_url)
    if not result.get("ok"):
        raise HTTPException(status_code=500, detail=result.get("error", "전송 실패"))
    return result


@app.post("/api/telegram/send-summary")
async def trigger_telegram_summary_notification(
    sub_filter: str = Query(
        default="all",
        description="요약표 필터 (all / apt_off / 아파트 / 오피스텔 / active / past)",
    ),
) -> Dict[str, Any]:
    ensure_seeded()
    result = await send_telegram_summary_table(sub_filter=sub_filter)
    if not result.get("ok"):
        raise HTTPException(status_code=500, detail=result.get("error", "요약표 텔레그램 전송 실패"))
    return result


@app.get("/api/honey-top10")
async def get_honey_deals_top10(
    limit: int = Query(default=10, ge=1, le=20),
    max_min_bid_price: int = Query(default=settings.HONEY_TOP10_MAX_MIN_BID, ge=0),
    preferred_city: str = Query(default=settings.HONEY_TOP10_PREFERRED_CITY),
) -> Dict[str, Any]:
    ensure_seeded()
    text, _, ranked = build_honey_deals_top10_view(
        limit=limit,
        max_min_bid_price=max_min_bid_price,
        preferred_city=preferred_city,
    )
    return {
        "ok": True,
        "count": len(ranked),
        "formatted_text": text,
        "items": [
            {
                "rank": item.rank,
                "case_no": item.prop.case_no,
                "item_no": item.prop.item_no,
                "complex_name": item.complex_name,
                "address": item.prop.address,
                "households": item.households,
                "exclusive_area_m2": item.prop.exclusive_area_m2,
                "pyeong": item.pyeong,
                "appraisal_price": item.prop.appraisal_price,
                "min_bid_price": item.prop.min_bid_price,
                "min_bid_ratio_pct": item.min_bid_ratio_pct,
                "failed_count": item.prop.failed_count,
                "auction_date": item.prop.auction_date,
                "honey_score": item.honey_score,
                "transit_score": item.transit_score,
                "school_score": item.school_score,
                "transit_summary": item.location_intel.transit_summary if item.location_intel else "",
                "school_summary": item.location_intel.school_summary if item.location_intel else "",
                "station_name": item.location_intel.station_name if item.location_intel else "",
                "station_dist_m": item.location_intel.station_dist_m if item.location_intel else None,
                "nearest_elem_name": item.location_intel.nearest_elem_name if item.location_intel else "",
                "nearest_elem_dist_m": item.location_intel.nearest_elem_dist_m if item.location_intel else None,
                "is_chopuma": item.location_intel.is_chopuma if item.location_intel else False,
                "school_tier": item.location_intel.school_tier if item.location_intel else "",
                "academy_800m_count": item.location_intel.academy_800m_count if item.location_intel else 0,
                "reasons": item.reasons,
                "caution_note": item.caution_note,
            }
            for item in ranked
        ],
    }


@app.post("/api/telegram/send-honey-top10")
async def trigger_telegram_honey_top10(
    limit: int = Query(default=10, ge=1, le=20),
    max_min_bid_price: int = Query(default=settings.HONEY_TOP10_MAX_MIN_BID, ge=0),
    preferred_city: str = Query(default=settings.HONEY_TOP10_PREFERRED_CITY),
) -> Dict[str, Any]:
    ensure_seeded()
    result = await send_honey_deals_top10_alert(
        limit=limit,
        max_min_bid_price=max_min_bid_price,
        preferred_city=preferred_city,
    )
    if not result.get("ok"):
        raise HTTPException(
            status_code=500,
            detail=result.get("error", "꿀매물 TOP 10 텔레그램 전송 실패"),
        )
    return result


@app.post("/api/simulate-bid")
async def simulate_custom_bid(payload: BidSimulationRequest) -> Dict[str, Any]:
    ensure_seeded()
    norm_case = normalize_case_no(payload.case_no)
    prop = load_property_by_case_no(norm_case)
    if prop:
        return simulate_bid_for_property(prop, payload.bid_amount)
    hist_rec = load_winning_record_by_case_no(norm_case)
    if hist_rec:
        return simulate_custom_bid_on_history(hist_rec, payload.bid_amount)
    prop = get_or_analyze_property_by_case_no(norm_case)
    if prop:
        return simulate_bid_for_property(prop, payload.bid_amount)
    raise HTTPException(status_code=404, detail="해당 사건번호 매물을 찾을 수 없습니다.")


@app.post("/api/history/simulate")
async def simulate_historical_bid(payload: BidSimulationRequest) -> Dict[str, Any]:
    """과거 낙찰 매물에 대해 제시 입찰가 또는 사용자 희망가로 입찰 시 이득(순수익) 및 2등과의 차이 시뮬레이션"""
    ensure_seeded()
    history = load_winning_history()
    target = next((h for h in history if h.case_no == payload.case_no), None)
    if not target:
        raise HTTPException(status_code=404, detail="해당 사건번호 과거 낙찰 기록을 찾을 수 없습니다.")
    return simulate_custom_bid_on_history(target, payload.bid_amount, history)


@app.post("/api/history/record")
async def add_winning_bid_record(payload: NewWinningBidInput) -> Dict[str, Any]:
    ratio_appraisal = round((payload.winning_bid_price / payload.appraisal_price) * 100, 1)
    ratio_market = round((payload.winning_bid_price / payload.market_value_at_bid) * 100, 1)

    record = WinningBidRecord(
        case_no=payload.case_no,
        court_name=payload.court_name,
        property_type=payload.property_type,
        region_name=payload.region_name,
        exclusive_area_m2=payload.exclusive_area_m2,
        building_age_years=payload.building_age_years,
        is_redev_zone=payload.is_redev_zone,
        has_tenant=False,
        occupant_type="소유자",
        has_rights_defect=False,
        unpaid_mgmt_fee=payload.unpaid_mgmt_fee,
        failed_count=payload.failed_count,
        appraisal_price=payload.appraisal_price,
        min_bid_price=payload.min_bid_price,
        market_value_at_bid=payload.market_value_at_bid,
        official_price=payload.official_price,
        winning_bid_price=payload.winning_bid_price,
        second_bid_price=payload.second_bid_price,
        winning_bid_ratio_appraisal=ratio_appraisal,
        winning_bid_ratio_market=ratio_market,
        bidders_count=payload.bidders_count,
        sold_date=payload.sold_date,
    )
    updated_props = record_new_winning_bid(record)
    saved_rec = load_winning_record_by_case_no(record.case_no)
    return {
        "ok": True,
        "recorded_case_no": record.case_no,
        "winning_bid_ratio_appraisal": ratio_appraisal,
        "winning_bid_ratio_market": ratio_market,
        "suggested_optimal_bid": saved_rec.suggested_optimal_bid if saved_rec else 0,
        "suggested_optimal_net_profit": saved_rec.suggested_optimal_net_profit if saved_rec else 0,
        "actual_winner_net_profit": saved_rec.actual_winner_net_profit if saved_rec else 0,
        "gap_1st_to_2nd_price": saved_rec.gap_1st_to_2nd_price if saved_rec else 0,
        "recalculated_properties": len(updated_props),
    }


# ==============================================================================
# 서울·경기 전원주택/단독주택 경매 전용 API (텔레그램 자동전송 제외 · 수집은 collector 워커 전담)
# ==============================================================================


class CountryHouseSyncRequest(BaseModel):
    sido: Optional[str] = None  # "서울" | "경기" | None(전체)
    max_pages_per_sido: int = 30
    enrich_limit: int = 20
    skip_list_fetch: bool = False


class CountryHouseGeocodeItem(BaseModel):
    court_code: str
    case_no: str
    item_no: int = 1
    lat: float
    lng: float


class CountryHouseGeocodeBatchRequest(BaseModel):
    items: List[CountryHouseGeocodeItem]


class CountryHouseManualUpdateRequest(BaseModel):
    item_no: int = 1
    built_year: Optional[int] = None
    approval_date: Optional[str] = None
    structure_type: Optional[str] = None
    house_category: Optional[str] = None
    user_memo: Optional[str] = None
    lat: Optional[float] = None
    lng: Optional[float] = None


def _serialize_country_house(item: CountryHouseAuction) -> Dict[str, Any]:
    data = item.model_dump()
    data["building_pyeong"] = item.building_pyeong
    data["land_pyeong"] = item.land_pyeong
    data["residential_land_pyeong"] = item.residential_land_pyeong
    data["min_bid_ratio_pct"] = item.min_bid_ratio_pct
    data["thumbnail_url"] = (
        f"/api/country-houses/thumb/{item.thumbnail_file}" if item.thumbnail_file else None
    )
    return data


@app.get("/api/country-houses")
async def get_country_houses_endpoint(
    sido: Optional[str] = Query(default=None, description="시도 필터 (all / 서울 / 경기)"),
    sigungu: Optional[str] = Query(default=None, description="시군구 필터"),
    category: Optional[str] = Query(default=None, description="분류 필터 (all / 전원주택 / 타운하우스 / 단독주택 / 농가·기타주택)"),
    max_age_years: Optional[int] = Query(default=None, ge=0, description="최대 건물 경과 연수"),
    min_building_pyeong: Optional[float] = Query(default=None, ge=0, description="최소 건물 평수"),
    min_land_pyeong: Optional[float] = Query(default=None, ge=0, description="최소 대지/토지 평수"),
    max_price: Optional[int] = Query(default=None, ge=0, description="최대 최저매각가격(원)"),
    exclude_share: bool = Query(default=False, description="지분매각 제외 여부"),
    only_detail_fetched: bool = Query(default=False, description="상세정보 보강 완료 건만"),
    q: Optional[str] = Query(default=None, description="주소/사건번호/구조/메모 검색어"),
    sort_by: str = Query(
        default="country_first",
        description="정렬 (country_first / newest_built / auction_date / price_asc / price_desc / land_desc / building_desc / failed_desc)",
    ),
) -> Dict[str, Any]:
    all_items = load_country_houses()
    filtered = load_country_houses(
        sido=sido,
        sigungu=sigungu,
        category=category,
        max_age_years=max_age_years,
        min_building_pyeong=min_building_pyeong,
        min_land_pyeong=min_land_pyeong,
        max_price=max_price,
        exclude_share=exclude_share,
        only_detail_fetched=only_detail_fetched,
        search_query=q,
        sort_by=sort_by,
    )

    sigungu_by_sido: Dict[str, set[str]] = {"서울": set(), "경기": set()}
    for it in all_items:
        if "서울" in it.sido and it.sigungu:
            sigungu_by_sido["서울"].add(it.sigungu)
        elif "경기" in it.sido and it.sigungu:
            sigungu_by_sido["경기"].add(it.sigungu)

    return {
        "ok": True,
        "count": len(filtered),
        "total_count": len(all_items),
        "summary": {
            "total": len(all_items),
            "filtered": len(filtered),
            "country": sum(1 for x in all_items if x.house_category == "전원주택"),
            "townhouse": sum(1 for x in all_items if x.house_category == "타운하우스"),
            "detached": sum(1 for x in all_items if x.house_category == "단독주택"),
            "rural_other": sum(1 for x in all_items if x.house_category == "농가·기타주택"),
            "seoul": sum(1 for x in all_items if "서울" in x.sido),
            "gyeonggi": sum(1 for x in all_items if "경기" in x.sido),
            "detail_fetched": sum(1 for x in all_items if x.detail_fetched),
            "geocoded": sum(1 for x in all_items if x.lat is not None and x.lng is not None),
            "non_share": sum(1 for x in all_items if not x.is_share_auction),
        },
        "sigungu_options": {
            "서울": sorted(sigungu_by_sido["서울"]),
            "경기": sorted(sigungu_by_sido["경기"]),
        },
        "sync_state": get_country_house_sync_state(),
        "items": [_serialize_country_house(x) for x in filtered],
    }


@app.get("/api/country-houses/sync-status")
async def get_country_house_sync_status() -> Dict[str, Any]:
    return {
        "ok": True,
        "sync_state": get_country_house_sync_state(),
        "total_count": count_country_houses(),
    }


@app.post("/api/country-houses/sync")
async def trigger_country_house_sync_endpoint(
    payload: Optional[CountryHouseSyncRequest] = None,
) -> Dict[str, Any]:
    """서울·경기 전원주택 경매 수집을 수집기 워커(`collector_jobs`)에 트리거합니다."""
    req = payload or CountryHouseSyncRequest()
    job, created = trigger_country_house_sync(
        sido=req.sido,
        max_pages_per_sido=req.max_pages_per_sido,
        enrich_limit=req.enrich_limit,
        skip_list_fetch=req.skip_list_fetch,
        requested_by="web",
    )
    return {
        "ok": True,
        "started": created,
        "already_running": not created,
        "job_id": job.id,
        "sync_state": get_country_house_sync_state(),
    }


@app.get("/api/country-houses/{court_code}/{case_no}/ai-text")
async def get_country_house_ai_discussion_text(
    court_code: str,
    case_no: str,
    item_no: int = Query(default=1, ge=1),
    include_prompt: bool = Query(
        default=True,
        description="제미나이 등 생성형 AI 전원주택 전문 토론 프롬프트 포함 여부",
    ),
    strategies: Optional[str] = Query(
        default=None,
        description="선택된 자금 유동성 전략 ID 목록(콤마 구분)",
    ),
    available_cash: Optional[int] = Query(
        default=None,
        description="사용자 보유 가용 현금(원)",
    ),
) -> Dict[str, Any]:
    """전원주택/단독주택 경매 물건을 제미나이(Gemini) 등 생성형 AI와 토론하기 좋은 구조화된 텍스트로 반환합니다."""
    item = get_country_house(court_code, case_no, item_no)
    if not item:
        raise HTTPException(status_code=404, detail="해당 전원주택 물건을 찾을 수 없습니다.")
    text = build_country_house_ai_discussion_text(
        item=item,
        include_prompt=include_prompt,
        strategies=strategies,
        available_cash=available_cash,
    )
    return {
        "ok": True,
        "court_code": item.court_code,
        "case_no": item.case_no,
        "item_no": item.item_no,
        "house_category": item.house_category,
        "address": item.jibun_address or item.road_address,
        "appraisal_price": item.appraisal_price,
        "min_bid_price": item.min_bid_price,
        "detail_fetched": item.detail_fetched,
        "include_prompt": include_prompt,
        "char_count": len(text),
        "text": text,
    }


@app.post("/api/country-houses/{court_code}/{case_no}/enrich")
async def enrich_single_country_house(
    court_code: str,
    case_no: str,
    item_no: int = Query(default=1, ge=1),
) -> Dict[str, Any]:
    """단일 전원주택 물건의 법원경매 상세정보 보강을 수집기 워커에 트리거합니다."""
    existing = get_country_house(court_code, case_no, item_no)
    if not existing:
        raise HTTPException(status_code=404, detail="해당 전원주택 물건을 찾을 수 없습니다.")
    job, _ = await asyncio.to_thread(
        trigger_country_house_enrich,
        court_code=court_code,
        case_no=case_no,
        item_no=item_no,
        requested_by="web",
        wait_for_completion=True,
    )
    if job.status != JOB_STATUS_DONE and not get_collector_health()["worker_alive"]:
        try:
            job = await asyncio.to_thread(execute_job_inline_if_worker_offline, job)
        except Exception:
            raise HTTPException(status_code=502, detail="법원경매 상세정보 조회에 실패했습니다. 잠시 후 다시 시도해주세요.")

    saved = get_country_house(court_code, case_no, item_no) or existing
    if job.status == JOB_STATUS_DONE:
        return {"ok": True, "job_id": job.id, "item": _serialize_country_house(saved)}
    return {
        "ok": True,
        "queued": True,
        "job_id": job.id,
        "job_status": job.status,
        "item": _serialize_country_house(saved),
    }


@app.post("/api/country-houses/geocode-cache")
async def cache_country_house_geocodes(payload: CountryHouseGeocodeBatchRequest) -> Dict[str, Any]:
    """브라우저 카카오맵 지오코더로 얻은 WGS84 좌표를 DB에 캐싱합니다."""
    saved = 0
    for it in payload.items[:100]:
        if 33.0 <= it.lat <= 39.0 and 124.0 <= it.lng <= 132.0:
            if update_country_house_coords(it.court_code, it.case_no, it.item_no, it.lat, it.lng):
                saved += 1
    return {"ok": True, "saved": saved}


@app.patch("/api/country-houses/{court_code}/{case_no}")
async def update_country_house_endpoint(
    court_code: str,
    case_no: str,
    payload: CountryHouseManualUpdateRequest,
) -> Dict[str, Any]:
    """연식/사용승인일/주구조/분류/메모/좌표 수동 보정."""
    updated = update_country_house_manual(
        court_code=court_code,
        case_no=case_no,
        item_no=payload.item_no,
        built_year=payload.built_year,
        approval_date=payload.approval_date,
        structure_type=payload.structure_type,
        house_category=payload.house_category,
        user_memo=payload.user_memo,
        lat=payload.lat,
        lng=payload.lng,
    )
    if not updated:
        raise HTTPException(status_code=404, detail="해당 전원주택 물건을 찾을 수 없습니다.")
    return {"ok": True, "item": _serialize_country_house(updated)}


@app.get("/api/country-houses/thumb/{filename}")
async def get_country_house_thumbnail(filename: str) -> FileResponse:
    """저장된 법원경매 대표 외관 썸네일 이미지를 반환합니다."""
    safe_name = Path(filename).name
    if safe_name != filename or not safe_name.lower().endswith((".jpg", ".jpeg", ".png")):
        raise HTTPException(status_code=400, detail="잘못된 파일명입니다.")
    fpath = settings.COUNTRY_HOUSE_THUMBS_DIR / safe_name
    if not fpath.is_file():
        raise HTTPException(status_code=404, detail="썸네일 파일이 없습니다.")
    return FileResponse(fpath, media_type="image/jpeg")


def _classify_property_type_group(raw_type: str) -> str:
    """건물/물건 종류를 지도 마커 색상 그룹으로 표준화합니다."""
    t = (raw_type or "").strip()
    if "주상복합" in t:
        return "주상복합"
    if "아파트" in t:
        return "아파트"
    if "오피스텔" in t:
        return "오피스텔"
    if any(k in t for k in ("빌라", "다세대", "연립", "도시형")):
        return "빌라·다세대"
    if any(k in t for k in ("단독", "다가구", "전원", "타운", "농가")):
        return "단독·전원주택"
    if any(k in t for k in ("숙박", "생활형", "레지던스", "호텔", "모텔")):
        return "숙박·레지던스"
    if any(k in t for k in ("상가", "근린", "업무", "지식산업", "점포", "공장", "창고")):
        return "상가·근린"
    return "토지·기타"


@app.get("/api/map/properties")
async def get_all_map_properties(
    exclude_share_sale: bool = Query(default=True, description="지분매각(EXCLUDED_SHARE_SALE) 물건 지도 제외 여부"),
    exclude_closed: bool = Query(default=True, description="낙찰·종료·취하·기일경과 물건 지도 제외 여부"),
) -> Dict[str, Any]:
    """전체 경매 매물(auction_properties)을 건물 타입 분류 및 캐시된 지도 좌표와 함께 반환합니다. (기본: 지분매각·종료/낙찰·기일경과 제외)"""
    props = load_all_properties()
    coords_map = load_property_coords_map()
    today_str = date.today().isoformat()

    items: List[Dict[str, Any]] = []
    type_counts: Dict[str, int] = {}
    geocoded_count = 0
    excluded_share_count = 0
    excluded_closed_count = 0

    for p in props:
        if exclude_share_sale and (
            p.is_share_sale
            or p.is_share_auction
            or p.filter_status == "EXCLUDED_SHARE_SALE"
        ):
            excluded_share_count += 1
            continue
        is_closed = is_auction_closed_or_expired(
            p.status, p.auction_date, p.winning_bid_price, today_str=today_str
        )
        if exclude_closed and is_closed:
            excluded_closed_count += 1
            continue
        court_code = p.court_code or ""
        lat, lng = coords_map.get((court_code, p.case_no, int(p.item_no)), (None, None))
        if lat is None and lng is None:
            # court_code 불일치 대비 case_no+item_no fallback 조회
            for (cc, cn, ino), val in coords_map.items():
                if cn == p.case_no and ino == int(p.item_no) and val[0] is not None:
                    lat, lng = val
                    break
        if lat is not None and lng is not None:
            geocoded_count += 1

        type_group = _classify_property_type_group(p.property_type)
        type_counts[type_group] = type_counts.get(type_group, 0) + 1
        ratio_pct = round((p.min_bid_price / p.appraisal_price) * 100) if p.appraisal_price > 0 else 0
        pyeong = round(p.exclusive_area_m2 / 3.3058, 1) if p.exclusive_area_m2 > 0 else 0.0
        st_info = find_nearest_subway_station(lat, lng)

        items.append(
            {
                "court_code": court_code,
                "court_name": p.court_name,
                "case_no": p.case_no,
                "item_no": int(p.item_no),
                "property_type": p.property_type,
                "type_group": type_group,
                "address": p.address,
                "clean_address": clean_address_for_kakao(p.address),
                "kakao_map_url": format_kakao_map_url(p.address),
                "exclusive_area_m2": p.exclusive_area_m2,
                "pyeong": pyeong,
                "appraisal_price": p.appraisal_price,
                "min_bid_price": p.min_bid_price,
                "min_bid_ratio_pct": ratio_pct,
                "optimal_bid": p.recommendation.optimal_bid if p.recommendation else 0,
                "conservative_bid": p.recommendation.conservative_bid if p.recommendation else 0,
                "estimated_market_value": p.recommendation.estimated_market_value if p.recommendation else 0,
                "expected_net_profit": p.recommendation.expected_net_profit if p.recommendation else 0,
                "auction_date": p.auction_date,
                "failed_count": p.failed_count,
                "status": p.status,
                "winning_bid_price": p.winning_bid_price,
                "is_attractive": p.is_attractive,
                "attractiveness_score": p.attractiveness_score,
                "is_share_auction": p.is_share_auction,
                "is_share_sale": p.is_share_sale,
                "filter_status": p.filter_status,
                "has_tenant": p.has_tenant,
                "has_rights_defect": p.has_rights_defect,
                "occupant_type": p.occupant_type,
                "household_count": p.bdsplanet.household_count if p.bdsplanet else 0,
                "built_year": p.bdsplanet.built_year if p.bdsplanet else 0,
                "building_age_years": p.bdsplanet.building_age_years if p.bdsplanet else 0,
                "is_redev_zone": p.asil.is_redev_zone if p.asil else False,
                "can_zero_gap_invest": p.official_price.can_zero_gap_invest if p.official_price else False,
                "is_station_area": bool(st_info and st_info["is_station_area"]),
                "is_super_station_area": bool(st_info and st_info["is_super_station_area"]),
                "nearest_station_name": st_info["station_name"] if st_info else "",
                "nearest_station_lines": st_info["station_line_summary"] if st_info else "",
                "nearest_station_distance_m": st_info["station_distance_m"] if st_info else None,
                "nearest_station_walk_min": st_info["station_walk_min"] if st_info else None,
                "station_badge": st_info["station_badge"] if st_info else "",
                "lat": lat,
                "lng": lng,
            }
        )

    return {
        "ok": True,
        "summary": {
            "total": len(items),
            "geocoded": geocoded_count,
            "station_area": sum(1 for x in items if x["is_station_area"]),
            "excluded_share_sale": excluded_share_count,
            "excluded_closed": excluded_closed_count,
            "attractive": sum(1 for x in items if x["is_attractive"]),
            "active": sum(
                1
                for x in items
                if not is_auction_closed_or_expired(
                    x["status"], x["auction_date"], x["winning_bid_price"], today_str=today_str
                )
            ),
            "type_counts": type_counts,
        },
        "items": items,
    }


@app.post("/api/map/sync-status")
async def sync_map_auction_statuses() -> Dict[str, Any]:
    """대법원 공식 경매 상태 동기화를 수집기 워커(`collector_jobs`)에 트리거합니다."""
    job, created = trigger_status_sync(enable_network=True, requested_by="web")
    return {
        "ok": True,
        "queued": True,
        "created": created,
        "job_id": job.id,
        "job_status": job.status,
        "message": (
            f"수집기 워커에 대법원 상태 동기화를 요청했습니다 (Job #{job.id})"
            if created
            else f"대법원 상태 동기화가 이미 진행 중입니다 (Job #{job.id})"
        ),
    }


class LiveAuctionSyncRequest(BaseModel):
    min_failed_count: int = 1


@app.post("/api/auctions/sync-live")
async def trigger_live_auction_sync(
    req: LiveAuctionSyncRequest = LiveAuctionSyncRequest(),
) -> Dict[str, Any]:
    """서울·경기 진행중 주거용 경매 실시간 수집을 수집기 워커(`collector_jobs`)에 트리거합니다."""
    job, created = trigger_residential_sync(
        min_failed_count=max(0, req.min_failed_count),
        requested_by="web",
    )
    return {
        "ok": True,
        "already_running": not created,
        "job_id": job.id,
        "sync_state": get_residential_sync_state(),
    }


@app.get("/api/auctions/sync-live/status")
async def get_live_auction_sync_status() -> Dict[str, Any]:
    return {"ok": True, "sync_state": get_residential_sync_state()}


@app.get("/api/curated/properties")
async def get_curated_good_properties() -> Dict[str, Any]:
    """
    ⭐ 추천·유망 매물 큐레이션 탭 전용 API:
    - 지분매각(EXCLUDED_SHARE_SALE) 및 낙찰·종료·기일경과 물건을 원천 제외하고
    - 현재 입찰 가능한 서울·경기 활성 매물에 등급(S/A/B), 할인율, D-day, 핵심 매력 태그를 부여해 반환합니다.
    """
    props = load_all_properties(attractive_only=False)
    coords_map = load_property_coords_map()
    today_dt = date.today()
    today_str = today_dt.isoformat()

    items: List[Dict[str, Any]] = []
    counts = {
        "total": 0,
        "top_clean": 0,
        "deep_discount": 0,
        "zero_gap": 0,
        "large_apt": 0,
        "station_area": 0,
        "seoul": 0,
        "gyeonggi": 0,
        "soon_14d": 0,
    }

    for p in props:
        if p.is_share_sale or p.is_share_auction or p.filter_status == "EXCLUDED_SHARE_SALE":
            continue
        if is_auction_closed_or_expired(p.status, p.auction_date, p.winning_bid_price, today_str=today_str):
            continue

        ratio_pct = round((p.min_bid_price / p.appraisal_price) * 100, 1) if p.appraisal_price > 0 else 100.0
        discount_pct = round(max(0.0, 100.0 - ratio_pct), 1)
        pyeong = round(p.exclusive_area_m2 / 3.3058, 1) if p.exclusive_area_m2 > 0 else 0.0
        type_group = _classify_property_type_group(p.property_type)
        is_seoul = "서울" in (p.address or "")
        is_gyeonggi = "경기" in (p.address or "")
        # 초다회 유찰(5회+ 또는 감정가 38% 미만)은 선순위 임차인·유치권·재매각 함정 가능성이 매우 높아 S/A 추천에서 자동 제외
        is_extreme_trap = (p.failed_count >= 5) or (ratio_pct < 38.0)
        is_clean = (not p.has_rights_defect) and (not p.has_tenant) and p.assumed_rights_amount == 0 and (not is_extreme_trap)
        is_deep_discount = (not is_extreme_trap) and (not p.has_rights_defect) and ((ratio_pct <= 66.0) or (2 <= p.failed_count <= 4))
        hug_126 = int(p.official_price.jeonse_insurance_limit or 0) if p.official_price else 0
        is_zero_gap = bool(
            (p.official_price and p.official_price.can_zero_gap_invest)
            or (is_clean and 0 < p.min_bid_price <= 200_000_000 and hug_126 >= p.min_bid_price)
        )
        hh = int(p.bdsplanet.household_count or 0) if p.bdsplanet else 0
        is_large_apt = ("아파트" in p.property_type or "주상복합" in p.property_type) and hh >= settings.LARGE_APT_MIN_HOUSEHOLDS

        d_day: Optional[int] = None
        try:
            if p.auction_date and len(p.auction_date) >= 10:
                d_day = (date.fromisoformat(p.auction_date[:10]) - today_dt).days
        except ValueError:
            d_day = None
        is_soon_14d = d_day is not None and 0 <= d_day <= 30

        # 종합 큐레이션 등급 (S / A / B / C) — 실전 경매 스윗스팟(1~4회 유찰, 권리 깨끗) 중심 엄선
        score = int(p.attractiveness_score or 0)
        is_apt_like = type_group in ("아파트", "주상복합")
        if is_extreme_trap or p.has_rights_defect:
            grade = "C"
        elif is_clean and is_apt_like and (1 <= p.failed_count <= 3) and (48.0 <= ratio_pct <= 82.0) and (p.is_attractive and score >= 80):
            grade = "S"
        elif is_clean and (1 <= p.failed_count <= 4) and (40.0 <= ratio_pct <= 84.0) and (score >= 76 or (is_apt_like and score >= 70)):
            grade = "A"
        else:
            grade = "B"

        # 핵심 매력 포인트 태그 생성
        highlights: List[str] = []
        if is_extreme_trap:
            highlights.append(f"⚠️ {p.failed_count}회 초다회유찰 (권리·임차인 정밀확인)")
        elif p.failed_count >= 2:
            highlights.append(f"🔥 {p.failed_count}회 유찰 (-{int(round(discount_pct))}%)")
        elif p.failed_count == 1:
            highlights.append(f"📉 1회 유찰 (-{int(round(discount_pct))}%)")
        if is_clean:
            highlights.append("✅ 권리·비고 깨끗")
        elif p.has_rights_defect:
            highlights.append("⚠️ 비고/권리 확인필요")
        if is_zero_gap:
            highlights.append("💎 126% 무피·소액")
        if is_large_apt:
            highlights.append(f"🏙 {hh:,}세대 대단지")
        if p.asil and p.asil.is_redev_zone:
            highlights.append("🚧 재개발구역")
        if is_soon_14d and d_day is not None:
            highlights.append(f"⏰ D-{d_day}")

        lat, lng = coords_map.get((p.court_code or "", p.case_no, int(p.item_no)), (None, None))
        if lat is None and lng is None:
            for (_cc, cn, ino), val in coords_map.items():
                if cn == p.case_no and ino == int(p.item_no) and val[0] is not None:
                    lat, lng = val
                    break
        st_info = find_nearest_subway_station(lat, lng)
        is_station_area = bool(st_info and st_info["is_station_area"])
        if is_station_area and st_info:
            highlights.append(f"🚇 {st_info['station_name']} {st_info['station_distance_m']}m")

        counts["total"] += 1
        if grade in ("S", "A"):
            counts["top_clean"] += 1
        if is_deep_discount:
            counts["deep_discount"] += 1
        if is_zero_gap:
            counts["zero_gap"] += 1
        if is_large_apt:
            counts["large_apt"] += 1
        if is_station_area:
            counts["station_area"] += 1
        if is_seoul:
            counts["seoul"] += 1
        if is_gyeonggi:
            counts["gyeonggi"] += 1
        if is_soon_14d:
            counts["soon_14d"] += 1

        items.append(
            {
                "court_code": p.court_code,
                "court_name": p.court_name,
                "case_no": p.case_no,
                "item_no": int(p.item_no),
                "property_type": p.property_type,
                "type_group": type_group,
                "address": p.address,
                "clean_address": clean_address_for_kakao(p.address),
                "kakao_map_url": format_kakao_map_url(p.address),
                "exclusive_area_m2": p.exclusive_area_m2,
                "pyeong": pyeong,
                "appraisal_price": p.appraisal_price,
                "min_bid_price": p.min_bid_price,
                "min_bid_ratio_pct": ratio_pct,
                "discount_pct": discount_pct,
                "optimal_bid": p.recommendation.optimal_bid if p.recommendation else 0,
                "conservative_bid": p.recommendation.conservative_bid if p.recommendation else 0,
                "expected_net_profit": p.recommendation.expected_net_profit if p.recommendation else 0,
                "failed_count": p.failed_count,
                "auction_date": p.auction_date,
                "d_day": d_day,
                "status": p.status,
                "is_attractive": p.is_attractive,
                "attractiveness_score": score,
                "grade": grade,
                "is_clean": is_clean,
                "has_rights_defect": p.has_rights_defect,
                "has_tenant": p.has_tenant,
                "base_right_info": p.base_right_info,
                "household_count": hh,
                "is_large_apt": is_large_apt,
                "is_deep_discount": is_deep_discount,
                "is_zero_gap": is_zero_gap,
                "is_station_area": is_station_area,
                "is_super_station_area": bool(st_info and st_info["is_super_station_area"]),
                "nearest_station_name": st_info["station_name"] if st_info else "",
                "nearest_station_lines": st_info["station_line_summary"] if st_info else "",
                "nearest_station_distance_m": st_info["station_distance_m"] if st_info else None,
                "nearest_station_walk_min": st_info["station_walk_min"] if st_info else None,
                "station_badge": st_info["station_badge"] if st_info else "",
                "is_seoul": is_seoul,
                "is_gyeonggi": is_gyeonggi,
                "is_soon_14d": is_soon_14d,
                "highlights": highlights,
                "lat": lat,
                "lng": lng,
            }
        )

    # 기본 정렬: S/A등급 우선 -> 아파트·주상복합 우선 -> 매력점수 높은순 -> 서울 우선 -> 매각기일 임박순
    grade_rank = {"S": 0, "A": 1, "B": 2, "C": 3}
    items.sort(
        key=lambda x: (
            grade_rank.get(x["grade"], 9),
            0 if x["type_group"] in ("아파트", "주상복합") else 1,
            -x["attractiveness_score"],
            0 if x["is_seoul"] else 1,
            x["auction_date"] or "9999-12-31",
        )
    )

    return {
        "ok": True,
        "counts": counts,
        "sync_state": get_residential_sync_state(),
        "items": items,
    }


@app.post("/api/map/properties/geocode-cache")
async def cache_all_map_property_geocodes(payload: CountryHouseGeocodeBatchRequest) -> Dict[str, Any]:
    """전체 경매 매물 지도의 브라우저 지오코딩 좌표를 DB에 캐싱합니다."""
    saved = 0
    for it in payload.items[:100]:
        if 33.0 <= it.lat <= 39.0 and 124.0 <= it.lng <= 132.0:
            if update_property_coords(it.court_code, it.case_no, it.item_no, it.lat, it.lng):
                saved += 1
    return {"ok": True, "saved": saved}



