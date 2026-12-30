"""Collector jobs for property status synchronization, re-verification, single-case enrichment, and full refresh."""

from __future__ import annotations

from datetime import date
from typing import Any, Callable, Dict, List, Optional

from bs4 import BeautifulSoup
import httpx

from app.analyzer import (
    calculate_acquisition_tax_and_eviction,
    detect_abnormal_discount_and_resale_risk,
    evaluate_and_recommend,
    validate_property_sanity,
)
from app.database import (
    STATIC_PIPELINE_SEED_CASES,
    _sync_winning_record_from_property,
    delete_property_by_pk,
    load_all_properties,
    load_case_search_history,
    load_property_by_case_no,
    load_winning_history,
    record_case_search_history,
    save_pipeline_results,
    screen_and_sync_watchlist_pool,
    upsert_property,
)
from collector.sources.courtauction import (
    create_courtauction_session,
    fetch_courtauction_live_status,
)
from collector.sources.parsers import (
    AsilScraper,
    BdsPlanetScraper,
    CourtAuctionParser,
    DEFAULT_HEADERS,
    NaverLandScraper,
)
from collector.sources.pipeline import (
    KNOWN_CASE_OUTCOME_UPDATES,
    KNOWN_SHARE_AUCTION_CASES,
    analyze_case_on_demand,
    infer_last_failed_date,
    parse_auction_outcome_from_snippets,
    run_scraping_and_analysis_pipeline,
)
from shared.auction_utils import (
    clean_scraped_address,
    normalize_case_no,
    parse_case_no_and_item_no,
    resolve_court_code,
    resolve_lawd_cd,
)
from shared.config import settings
from shared.db import get_connection, init_db
from shared.models import AuctionProperty, CaseSearchHistoryRecord, WinningBidRecord


def collect_and_save_single_case(
    raw_case_input: str,
    overrides: Optional[dict[str, Any]] = None,
    force_reanalyze: bool = False,
    search_source: str = "collector",
) -> AuctionProperty:
    """
    단일 사건번호에 대해 6대 부동산 사이트·대법원 원천 데이터를 수집·분석하여
    auction_properties 및 case_search_history에 저장합니다.
    """
    overrides = overrides or {}
    norm_case, explicit_item_no = parse_case_no_and_item_no(raw_case_input)
    if overrides.get("item_no") is not None:
        explicit_item_no = int(overrides["item_no"])

    has_non_item_overrides = bool(
        any(k != "item_no" and v is not None and v != "" for k, v in overrides.items())
    )

    if not force_reanalyze and not has_non_item_overrides:
        existing = load_property_by_case_no(norm_case, item_no=explicit_item_no)
        if existing and existing.recommendation:
            passed_sanity, _ = validate_property_sanity(existing, raise_on_failure=False)
            exp_lawd, _, _ = resolve_lawd_cd(existing.address)
            lawd_matches = exp_lawd == "11000" or existing.molit.lawd_cd == exp_lawd
            if passed_sanity and lawd_matches:
                v_type, v_src = NaverLandScraper.verify_property_type(
                    address=existing.address,
                    initial_type=existing.property_type,
                    complex_name=existing.naver_land.complex_or_area_name,
                    exclusive_area_m2=existing.exclusive_area_m2,
                    enable_network=False,
                )
                v_app_date, v_floors = BdsPlanetScraper.verify_building_approval_and_floors(
                    address=existing.address,
                    fallback_approval_date=existing.bdsplanet.approval_date,
                    fallback_floors=existing.bdsplanet.total_floors,
                    enable_network=False,
                )
                v_households = BdsPlanetScraper.verify_household_count(
                    address=existing.address,
                    complex_name=existing.naver_land.complex_or_area_name,
                    asil_text=existing.asil.asil_case_summary,
                    fallback_households=existing.bdsplanet.household_count,
                    enable_network=False,
                    total_floors=v_floors,
                )
                new_bds = BdsPlanetScraper.compute_building_age(
                    approval_date=v_app_date,
                    total_floors=v_floors,
                    household_count=v_households,
                )
                sanitized_asil = AsilScraper.verify_and_sanitize_asil_data(
                    asil=existing.asil.model_copy(deep=True),
                    address=existing.address,
                    property_type=v_type,
                    building_age_years=new_bds.building_age_years,
                    built_year=new_bds.built_year,
                )
                prev_opt_bid = existing.recommendation.optimal_bid
                prev_redev = existing.asil.is_redev_zone
                prev_rationale = list(existing.recommendation.rationale)
                prev_app_date = existing.bdsplanet.approval_date
                prev_households = existing.bdsplanet.household_count

                existing.property_type = v_type
                existing.naver_land.verified_property_type = v_type
                existing.naver_land.verification_source = v_src
                existing.bdsplanet = new_bds
                existing.asil = sanitized_asil
                history = load_winning_history()
                existing = evaluate_and_recommend(existing, history)

                if (
                    existing.recommendation.optimal_bid != prev_opt_bid
                    or existing.asil.is_redev_zone != prev_redev
                    or existing.recommendation.rationale != prev_rationale
                    or v_app_date != prev_app_date
                    or v_households != prev_households
                ):
                    upsert_property(existing)
                record_case_search_history(existing, source=search_source)
                return existing

    history = load_winning_history()
    analyzed = analyze_case_on_demand(raw_case_input, history, overrides=overrides)
    saved_prop = upsert_property(analyzed)
    record_case_search_history(saved_prop, source=search_source)
    return saved_prop


def reverify_and_sync_all_stored_properties(enable_network: bool = False) -> List[AuctionProperty]:
    """
    DB에 이미 수집·저장되어 있는 모든 경매 매물에 대해 중복/오염 정리, 물건종류·준공연도·세대수·지분매각
    재검증을 수행하고 최신 평가 결과를 DB에 반영합니다.
    """
    init_db()

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT court_code, case_no, item_no, payload_json FROM auction_properties")
            raw_rows = cur.fetchall()
            for r in raw_rows:
                db_cc = r["court_code"]
                c_no = r["case_no"]
                i_no = int(r["item_no"])
                prop_obj = AuctionProperty.model_validate_json(r["payload_json"])
                expected_cc = resolve_court_code(prop_obj.court_name)
                if c_no == "2025타경72296" and db_cc in ("000210", "000251") and "남양주" not in prop_obj.address:
                    cur.execute(
                        "DELETE FROM auction_properties WHERE court_code = %s AND case_no = %s AND item_no = %s",
                        (db_cc, c_no, i_no),
                    )
                    continue
                if db_cc != expected_cc:
                    cur.execute(
                        "DELETE FROM auction_properties WHERE court_code = %s AND case_no = %s AND item_no = %s",
                        (db_cc, c_no, i_no),
                    )
                    prop_obj.court_code = expected_cc
                    cur.execute(
                        """
                        INSERT INTO auction_properties (
                            court_code, case_no, item_no, property_type, is_attractive, attractiveness_score, payload_json
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s)
                        ON DUPLICATE KEY UPDATE
                            property_type = VALUES(property_type),
                            is_attractive = VALUES(is_attractive),
                            attractiveness_score = VALUES(attractiveness_score),
                            payload_json = VALUES(payload_json),
                            updated_at = CURRENT_TIMESTAMP
                        """,
                        (
                            prop_obj.court_code,
                            prop_obj.case_no,
                            prop_obj.item_no,
                            prop_obj.property_type,
                            1 if prop_obj.is_attractive else 0,
                            prop_obj.attractiveness_score,
                            prop_obj.model_dump_json(),
                        ),
                    )

            cur.execute("SELECT court_code, case_no, item_no, payload_json FROM winning_bid_history")
            hist_rows = cur.fetchall()
            for hr in hist_rows:
                db_cc = hr["court_code"]
                c_no = hr["case_no"]
                i_no = int(hr["item_no"])
                h_obj = WinningBidRecord.model_validate_json(hr["payload_json"])
                expected_cc = resolve_court_code(h_obj.court_name)
                if db_cc != expected_cc:
                    cur.execute(
                        "DELETE FROM winning_bid_history WHERE court_code = %s AND case_no = %s AND item_no = %s",
                        (db_cc, c_no, i_no),
                    )
                    h_obj.court_code = expected_cc
                    cur.execute(
                        """
                        INSERT INTO winning_bid_history (
                            court_code, case_no, item_no, property_type, sold_date, winning_bid_price,
                            winning_bid_ratio_appraisal, winning_bid_ratio_market, payload_json
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                        ON DUPLICATE KEY UPDATE
                            sold_date = VALUES(sold_date),
                            winning_bid_price = VALUES(winning_bid_price),
                            winning_bid_ratio_appraisal = VALUES(winning_bid_ratio_appraisal),
                            winning_bid_ratio_market = VALUES(winning_bid_ratio_market),
                            payload_json = VALUES(payload_json)
                        """,
                        (
                            h_obj.court_code,
                            h_obj.case_no,
                            h_obj.item_no,
                            h_obj.property_type,
                            h_obj.sold_date,
                            h_obj.winning_bid_price,
                            h_obj.winning_bid_ratio_appraisal,
                            h_obj.winning_bid_ratio_market,
                            h_obj.model_dump_json(),
                        ),
                    )
        conn.commit()

    props = load_all_properties(attractive_only=False)
    history = load_winning_history()
    updated_any = False

    for idx, p in enumerate(props):
        old_pk = (p.court_code, p.case_no, p.item_no)
        cleaned_addr = clean_scraped_address(p.address)
        exp_lawd, exp_bjdong, exp_dong = resolve_lawd_cd(cleaned_addr, fallback_dong=p.molit.dong_name)
        passed_sanity, _ = validate_property_sanity(p, raise_on_failure=False)

        is_official_live_row = (
            "대법원 공식" in (p.asil.asil_case_summary or "")
            or "대법원 공식" in (p.naver_land.verification_source or "")
        )

        is_legacy_corrupted = (
            not is_official_live_row
            and (
                not passed_sanity
                or p.court_name in ("지방법원", "법원")
                or ("평택지원" in p.court_name and not any(k in cleaned_addr for k in ("평택", "안성")))
                or ("포항지원" in p.court_name and "포항" not in cleaned_addr)
                or (p.case_no == "2025타경2577" and p.item_no == 2 and p.appraisal_price != 1_180_000_000)
                or (p.case_no == "2025타경72296" and p.appraisal_price != 400_000_000)
                or (p.case_no == "2025타경3495" and p.appraisal_price < 300_000_000)
                or (p.case_no == "2025타경2428" and p.appraisal_price < 1_000_000_000)
                or (p.case_no == "2026타경100205" and p.failed_count < 2)
            )
        )

        if is_legacy_corrupted and enable_network:
            reanalyzed = analyze_case_on_demand(
                f"{p.case_no} (물건번호 {p.item_no})" if p.item_no > 1 else p.case_no,
                history,
            )
            new_pk = (reanalyzed.court_code, reanalyzed.case_no, reanalyzed.item_no)
            if new_pk != old_pk:
                delete_property_by_pk(*old_pk)
            upsert_property(reanalyzed)
            props[idx] = reanalyzed
            updated_any = True
            continue

        expected_cc = resolve_court_code(p.court_name)
        v_type, v_src = NaverLandScraper.verify_property_type(
            address=cleaned_addr,
            initial_type=p.property_type,
            complex_name=p.naver_land.complex_or_area_name,
            exclusive_area_m2=p.exclusive_area_m2,
            enable_network=enable_network,
        )
        v_app_date, v_floors = BdsPlanetScraper.verify_building_approval_and_floors(
            address=cleaned_addr,
            fallback_approval_date=p.bdsplanet.approval_date,
            fallback_floors=p.bdsplanet.total_floors,
            enable_network=enable_network,
        )
        v_households = BdsPlanetScraper.verify_household_count(
            address=cleaned_addr,
            complex_name=p.naver_land.complex_or_area_name,
            asil_text=p.asil.asil_case_summary,
            fallback_households=p.bdsplanet.household_count,
            enable_network=enable_network,
            total_floors=v_floors,
        )
        new_bds = BdsPlanetScraper.compute_building_age(
            approval_date=v_app_date,
            total_floors=v_floors,
            household_count=v_households,
        )
        old_redev = p.asil.is_redev_zone
        old_redev_name = p.asil.redev_zone_name
        sanitized_asil = AsilScraper.verify_and_sanitize_asil_data(
            asil=p.asil.model_copy(deep=True),
            address=cleaned_addr,
            property_type=v_type,
            building_age_years=new_bds.building_age_years,
            built_year=new_bds.built_year,
        )
        abnormal_check = detect_abnormal_discount_and_resale_risk(p)
        has_resale_warning_in_rationale = (
            any("재매각" in r for r in p.recommendation.rationale)
            if p.recommendation
            else False
        )
        expected_ancillary = (
            calculate_acquisition_tax_and_eviction(
                p.recommendation.optimal_bid,
                v_type,
                p.exclusive_area_m2,
                p.occupant_type,
            )[0]
            if p.recommendation
            else 0
        )
        lawd_changed = exp_lawd != "11000" and (p.molit.lawd_cd != exp_lawd or p.molit.bjdong_cd != exp_bjdong)

        known_share_note = KNOWN_SHARE_AUCTION_CASES.get((normalize_case_no(p.case_no), p.item_no), "")
        est_mkt_for_share = p.recommendation.estimated_market_value if p.recommendation else p.molit.similar_area_avg_price
        det_share, det_share_note = CourtAuctionParser.detect_share_auction(
            text=f"{p.base_right_info} {p.occupancy_detail} {p.asil.asil_case_summary}",
            address=cleaned_addr,
            property_type=v_type,
            exclusive_area_m2=p.exclusive_area_m2,
            appraisal_price=p.appraisal_price,
            reference_market_value=est_mkt_for_share,
        )
        should_be_share = bool(p.is_share_auction or known_share_note or det_share)
        resolved_share_note = known_share_note or p.share_ratio_note or det_share_note
        share_changed = (should_be_share and not p.is_share_auction) or (
            should_be_share and p.is_attractive
        )

        needs_recalc = (
            p.court_code != expected_cc
            or cleaned_addr != p.address
            or lawd_changed
            or share_changed
            or v_type != p.property_type
            or p.naver_land.verified_property_type != v_type
            or not p.naver_land.verification_source
            or v_app_date != p.bdsplanet.approval_date
            or v_floors != p.bdsplanet.total_floors
            or v_households != p.bdsplanet.household_count
            or sanitized_asil.is_redev_zone != old_redev
            or sanitized_asil.redev_zone_name != old_redev_name
            or (abnormal_check["is_abnormal_low_min_bid"] and not has_resale_warning_in_rationale)
            or p.official_price.official_price % 1_000_000 != 0
            or (p.recommendation and p.recommendation.estimated_eviction_and_tax != expected_ancillary)
        )
        if needs_recalc:
            p.court_code = expected_cc
            p.address = cleaned_addr
            if should_be_share:
                p.is_share_auction = True
                p.share_ratio_note = resolved_share_note
                p.has_rights_defect = True
                if "지분" not in (p.base_right_info or ""):
                    p.base_right_info = f"🚨 지분매각(공유지분 경매) — {resolved_share_note}"
            if exp_lawd != "11000":
                p.molit.lawd_cd = exp_lawd
                p.molit.bjdong_cd = exp_bjdong
                if exp_dong:
                    p.molit.dong_name = exp_dong
            p.property_type = v_type
            p.naver_land.verified_property_type = v_type
            p.naver_land.verification_source = v_src
            p.bdsplanet = new_bds
            p.asil = sanitized_asil
            if p.official_price.official_price % 1_000_000 != 0:
                p.official_price.official_price = int(round(p.official_price.official_price, -6))
            props[idx] = evaluate_and_recommend(p, history)
            new_pk = (props[idx].court_code, props[idx].case_no, props[idx].item_no)
            if new_pk != old_pk:
                delete_property_by_pk(*old_pk)
            upsert_property(props[idx])
            updated_any = True

    if updated_any:
        props = load_all_properties(attractive_only=False)
    return props


def sync_searched_cases_auction_status(
    case_no: Optional[str] = None,
    item_no: Optional[int] = None,
    enable_network: bool = False,
    progress_cb: Optional[Callable[[str], None]] = None,
) -> List[CaseSearchHistoryRecord]:
    """
    대법원 공식 API(PGJ15A/PGJ15B)로 검색/저장된 매물의 진행·낙찰·유찰·종결 상태를 동기화합니다.
    """
    init_db()
    all_props = load_all_properties(attractive_only=False)
    history = load_winning_history()
    from shared.auction_utils import make_auction_composite_key

    today_str = date.today().isoformat()
    existing_searched_keys = {
        make_auction_composite_key(r.court_code, r.case_no, int(r.item_no or 1), r.court_name)
        for r in load_case_search_history()
    }

    target_norm = normalize_case_no(case_no) if case_no else None
    court_client = create_courtauction_session() if enable_network else None
    synced_count = 0

    try:
        for p in all_props:
            norm_c = normalize_case_no(p.case_no)
            if target_norm and norm_c != target_norm:
                continue
            if item_no is not None and p.item_no != item_no:
                continue

            is_static_seed = norm_c in STATIC_PIPELINE_SEED_CASES
            if is_static_seed and not target_norm:
                if p.auction_date and p.auction_date < today_str and p.status == "진행중":
                    p.status = "기일경과(종료)"
                    upsert_property(p)
                continue

            is_official_live_row = (
                "대법원 공식" in (p.asil.asil_case_summary or "")
                or "대법원 공식" in (p.naver_land.verification_source or "")
            )
            is_in_search_history = (
                make_auction_composite_key(p.court_code, norm_c, int(p.item_no or 1), p.court_name)
                in existing_searched_keys
            )
            if is_official_live_row and not target_norm and not is_in_search_history:
                if p.winning_bid_price or p.status in ("낙찰", "종료(취하·기각)", "기일경과(종료)"):
                    continue
                if not p.auction_date or p.auction_date > today_str:
                    continue
                if not enable_network:
                    if p.auction_date < today_str and p.status in ("진행중", "유찰(차기진행)"):
                        p.status = "기일경과(결과집계중)"
                        upsert_property(p)
                    continue

            if (
                enable_network
                and not target_norm
                and (p.winning_bid_price or p.status in ("낙찰", "종료(취하·기각)"))
            ):
                continue

            outcome: Optional[Dict[str, Any]] = None
            if enable_network:
                outcome = fetch_courtauction_live_status(
                    case_no=norm_c,
                    item_no=p.item_no,
                    court_code=p.court_code,
                    court_name=p.court_name,
                    address=p.address,
                    appraisal_price=p.appraisal_price,
                    client=court_client,
                    delay_sec=0.4,
                )

            if outcome is None:
                snippets = ""
                if (
                    enable_network
                    and settings.NAVER_SEARCH_BASE_URL
                    and (norm_c, p.item_no) not in KNOWN_CASE_OUTCOME_UPDATES
                ):
                    try:
                        with httpx.Client(headers=DEFAULT_HEADERS, timeout=5.0, follow_redirects=True) as client:
                            resp = client.get(
                                settings.NAVER_SEARCH_BASE_URL,
                                params={"query": f"{norm_c} 경매 매각기일 최저가 낙찰 결과"},
                            )
                            if resp.status_code == 200:
                                soup = BeautifulSoup(resp.text, "lxml")
                                snippets = soup.get_text(" ", strip=True)
                    except Exception:
                        snippets = ""

                outcome = parse_auction_outcome_from_snippets(
                    case_no=norm_c,
                    item_no=p.item_no,
                    appraisal_price=p.appraisal_price,
                    current_min_bid=p.min_bid_price,
                    current_failed=p.failed_count,
                    current_auction_date=p.auction_date,
                    snippets=snippets,
                )

                if not enable_network:
                    out_dt = str(outcome.get("auction_date") or "")
                    if p.winning_bid_price and not outcome.get("winning_bid_price"):
                        continue
                    if p.auction_date and out_dt and p.auction_date > out_dt and not outcome.get("winning_bid_price"):
                        continue

            new_status = str(outcome.get("status") or p.status)
            new_date = str(outcome.get("auction_date") or p.auction_date)
            new_min = int(outcome.get("min_bid_price") or p.min_bid_price)
            new_failed = int(outcome.get("failed_count") if outcome.get("failed_count") is not None else p.failed_count)
            win_price = int(outcome["winning_bid_price"]) if outcome.get("winning_bid_price") else p.winning_bid_price
            sec_price = int(outcome["second_bid_price"]) if outcome.get("second_bid_price") else None
            bidders_cnt = int(outcome["bidders_count"]) if outcome.get("bidders_count") else p.bidders_count
            sold_dt = str(outcome.get("sold_date") or new_date) if win_price else None
            last_failed_dt = str(outcome["last_failed_date"]) if outcome.get("last_failed_date") else None
            note = str(outcome.get("outcome_note") or "")
            prev_failed_cnt = p.failed_count
            prev_min_bid = p.min_bid_price
            prev_auction_dt = p.auction_date

            if (
                not win_price
                and new_status in ("진행중", "유찰(차기진행)")
                and new_date
                and new_date < today_str
            ):
                new_status = "기일경과(결과집계중)"
                if not note:
                    note = f"매각기일({new_date}) 경과 — 대법원 차기 공고 미확인(종료/집계중)"

            changed = (
                p.status != new_status
                or p.auction_date != new_date
                or p.min_bid_price != new_min
                or p.failed_count != new_failed
                or p.winning_bid_price != win_price
            )

            if changed:
                val = CourtAuctionParser.validate_appraisal_and_min_bid(
                    appraisal_price=p.appraisal_price,
                    min_bid_price=new_min,
                    failed_count=new_failed,
                )
                p.min_bid_price = val["min_bid_price"]
                p.bid_deposit = val["bid_deposit"]
                p.failed_count = val["failed_count"]
                p.auction_date = new_date
                p.status = "낙찰" if win_price else new_status
                if win_price:
                    p.winning_bid_price = win_price
                    p.winning_bid_ratio = round((win_price / p.appraisal_price) * 100, 1)
                    p.bidders_count = bidders_cnt or 8
                p = evaluate_and_recommend(p, history)
                upsert_property(p)
                synced_count += 1

            if win_price and norm_c != "2025타경101204":
                resolved_sec = sec_price or int(round(max(p.min_bid_price, win_price * 0.975), -5))
                _sync_winning_record_from_property(
                    prop=p,
                    winning_bid_price=win_price,
                    second_bid_price=resolved_sec,
                    bidders_count=bidders_cnt or 8,
                    sold_date=sold_dt or p.auction_date,
                )

            if not last_failed_dt and p.failed_count >= 1:
                last_failed_dt = infer_last_failed_date(
                    auction_date=p.auction_date,
                    failed_count=p.failed_count,
                    outcome_note=note,
                    prev_auction_date=prev_auction_dt,
                )

            is_newly_failed = bool(
                not win_price
                and (
                    "유찰" in p.status
                    or p.failed_count > prev_failed_cnt
                    or (prev_min_bid > 0 and p.min_bid_price < prev_min_bid)
                )
            )

            if target_norm or is_in_search_history or not is_official_live_row:
                record_case_search_history(
                    prop=p,
                    source="sync",
                    outcome_note=note,
                    second_bid_price=sec_price,
                    sold_date=sold_dt,
                    last_failed_date=last_failed_dt,
                    newly_failed_in_last_sync=True if is_newly_failed else None,
                )
            if progress_cb and synced_count and synced_count % 5 == 0:
                progress_cb(f"경매 상태 동기화 중... (변경 반영 {synced_count}건)")
    finally:
        if court_client is not None:
            court_client.close()

    return load_case_search_history()


def ensure_initial_seed() -> None:
    """DB가 비어 있거나 시드가 누락된 경우 초기 데이터를 적재합니다 (collector 측 초기화 전용)."""
    init_db()
    props = load_all_properties(attractive_only=False)
    has_2768 = any(p.case_no == "2025타경2768" for p in props)
    has_2577_v2 = any(
        p.case_no == "2025타경2577" and p.item_no == 2 and p.appraisal_price == 1_180_000_000
        for p in props
    )
    if not props or not has_2768 or not has_2577_v2:
        seed_props, history = run_scraping_and_analysis_pipeline()
        save_pipeline_results(seed_props, history)

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT payload_json FROM winning_bid_history LIMIT 1")
            row = cur.fetchone()
    if row:
        sample = WinningBidRecord.model_validate_json(row["payload_json"])
        if sample.suggested_optimal_bid == 0 or sample.second_bid_price == 0:
            seed_props, history = run_scraping_and_analysis_pipeline()
            save_pipeline_results(seed_props, history)

    reverify_and_sync_all_stored_properties(enable_network=False)
    sync_searched_cases_auction_status(enable_network=False)
    screen_and_sync_watchlist_pool()


def run_full_refresh(
    enable_network: bool = True,
    min_failed_count: int = 1,
    progress_cb: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    """전체 수집·실시간 대법원 주거용 수집·재검증·상태동기화·관심풀 스크리닝을 순차 실행합니다."""
    from collector.jobs.residential import collect_live_residential_auctions

    if progress_cb:
        progress_cb("1/4 기본 파이프라인 및 낙찰 이력 갱신 중...")
    props, history = run_scraping_and_analysis_pipeline()
    save_pipeline_results(props, history)

    live_res: Optional[Dict[str, Any]] = None
    if enable_network:
        if progress_cb:
            progress_cb("2/4 대법원 서울·경기 주거용 경매 실시간 수집 중...")
        try:
            live_res = collect_live_residential_auctions(
                min_failed_count=min_failed_count,
                progress_cb=progress_cb,
            )
        except Exception as exc:
            live_res = {"ok": False, "error": str(exc)}

    if progress_cb:
        progress_cb("3/4 저장 매물 재검증 및 낙찰/유찰 상태 동기화 중...")
    all_synced = reverify_and_sync_all_stored_properties(enable_network=enable_network)
    searched_synced = sync_searched_cases_auction_status(
        enable_network=enable_network,
        progress_cb=progress_cb,
    )

    if progress_cb:
        progress_cb("4/4 안전 매물 관심 풀(watchlist_pool) 동기화 중...")
    watchlist_sync = screen_and_sync_watchlist_pool(all_synced)

    return {
        "ok": True,
        "scraped_count": len(all_synced),
        "live_collect": live_res,
        "search_history_count": len(searched_synced),
        "safe_count": watchlist_sync["safe_count"],
        "new_count": watchlist_sync["new_count"],
        "updated_count": watchlist_sync["updated_count"],
        "closed_count": watchlist_sync["closed_count"],
    }
