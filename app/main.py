from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Optional
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from app.analyzer import (
    DEFAULT_FUNDING_STRATEGIES,
    FUNDING_STRATEGY_CATALOG,
    build_ai_discussion_text,
    build_bulk_ai_discussion_text,
    evaluate_funding_strategies,
    parse_strategy_list,
    simulate_bid_for_property,
    simulate_custom_bid_on_history,
)
from app.config import settings
from app.database import (
    ensure_seeded,
    get_or_analyze_property_by_case_no,
    get_watchlist_pool_item,
    load_all_properties,
    load_case_search_history,
    load_property_by_case_no,
    load_watchlist_pool,
    load_winning_history,
    load_winning_record_by_case_no,
    record_new_winning_bid,
    reverify_and_sync_all_stored_properties,
    save_pipeline_results,
    screen_and_sync_watchlist_pool,
    sync_searched_cases_auction_status,
    update_searched_case_outcome,
    update_watchlist_pool_status,
)
from app.models import (
    AuctionProperty,
    CaseSearchHistoryRecord,
    WatchlistPoolItem,
    WinningBidRecord,
)
from app.screener import (
    SafePropertyScreener,
    ScreeningConfig,
    format_watchlist_alert_message,
)
from app.scrapers.parsers import normalize_case_no
from app.scrapers.pipeline import (
    build_pipeline_execution_steps,
    run_scraping_and_analysis_pipeline,
)
import asyncio
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from app.telegram_notifier import (
    bot_poller,
    format_eok_man,
    send_telegram_case_analysis,
    send_telegram_report,
    send_telegram_summary_table,
    send_watchlist_new_items_alert,
)
from app.weekly_job import run_weekly_scrape_and_notify

app = FastAPI(
    title=settings.PROJECT_NAME,
    version=settings.VERSION,
    description="경매 매력매물(임차인無·소유자거주·권리하자無·미납관리비검증) 필터링 + 6대 부동산 사이트 교차분석 + 낙찰가 추적 및 입찰가 추천 서버",
)

scheduler = AsyncIOScheduler()

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
templates.env.filters["eok_man"] = format_eok_man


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
    unpaid_mgmt_fee: Optional[int] = None
    is_redev_zone: Optional[bool] = None
    built_year: Optional[int] = None
    total_floors: Optional[int] = None
    strategies: Optional[List[str]] = None
    available_cash: Optional[int] = None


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
    outcome_note: Optional[str] = None


@app.on_event("startup")
async def startup_event() -> None:
    ensure_seeded()
    asyncio.create_task(bot_poller.start())
    if not scheduler.running:
        scheduler.add_job(
            run_weekly_scrape_and_notify,
            CronTrigger(day_of_week="mon", hour=9, minute=0),
            id="weekly_auction_scrape_notify",
            replace_existing=True,
            kwargs={"trigger_source": "apscheduler_weekly"},
        )
        scheduler.start()


@app.get("/api/cron/status")
async def get_cron_status() -> Dict[str, Any]:
    job = scheduler.get_job("weekly_auction_scrape_notify")
    return {
        "scheduler_running": scheduler.running,
        "job_id": job.id if job else None,
        "cron_expression": "0 9 * * 1 (매주 월요일 09:00)",
        "next_run_time": str(job.next_run_time) if job else None,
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
    summary_rows = build_summary_rows(all_props, history)
    searched_sold_count = sum(1 for s in search_history if s.winning_bid_price or s.current_status == "낙찰")
    searched_active_count = len(search_history) - searched_sold_count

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

    return templates.TemplateResponse(
        request=request,
        name="index.html",
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
            "Expires": "0",
        },
        context={
            "all_props": all_props,
            "attractive_props": attractive_props,
            "rejected_props": rejected_props,
            "history": history,
            "search_history": search_history,
            "summary_rows": summary_rows,
            "stats": {
                "total_count": len(all_props),
                "attractive_count": len(attractive_props),
                "rejected_count": len(rejected_props),
                "zero_gap_count": zero_gap_count,
                "redev_count": redev_count,
                "history_count": len(history),
                "search_history_count": len(search_history),
                "searched_sold_count": searched_sold_count,
                "searched_active_count": searched_active_count,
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
    prop = get_or_analyze_property_by_case_no(case_no, overrides=overrides)
    liquidity = evaluate_funding_strategies(
        prop, strategies=strategies, available_cash=available_cash
    )
    text = build_ai_discussion_text(
        prop,
        include_prompt=include_prompt,
        strategies=strategies,
        available_cash=available_cash,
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
        "include_prompt": include_prompt,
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
        "unpaid_mgmt_fee": payload.unpaid_mgmt_fee,
        "is_redev_zone": payload.is_redev_zone,
        "built_year": payload.built_year,
        "total_floors": payload.total_floors,
    }
    prop = get_or_analyze_property_by_case_no(
        payload.case_no,
        overrides=overrides,
        force_reanalyze=payload.force_reanalyze,
    )
    tg_result: Optional[Dict[str, Any]] = None
    if payload.send_telegram:
        tg_result = await send_telegram_case_analysis(prop.case_no)

    liquidity = evaluate_funding_strategies(
        prop,
        strategies=payload.strategies,
        available_cash=payload.available_cash,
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
    sold_cnt = sum(1 for r in records if r.winning_bid_price or r.current_status == "낙찰")
    return {
        "ok": True,
        "count": len(records),
        "sold_count": sold_cnt,
        "active_count": len(records) - sold_cnt,
        "items": [r.model_dump() for r in records],
    }


@app.post("/api/search-history/sync")
async def sync_case_search_history_endpoint(
    payload: Optional[SearchHistorySyncRequest] = None,
) -> Dict[str, Any]:
    """
    검색 히스토리에 등록된 전체 사건(또는 특정 사건번호)의 이후 경매 진행 현황(추가 유찰, 최저가 변경, 매각기일, 낙찰 결과)을
    재수집·동기화하여 업데이트하고 최신 목록을 반환합니다.
    """
    ensure_seeded()
    req = payload or SearchHistorySyncRequest()
    records = sync_searched_cases_auction_status(
        case_no=req.case_no,
        item_no=req.item_no,
        enable_network=req.enable_network,
    )
    sold_cnt = sum(1 for r in records if r.winning_bid_price or r.current_status == "낙찰")
    return {
        "ok": True,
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
        outcome_note=payload.outcome_note,
    )
    return {
        "ok": True,
        "record": updated.model_dump(),
    }


@app.post("/api/scrape")
async def trigger_scrape_and_analyze(send_telegram: bool = False) -> Dict[str, Any]:
    props, history = run_scraping_and_analysis_pipeline()
    save_pipeline_results(props, history)
    all_synced = reverify_and_sync_all_stored_properties(enable_network=True)
    searched_synced = sync_searched_cases_auction_status(enable_network=True)
    watchlist_sync = screen_and_sync_watchlist_pool(all_synced)
    history = load_winning_history()
    attractive = [p for p in all_synced if p.is_attractive]

    tg_result: Optional[Dict[str, Any]] = None
    watchlist_alert: Optional[Dict[str, Any]] = None
    if send_telegram:
        tg_result = await send_telegram_report(attractive, history)
        if watchlist_sync["new_items"]:
            watchlist_alert = await send_watchlist_new_items_alert(watchlist_sync["new_items"])

    return {
        "ok": True,
        "total_scraped": len(all_synced),
        "attractive_count": len(attractive),
        "watchlist_safe_count": watchlist_sync["safe_count"],
        "watchlist_new_count": watchlist_sync["new_count"],
        "history_count": len(history),
        "search_history_count": len(searched_synced),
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

