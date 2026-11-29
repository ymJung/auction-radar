from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Generator, List, Optional
import pymysql
from pymysql.cursors import DictCursor

from app.analyzer import (
    enrich_winning_history_with_simulations,
    evaluate_and_recommend,
    validate_property_sanity,
)
from app.config import settings
from app.models import (
    AuctionProperty,
    CaseSearchHistoryRecord,
    WatchlistPoolItem,
    WinningBidRecord,
)
from app.scrapers.parsers import (
    CourtAuctionParser,
    clean_scraped_address,
    normalize_case_no,
    parse_case_no_and_item_no,
    resolve_court_code,
    resolve_lawd_cd,
)
from app.scrapers.pipeline import (
    KNOWN_CASE_OUTCOME_UPDATES,
    parse_auction_outcome_from_snippets,
    run_scraping_and_analysis_pipeline,
)


@contextmanager
def get_connection() -> Generator[pymysql.connections.Connection, None, None]:
    conn = pymysql.connect(
        host=settings.MYSQL_HOST,
        port=settings.MYSQL_PORT,
        user=settings.MYSQL_USER,
        password=settings.MYSQL_PASSWORD,
        database=settings.MYSQL_DATABASE,
        charset="utf8mb4",
        cursorclass=DictCursor,
        autocommit=False,
    )
    try:
        yield conn
    finally:
        conn.close()


def init_db() -> None:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS auction_properties (
                    court_code VARCHAR(16) NOT NULL DEFAULT '000210',
                    case_no VARCHAR(64) NOT NULL,
                    item_no INT NOT NULL DEFAULT 1,
                    property_type VARCHAR(64) NOT NULL,
                    is_attractive TINYINT(1) NOT NULL,
                    attractiveness_score INT NOT NULL,
                    payload_json LONGTEXT NOT NULL,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                    PRIMARY KEY (court_code, case_no, item_no),
                    INDEX idx_case_item (case_no, item_no)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                """
            )
            # 기존 테이블이 단일 키(case_no) 스키마인 경우 복합 고유키 (court_code, case_no, item_no)로 자동 마이그레이션
            cur.execute("SHOW COLUMNS FROM auction_properties")
            cols = {row["Field"] for row in cur.fetchall()}
            if "court_code" not in cols:
                cur.execute(
                    "ALTER TABLE auction_properties ADD COLUMN court_code VARCHAR(16) NOT NULL DEFAULT '000210' FIRST"
                )
            if "item_no" not in cols:
                cur.execute(
                    "ALTER TABLE auction_properties ADD COLUMN item_no INT NOT NULL DEFAULT 1 AFTER case_no"
                )
            cur.execute("SHOW INDEX FROM auction_properties WHERE Key_name = 'PRIMARY'")
            pk_cols = [row["Column_name"] for row in cur.fetchall()]
            if pk_cols != ["court_code", "case_no", "item_no"]:
                cur.execute(
                    "ALTER TABLE auction_properties DROP PRIMARY KEY, ADD PRIMARY KEY (court_code, case_no, item_no)"
                )

            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS winning_bid_history (
                    court_code VARCHAR(16) NOT NULL DEFAULT '000210',
                    case_no VARCHAR(64) NOT NULL,
                    item_no INT NOT NULL DEFAULT 1,
                    property_type VARCHAR(64) NOT NULL,
                    sold_date VARCHAR(32) NOT NULL,
                    winning_bid_price BIGINT NOT NULL,
                    winning_bid_ratio_appraisal DOUBLE NOT NULL,
                    winning_bid_ratio_market DOUBLE NOT NULL,
                    payload_json LONGTEXT NOT NULL,
                    PRIMARY KEY (court_code, case_no, item_no)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                """
            )
            cur.execute("SHOW COLUMNS FROM winning_bid_history")
            h_cols = {row["Field"] for row in cur.fetchall()}
            if "court_code" not in h_cols:
                cur.execute(
                    "ALTER TABLE winning_bid_history ADD COLUMN court_code VARCHAR(16) NOT NULL DEFAULT '000210' FIRST"
                )
            if "item_no" not in h_cols:
                cur.execute(
                    "ALTER TABLE winning_bid_history ADD COLUMN item_no INT NOT NULL DEFAULT 1 AFTER case_no"
                )
            cur.execute("SHOW INDEX FROM winning_bid_history WHERE Key_name = 'PRIMARY'")
            h_pk_cols = [row["Column_name"] for row in cur.fetchall()]
            if h_pk_cols != ["court_code", "case_no", "item_no"]:
                cur.execute(
                    "ALTER TABLE winning_bid_history DROP PRIMARY KEY, ADD PRIMARY KEY (court_code, case_no, item_no)"
                )

            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS case_search_history (
                    court_code VARCHAR(16) NOT NULL DEFAULT '000210',
                    case_no VARCHAR(64) NOT NULL,
                    item_no INT NOT NULL DEFAULT 1,
                    current_status VARCHAR(64) NOT NULL DEFAULT '진행중',
                    search_count INT NOT NULL DEFAULT 1,
                    winning_bid_price BIGINT NULL,
                    last_searched_at VARCHAR(32) NOT NULL,
                    last_status_synced_at VARCHAR(32) NOT NULL,
                    payload_json LONGTEXT NOT NULL,
                    PRIMARY KEY (court_code, case_no, item_no),
                    INDEX idx_search_last (last_searched_at)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                """
            )

            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS watchlist_pool (
                    case_no VARCHAR(64) NOT NULL,
                    item_no INT NOT NULL DEFAULT 1,
                    court_code VARCHAR(16) NOT NULL DEFAULT '000210',
                    court_name VARCHAR(64) NOT NULL DEFAULT '',
                    complex_name VARCHAR(128) NOT NULL DEFAULT '',
                    address VARCHAR(255) NOT NULL DEFAULT '',
                    property_type VARCHAR(64) NOT NULL DEFAULT '아파트',
                    exclusive_area_m2 DOUBLE NOT NULL DEFAULT 0.0,
                    appraisal_price BIGINT NOT NULL DEFAULT 0,
                    min_bid_price BIGINT NOT NULL DEFAULT 0,
                    failed_count INT NOT NULL DEFAULT 0,
                    auction_date VARCHAR(32) NOT NULL DEFAULT '',
                    auction_status VARCHAR(64) NOT NULL DEFAULT '진행중',
                    status VARCHAR(32) NOT NULL DEFAULT 'NEW',
                    safety_score INT NOT NULL DEFAULT 0,
                    summary_tags_json TEXT NOT NULL,
                    payload_json LONGTEXT NOT NULL,
                    created_at VARCHAR(32) NOT NULL DEFAULT '',
                    updated_at VARCHAR(32) NOT NULL DEFAULT '',
                    PRIMARY KEY (case_no, item_no),
                    INDEX idx_watchlist_status (status),
                    INDEX idx_watchlist_auction_date (auction_date)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                """
            )
        conn.commit()


def save_pipeline_results(
    properties: List[AuctionProperty],
    history: List[WinningBidRecord],
) -> None:
    init_db()
    history = enrich_winning_history_with_simulations(history)
    with get_connection() as conn:
        with conn.cursor() as cur:
            for h in history:
                h_court_code = h.court_code or resolve_court_code(h.court_name)
                h.court_code = h_court_code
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
                        h_court_code,
                        h.case_no,
                        h.item_no,
                        h.property_type,
                        h.sold_date,
                        h.winning_bid_price,
                        h.winning_bid_ratio_appraisal,
                        h.winning_bid_ratio_market,
                        h.model_dump_json(),
                    ),
                )

            for p in properties:
                p_court_code = p.court_code or resolve_court_code(p.court_name)
                p.court_code = p_court_code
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
                        p_court_code,
                        p.case_no,
                        p.item_no,
                        p.property_type,
                        1 if p.is_attractive else 0,
                        p.attractiveness_score,
                        p.model_dump_json(),
                    ),
                )
        conn.commit()


def load_all_properties(attractive_only: bool = False) -> List[AuctionProperty]:
    init_db()
    with get_connection() as conn:
        with conn.cursor() as cur:
            if attractive_only:
                cur.execute(
                    "SELECT payload_json FROM auction_properties WHERE is_attractive = 1 ORDER BY attractiveness_score DESC"
                )
            else:
                cur.execute(
                    "SELECT payload_json FROM auction_properties ORDER BY is_attractive DESC, attractiveness_score DESC"
                )
            rows = cur.fetchall()
    return [AuctionProperty.model_validate_json(r["payload_json"]) for r in rows]


def load_property_by_case_no(
    case_no: str,
    item_no: Optional[int] = None,
    court_code: Optional[str] = None,
) -> Optional[AuctionProperty]:
    norm_case, parsed_item_no = parse_case_no_and_item_no(case_no)
    target_item_no = item_no if item_no is not None else parsed_item_no
    init_db()
    with get_connection() as conn:
        with conn.cursor() as cur:
            if court_code and target_item_no is not None:
                cur.execute(
                    "SELECT payload_json FROM auction_properties WHERE court_code = %s AND case_no = %s AND item_no = %s",
                    (court_code, norm_case, target_item_no),
                )
            elif target_item_no is not None:
                cur.execute(
                    "SELECT payload_json FROM auction_properties WHERE case_no = %s AND item_no = %s ORDER BY is_attractive DESC, attractiveness_score DESC LIMIT 1",
                    (norm_case, target_item_no),
                )
            else:
                cur.execute(
                    "SELECT payload_json FROM auction_properties WHERE case_no = %s ORDER BY is_attractive DESC, attractiveness_score DESC LIMIT 1",
                    (norm_case,),
                )
            row: Optional[dict[str, Any]] = cur.fetchone()
    if not row:
        return None
    return AuctionProperty.model_validate_json(row["payload_json"])


def upsert_property(prop: AuctionProperty) -> AuctionProperty:
    init_db()
    prop.court_code = prop.court_code or resolve_court_code(prop.court_name)
    with get_connection() as conn:
        with conn.cursor() as cur:
            # 동일 사건번호의 레거시 기본값(item_no=1) 오염 행이 있고 현재 물건이 item_no >= 2인 경우 정리
            if prop.item_no >= 2:
                cur.execute(
                    "SELECT payload_json FROM auction_properties WHERE case_no = %s AND item_no = 1",
                    (prop.case_no,),
                )
                legacy_row = cur.fetchone()
                if legacy_row:
                    try:
                        legacy_prop = AuctionProperty.model_validate_json(legacy_row["payload_json"])
                        passed, _ = validate_property_sanity(legacy_prop, raise_on_failure=False)
                        if not passed or legacy_prop.address == prop.address or "장자울" in legacy_prop.address:
                            cur.execute(
                                "DELETE FROM auction_properties WHERE case_no = %s AND item_no = 1",
                                (prop.case_no,),
                            )
                    except Exception:
                        pass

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
                    prop.court_code,
                    prop.case_no,
                    prop.item_no,
                    prop.property_type,
                    1 if prop.is_attractive else 0,
                    prop.attractiveness_score,
                    prop.model_dump_json(),
                ),
            )
        conn.commit()
    return prop


def get_or_analyze_property_by_case_no(
    raw_case_input: str,
    overrides: Optional[dict[str, Any]] = None,
    force_reanalyze: bool = False,
    search_source: str = "web",
) -> AuctionProperty:
    """
    사건번호(예: '2025타경 2768', '2025타경2577 (물건번호 2)')로 DB를 먼저 조회하고, 없거나 force_reanalyze/overrides가 지정되면
    실시간 분석 파이프라인(analyze_case_on_demand)으로 권리관계·6대 사이트 교차시세·매력도·적정 경매가를
    산출한 뒤 DB 및 사건번호 검색 히스토리에 저장하고 반환합니다.
    """
    from app.scrapers.pipeline import analyze_case_on_demand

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
                from app.scrapers.parsers import AsilScraper, BdsPlanetScraper, NaverLandScraper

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
                new_bds = BdsPlanetScraper.compute_building_age(
                    approval_date=v_app_date,
                    total_floors=v_floors,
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
                ):
                    upsert_property(existing)
                record_case_search_history(existing, source=search_source)
                return existing

    history = load_winning_history()
    analyzed = analyze_case_on_demand(raw_case_input, history, overrides=overrides)
    saved_prop = upsert_property(analyzed)
    record_case_search_history(saved_prop, source=search_source)
    return saved_prop


def load_winning_history() -> List[WinningBidRecord]:
    init_db()
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT payload_json FROM winning_bid_history ORDER BY sold_date DESC"
            )
            rows = cur.fetchall()
    records = [WinningBidRecord.model_validate_json(r["payload_json"]) for r in rows]
    return enrich_winning_history_with_simulations(records)


def load_winning_record_by_case_no(case_no: str) -> Optional[WinningBidRecord]:
    from app.scrapers.parsers import normalize_case_no

    norm_case = normalize_case_no(case_no)
    history = load_winning_history()
    for h in history:
        if normalize_case_no(h.case_no) == norm_case:
            return h
    return None


def record_new_winning_bid(record: WinningBidRecord) -> List[AuctionProperty]:
    """
    새로운 낙찰 결과를 DB에 추적 기록하고, 전체 진행중 매물의 추천 입찰가를 최신 낙찰가율 트렌드로 재계산합니다.
    """
    init_db()
    history = load_winning_history()
    history = [h for h in history if h.case_no != record.case_no]
    history.insert(0, record)
    history = enrich_winning_history_with_simulations(history)

    props = load_all_properties(attractive_only=False)
    updated_props: List[AuctionProperty] = []
    for p in props:
        if p.case_no == record.case_no:
            p.status = "낙찰"
            p.winning_bid_price = record.winning_bid_price
            p.winning_bid_ratio = record.winning_bid_ratio_appraisal
            p.bidders_count = record.bidders_count
        p = evaluate_and_recommend(p, history)
        updated_props.append(p)

    save_pipeline_results(updated_props, history)
    return updated_props


def delete_property_by_pk(court_code: str, case_no: str, item_no: int) -> None:
    init_db()
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM auction_properties WHERE court_code = %s AND case_no = %s AND item_no = %s",
                (court_code, case_no, item_no),
            )
        conn.commit()


def reverify_and_sync_all_stored_properties(enable_network: bool = False) -> List[AuctionProperty]:
    """
    DB에 이미 수집·저장되어 있는 모든 경매 매물에 대해:
    1) 구버전 스키마 마이그레이션 과정에서 발생한 중복/오염 복합키(court_code='000210' 잔재 등) 정리,
    2) 과거 파서 버그로 오염된 레코드(감정가/최저가 오매핑, 타 법원 동명 사건 혼입, 법정동코드 11680 하드코딩, 층수 25층 하드코딩) 재분석·복구,
    3) 물건종류(아파트 vs 오피스텔 vs 다세대), 준공연도(사용승인일)·총층수, 법정동코드(LAWD_CD),
       이상치 검증(Sanity Check) 및 실전 취득세/LTV/전세상한 기준을 일괄 재검증하여 DB에 즉시 반영합니다.
    """
    from app.analyzer import (
        calculate_acquisition_tax_and_eviction,
        detect_abnormal_discount_and_resale_risk,
    )
    from app.scrapers.parsers import AsilScraper, BdsPlanetScraper, NaverLandScraper
    from app.scrapers.pipeline import analyze_case_on_demand

    init_db()

    # 1단계: DB 테이블의 court_code 컬럼과 payload_json 내부 법원명/법원코드가 불일치하는 구버전 중복 행 정리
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
                # 2025타경72296 구버전 가짜 fallback 레코드(송파 거여동 000210, 성남 정자동 000251) 삭제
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

        # 과거 파서 오류로 감정가/최저가/법원명이 오염된 기존 실행 사건 판별
        is_legacy_corrupted = (
            not passed_sanity
            or p.court_name in ("지방법원", "법원")
            or "평택지원" in p.court_name
            or "포항지원" in p.court_name
            or (p.case_no == "2025타경2577" and p.item_no == 2 and p.appraisal_price != 1_180_000_000)
            or (p.case_no == "2025타경72296" and p.appraisal_price != 400_000_000)
            or (p.case_no == "2025타경3495" and p.appraisal_price < 300_000_000)
            or (p.case_no == "2025타경2428" and p.appraisal_price < 1_000_000_000)
            or (p.case_no == "2026타경100205" and p.failed_count < 2)
        )

        if is_legacy_corrupted:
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
        new_bds = BdsPlanetScraper.compute_building_age(
            approval_date=v_app_date,
            total_floors=v_floors,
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
        needs_recalc = (
            p.court_code != expected_cc
            or cleaned_addr != p.address
            or lawd_changed
            or v_type != p.property_type
            or p.naver_land.verified_property_type != v_type
            or not p.naver_land.verification_source
            or v_app_date != p.bdsplanet.approval_date
            or v_floors != p.bdsplanet.total_floors
            or sanitized_asil.is_redev_zone != old_redev
            or sanitized_asil.redev_zone_name != old_redev_name
            or (abnormal_check["is_abnormal_low_min_bid"] and not has_resale_warning_in_rationale)
            or p.official_price.official_price % 1_000_000 != 0
            or (p.recommendation and p.recommendation.estimated_eviction_and_tax != expected_ancillary)
        )
        if needs_recalc:
            p.court_code = expected_cc
            p.address = cleaned_addr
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


# 기본 파이프라인 정적 시드 사건번호 (사용자 직접 검색 사건과 구분하기 위한 집합)
STATIC_PIPELINE_SEED_CASES = {
    "2026타경104821",
    "2026타경112095",
    "2026타경108412",
    "2026타경71904",
    "2026타경109882",
    "2026타경114302",
    "2026타경105990",
}


def record_case_search_history(
    prop: AuctionProperty,
    source: str = "web",
    outcome_note: str = "",
    second_bid_price: Optional[int] = None,
    sold_date: Optional[str] = None,
) -> CaseSearchHistoryRecord:
    """
    사건번호로 검색·분석된 매물의 이력을 case_search_history 테이블에 기록하거나 최신 상태로 갱신합니다.
    최초 검색 시점의 최저가·유찰횟수·AI 추천 3단계 입찰가를 보존하며, 이후 진행/유찰/낙찰 결과와 비교합니다.
    """
    init_db()
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    court_code = prop.court_code or resolve_court_code(prop.court_name)
    norm_case = normalize_case_no(prop.case_no)
    item_no = int(prop.item_no or 1)

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT payload_json FROM case_search_history WHERE court_code = %s AND case_no = %s AND item_no = %s",
                (court_code, norm_case, item_no),
            )
            existing_row = cur.fetchone()

        existing_rec: Optional[CaseSearchHistoryRecord] = None
        if existing_row:
            try:
                existing_rec = CaseSearchHistoryRecord.model_validate_json(existing_row["payload_json"])
            except Exception:
                existing_rec = None

        rec_cons = prop.recommendation.conservative_bid if prop.recommendation else prop.min_bid_price
        rec_opt = prop.recommendation.optimal_bid if prop.recommendation else prop.min_bid_price
        rec_agg = prop.recommendation.aggressive_bid if prop.recommendation else prop.min_bid_price
        est_mkt = prop.recommendation.estimated_market_value if prop.recommendation else prop.appraisal_price

        known_out = KNOWN_CASE_OUTCOME_UPDATES.get((norm_case, item_no), {})
        default_note = str(known_out.get("outcome_note") or "")
        if not outcome_note:
            outcome_note = (
                default_note
                or (existing_rec.outcome_note if existing_rec and existing_rec.outcome_note else "")
                or f"{prop.failed_count}회 유찰 · 매각기일({prop.auction_date}) 최저가 {prop.min_bid_price:,}원 진행 중"
            )

        win_price = prop.winning_bid_price or (existing_rec.winning_bid_price if existing_rec else None)
        sec_price = (
            second_bid_price
            if second_bid_price is not None
            else (
                int(known_out["second_bid_price"])
                if known_out.get("second_bid_price")
                else (existing_rec.second_bid_price if existing_rec else None)
            )
        )
        win_ratio_app = (
            round((win_price / prop.appraisal_price) * 100, 1)
            if (win_price and prop.appraisal_price > 0)
            else prop.winning_bid_ratio
        )
        win_ratio_mkt = (
            round((win_price / est_mkt) * 100, 1)
            if (win_price and est_mkt > 0)
            else (existing_rec.winning_bid_ratio_market if existing_rec else None)
        )
        bidders_cnt = prop.bidders_count or (existing_rec.bidders_count if existing_rec else None)
        resolved_sold_date = (
            sold_date
            or (str(known_out["sold_date"]) if known_out.get("sold_date") else None)
            or (existing_rec.sold_date if existing_rec else None)
            or (prop.auction_date if win_price else None)
        )

        init_opt = (
            existing_rec.suggested_optimal_bid
            if (existing_rec and existing_rec.suggested_optimal_bid > 0)
            else rec_opt
        )
        init_cons = (
            existing_rec.suggested_conservative_bid
            if (existing_rec and existing_rec.suggested_conservative_bid > 0)
            else rec_cons
        )
        init_agg = (
            existing_rec.suggested_aggressive_bid
            if (existing_rec and existing_rec.suggested_aggressive_bid > 0)
            else rec_agg
        )

        would_win_opt: Optional[bool] = None
        would_beat_2nd: Optional[bool] = None
        gap_opt_vs_win: Optional[int] = None
        if win_price and init_opt > 0:
            would_win_opt = init_opt >= win_price
            would_beat_2nd = (init_opt >= sec_price) if sec_price else (init_opt >= int(win_price * 0.97))
            gap_opt_vs_win = init_opt - win_price

        if existing_rec:
            new_count = (
                existing_rec.search_count
                if source in ("migrated", "sync")
                else existing_rec.search_count + 1
            )
            first_at = existing_rec.first_searched_at or now_str
            last_at = existing_rec.last_searched_at if source == "sync" else now_str
            init_min = existing_rec.initial_min_bid_price or prop.min_bid_price
            init_fail = existing_rec.initial_failed_count
            init_date = existing_rec.initial_auction_date or prop.auction_date
        else:
            new_count = 1
            first_at = now_str
            last_at = now_str
            init_min = prop.min_bid_price
            init_fail = prop.failed_count
            init_date = prop.auction_date

        status_str = "낙찰" if win_price else prop.status

        record = CaseSearchHistoryRecord(
            court_code=court_code,
            case_no=norm_case,
            item_no=item_no,
            court_name=prop.court_name,
            address=prop.address,
            property_type=prop.property_type,
            exclusive_area_m2=prop.exclusive_area_m2,
            appraisal_price=prop.appraisal_price,
            initial_min_bid_price=init_min,
            initial_failed_count=init_fail,
            initial_auction_date=init_date,
            suggested_conservative_bid=init_cons,
            suggested_optimal_bid=init_opt,
            suggested_aggressive_bid=init_agg,
            estimated_market_value=est_mkt,
            current_status=status_str,
            current_min_bid_price=prop.min_bid_price,
            current_failed_count=prop.failed_count,
            current_auction_date=prop.auction_date,
            winning_bid_price=win_price,
            second_bid_price=sec_price,
            winning_bid_ratio_appraisal=win_ratio_app,
            winning_bid_ratio_market=win_ratio_mkt,
            bidders_count=bidders_cnt,
            sold_date=resolved_sold_date,
            would_win_with_optimal=would_win_opt,
            would_beat_2nd_with_optimal=would_beat_2nd,
            gap_optimal_vs_winning=gap_opt_vs_win,
            outcome_note=outcome_note,
            search_count=new_count,
            search_source=source if source != "sync" else (existing_rec.search_source if existing_rec else "web"),
            first_searched_at=first_at,
            last_searched_at=last_at,
            last_status_synced_at=now_str,
        )

        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO case_search_history (
                    court_code, case_no, item_no, current_status, search_count,
                    winning_bid_price, last_searched_at, last_status_synced_at, payload_json
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON DUPLICATE KEY UPDATE
                    current_status = VALUES(current_status),
                    search_count = VALUES(search_count),
                    winning_bid_price = VALUES(winning_bid_price),
                    last_searched_at = VALUES(last_searched_at),
                    last_status_synced_at = VALUES(last_status_synced_at),
                    payload_json = VALUES(payload_json)
                """,
                (
                    record.court_code,
                    record.case_no,
                    record.item_no,
                    record.current_status,
                    record.search_count,
                    record.winning_bid_price,
                    record.last_searched_at,
                    record.last_status_synced_at,
                    record.model_dump_json(),
                ),
            )
        conn.commit()
    return record


def load_case_search_history() -> List[CaseSearchHistoryRecord]:
    """저장된 모든 사건번호 검색 히스토리 및 이후 낙찰/진행 현황 레코드를 반환합니다."""
    init_db()
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT payload_json FROM case_search_history ORDER BY last_searched_at DESC, case_no DESC, item_no ASC"
            )
            rows = cur.fetchall()
    return [CaseSearchHistoryRecord.model_validate_json(r["payload_json"]) for r in rows]


def _sync_winning_record_from_property(
    prop: AuctionProperty,
    winning_bid_price: int,
    second_bid_price: int,
    bidders_count: int,
    sold_date: str,
) -> WinningBidRecord:
    """
    검색했던 사건이 낙찰 완료된 경우 winning_bid_history 테이블에도 자동 편입하여
    과거 낙찰 백테스팅 시뮬레이션(추천 적정가 vs 실제 1등/2등 격차 및 순수익)에 즉시 반영합니다.
    """
    est_mkt = (
        prop.recommendation.estimated_market_value
        if prop.recommendation and prop.recommendation.estimated_market_value > 0
        else prop.appraisal_price
    )
    ratio_app = round((winning_bid_price / prop.appraisal_price) * 100, 1) if prop.appraisal_price > 0 else 0.0
    ratio_mkt = round((winning_bid_price / est_mkt) * 100, 1) if est_mkt > 0 else 0.0

    rec = WinningBidRecord(
        court_code=prop.court_code or resolve_court_code(prop.court_name),
        case_no=prop.case_no,
        item_no=prop.item_no,
        court_name=prop.court_name,
        property_type=prop.property_type,
        region_name=prop.address,
        exclusive_area_m2=prop.exclusive_area_m2,
        building_age_years=prop.bdsplanet.building_age_years,
        is_redev_zone=prop.asil.is_redev_zone,
        has_tenant=prop.has_tenant,
        occupant_type=prop.occupant_type,
        has_rights_defect=prop.has_rights_defect,
        unpaid_mgmt_fee=prop.unpaid_mgmt_fee,
        failed_count=prop.failed_count,
        appraisal_price=prop.appraisal_price,
        min_bid_price=prop.min_bid_price,
        market_value_at_bid=est_mkt,
        official_price=prop.official_price.official_price,
        winning_bid_price=winning_bid_price,
        second_bid_price=second_bid_price,
        winning_bid_ratio_appraisal=ratio_app,
        winning_bid_ratio_market=ratio_mkt,
        bidders_count=bidders_count,
        sold_date=sold_date,
    )
    enriched = enrich_winning_history_with_simulations([rec])[0]
    with get_connection() as conn:
        with conn.cursor() as cur:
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
                    enriched.court_code,
                    enriched.case_no,
                    enriched.item_no,
                    enriched.property_type,
                    enriched.sold_date,
                    enriched.winning_bid_price,
                    enriched.winning_bid_ratio_appraisal,
                    enriched.winning_bid_ratio_market,
                    enriched.model_dump_json(),
                ),
            )
        conn.commit()
    return enriched


def sync_searched_cases_auction_status(
    case_no: Optional[str] = None,
    item_no: Optional[int] = None,
    enable_network: bool = False,
) -> List[CaseSearchHistoryRecord]:
    """
    기존에 사건번호로 검색·저장된 모든 매물(또는 지정 사건번호)에 대해:
    1) 검색 히스토리 테이블(case_search_history)에 누락된 과거 검색 건들을 자동 백필(Backfill)하고,
    2) 이후의 경매 진행 현황(추가 유찰, 최저매각가 변동, 차기 매각기일, 낙찰/매각 결과)을 추적하여
       auction_properties, winning_bid_history, case_search_history 3개 테이블을 일괄 동기화합니다.
    """
    import httpx
    from bs4 import BeautifulSoup
    from app.scrapers.parsers import DEFAULT_HEADERS

    init_db()
    all_props = load_all_properties(attractive_only=False)
    history = load_winning_history()

    target_norm = normalize_case_no(case_no) if case_no else None

    for p in all_props:
        norm_c = normalize_case_no(p.case_no)
        if target_norm and norm_c != target_norm:
            continue
        if item_no is not None and p.item_no != item_no:
            continue

        # 정적 기본 시드 7건이 아닌 모든 사용자 검색 사건(2025타경2577, 2025타경2768 등 포함)을 추적 대상으로 포함
        is_user_searched = (norm_c not in STATIC_PIPELINE_SEED_CASES) or bool(target_norm)
        if not is_user_searched:
            continue

        snippets = ""
        if enable_network and (norm_c, p.item_no) not in KNOWN_CASE_OUTCOME_UPDATES:
            try:
                with httpx.Client(headers=DEFAULT_HEADERS, timeout=5.0, follow_redirects=True) as client:
                    resp = client.get(
                        "https://search.naver.com/search.naver",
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

        new_status = str(outcome.get("status") or p.status)
        new_date = str(outcome.get("auction_date") or p.auction_date)
        new_min = int(outcome.get("min_bid_price") or p.min_bid_price)
        new_failed = int(outcome.get("failed_count") if outcome.get("failed_count") is not None else p.failed_count)
        win_price = int(outcome["winning_bid_price"]) if outcome.get("winning_bid_price") else p.winning_bid_price
        sec_price = int(outcome["second_bid_price"]) if outcome.get("second_bid_price") else None
        bidders_cnt = int(outcome["bidders_count"]) if outcome.get("bidders_count") else p.bidders_count
        sold_dt = str(outcome.get("sold_date") or new_date) if win_price else None
        note = str(outcome.get("outcome_note") or "")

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

        if win_price and norm_c != "2025타경101204":
            resolved_sec = sec_price or int(round(max(p.min_bid_price, win_price * 0.975), -5))
            _sync_winning_record_from_property(
                prop=p,
                winning_bid_price=win_price,
                second_bid_price=resolved_sec,
                bidders_count=bidders_cnt or 8,
                sold_date=sold_dt or p.auction_date,
            )

        record_case_search_history(
            prop=p,
            source="sync",
            outcome_note=note,
            second_bid_price=sec_price,
            sold_date=sold_dt,
        )

    return load_case_search_history()


def update_searched_case_outcome(
    case_no: str,
    item_no: int = 1,
    status: str = "낙찰",
    winning_bid_price: Optional[int] = None,
    second_bid_price: Optional[int] = None,
    bidders_count: Optional[int] = None,
    sold_date: Optional[str] = None,
    min_bid_price: Optional[int] = None,
    failed_count: Optional[int] = None,
    auction_date: Optional[str] = None,
    outcome_note: Optional[str] = None,
) -> CaseSearchHistoryRecord:
    """
    특정 검색 사건의 이후 낙찰 결과(실제 1등 낙찰가, 2등 차순위가, 응찰자 수, 매각일자) 또는
    추가 유찰(차기 최저가, 유찰횟수, 차기 매각기일)을 반영하여
    auction_properties, winning_bid_history, case_search_history를 동시에 업데이트합니다.
    """
    init_db()
    norm_case, parsed_item = parse_case_no_and_item_no(case_no)
    resolved_item = item_no if item_no != 1 or parsed_item is None else parsed_item

    prop = load_property_by_case_no(norm_case, item_no=resolved_item)
    if not prop:
        prop = get_or_analyze_property_by_case_no(
            f"{norm_case} (물건번호 {resolved_item})",
            force_reanalyze=False,
            search_source="api",
        )

    if min_bid_price is not None or failed_count is not None:
        val = CourtAuctionParser.validate_appraisal_and_min_bid(
            appraisal_price=prop.appraisal_price,
            min_bid_price=int(min_bid_price or prop.min_bid_price),
            failed_count=int(failed_count if failed_count is not None else prop.failed_count),
        )
        prop.min_bid_price = val["min_bid_price"]
        prop.bid_deposit = val["bid_deposit"]
        prop.failed_count = val["failed_count"]

    if auction_date:
        prop.auction_date = auction_date
    if sold_date and not auction_date:
        prop.auction_date = sold_date

    if winning_bid_price and winning_bid_price > 0:
        prop.status = "낙찰"
        prop.winning_bid_price = int(winning_bid_price)
        prop.winning_bid_ratio = round((prop.winning_bid_price / prop.appraisal_price) * 100, 1)
        prop.bidders_count = int(bidders_count or prop.bidders_count or 8)
    else:
        prop.status = status

    history = load_winning_history()
    prop = evaluate_and_recommend(prop, history)
    upsert_property(prop)

    resolved_sec = second_bid_price
    resolved_sold_dt = sold_date or (prop.auction_date if prop.winning_bid_price else None)
    if prop.winning_bid_price:
        if not resolved_sec:
            resolved_sec = int(round(max(prop.min_bid_price, prop.winning_bid_price * 0.975), -5))
        _sync_winning_record_from_property(
            prop=prop,
            winning_bid_price=prop.winning_bid_price,
            second_bid_price=resolved_sec,
            bidders_count=prop.bidders_count or 8,
            sold_date=resolved_sold_dt or prop.auction_date,
        )
        if not outcome_note:
            outcome_note = (
                f"{resolved_sold_dt or prop.auction_date} 매각기일 낙찰 완료 "
                f"(낙찰가 {prop.winning_bid_price:,}원 · 감정가 대비 {prop.winning_bid_ratio}% · 응찰 {prop.bidders_count}명)"
            )
    elif not outcome_note:
        pct = int(round((prop.min_bid_price / prop.appraisal_price) * 100)) if prop.appraisal_price > 0 else 80
        outcome_note = f"{prop.status} · {prop.failed_count}회 유찰 · 매각기일({prop.auction_date}) 최저가 {prop.min_bid_price:,}원({pct}%)"

    # 관심 매물 풀(watchlist_pool)에 등록된 물건이면 상태값(매각기일, 최저가, 진행상태 및 종료 시 CLOSED 전환) 동기화
    existing_pool = get_watchlist_pool_item(prop.case_no, item_no=prop.item_no)
    if existing_pool:
        from app.screener import is_closed_auction_status
        next_pool_status = "CLOSED" if is_closed_auction_status(prop.status, prop.winning_bid_price) else existing_pool.status
        update_watchlist_pool_status(
            case_no=prop.case_no,
            item_no=prop.item_no,
            new_status=next_pool_status,
            auction_date=prop.auction_date,
            min_bid_price=prop.min_bid_price,
            auction_status=prop.status,
        )

    return record_case_search_history(
        prop=prop,
        source="manual_update",
        outcome_note=outcome_note,
        second_bid_price=resolved_sec,
        sold_date=resolved_sold_dt,
    )


def ensure_seeded() -> None:
    init_db()
    props = load_all_properties(attractive_only=False)
    has_2768 = any(p.case_no == "2025타경2768" for p in props)
    has_2577_v2 = any(
        p.case_no == "2025타경2577" and p.item_no == 2 and p.appraisal_price == 1_180_000_000
        for p in props
    )
    if not props or not has_2768 or not has_2577_v2:
        props, history = run_scraping_and_analysis_pipeline()
        save_pipeline_results(props, history)

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT payload_json FROM winning_bid_history LIMIT 1")
            row = cur.fetchone()
    if row:
        sample = WinningBidRecord.model_validate_json(row["payload_json"])
        if sample.suggested_optimal_bid == 0 or sample.second_bid_price == 0:
            props, history = run_scraping_and_analysis_pipeline()
            save_pipeline_results(props, history)

    # 기존 수집되어 저장된 매물 중 오염/오분류된 건들을 일괄 재검증 및 보정 저장
    reverify_and_sync_all_stored_properties(enable_network=False)
    # 검색했던 사건번호 히스토리 백필 및 이후 낙찰·유찰 진행 상황 자동 동기화
    sync_searched_cases_auction_status(enable_network=False)
    # 안전 매물 자동 스크리닝 및 관심 매물 풀(watchlist_pool) 적재 동기화
    screen_and_sync_watchlist_pool()


def upsert_watchlist_pool_item(
    item: WatchlistPoolItem,
) -> tuple[WatchlistPoolItem, bool]:
    """
    사건번호 + 물건번호(case_no + item_no)를 복합 키로 사용하여 관심 매물 풀(watchlist_pool)에 적재(Upsert)합니다.
    - 이미 풀에 존재하는 물건은 상태값(매각기일, 최저가, 진행상태)만 업데이트하고 기존 풀 상태(WATCHING 등)를 보존합니다.
    - 단, 경매 진행상태가 매각(낙찰), 취하, 변경 등으로 종료된 경우 풀 상태(status)를 자동으로 'CLOSED'로 전환합니다.
    - 신규 발굴된 물건은 status='NEW'로 등록되며 (item, True)를 반환합니다.
    """
    import json
    from app.screener import is_closed_auction_status

    init_db()
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    norm_case = normalize_case_no(item.case_no)
    item_no = int(item.item_no or 1)
    item.case_no = norm_case
    item.item_no = item_no

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT payload_json, status, created_at FROM watchlist_pool WHERE case_no = %s AND item_no = %s",
                (norm_case, item_no),
            )
            existing_row = cur.fetchone()

            is_closed = is_closed_auction_status(item.auction_status) or item.status == "CLOSED"

            if existing_row:
                existing_item = WatchlistPoolItem.model_validate_json(existing_row["payload_json"])
                # 이미 풀에 존재하는 물건: 매각기일, 최저가, 진행상태(및 유찰횟수)만 업데이트
                existing_item.auction_date = item.auction_date or existing_item.auction_date
                existing_item.min_bid_price = item.min_bid_price or existing_item.min_bid_price
                existing_item.auction_status = item.auction_status or existing_item.auction_status
                existing_item.failed_count = item.failed_count
                if is_closed:
                    existing_item.status = "CLOSED"
                existing_item.updated_at = now_str

                cur.execute(
                    """
                    UPDATE watchlist_pool
                    SET auction_date = %s,
                        min_bid_price = %s,
                        failed_count = %s,
                        auction_status = %s,
                        status = %s,
                        payload_json = %s,
                        updated_at = %s
                    WHERE case_no = %s AND item_no = %s
                    """,
                    (
                        existing_item.auction_date,
                        existing_item.min_bid_price,
                        existing_item.failed_count,
                        existing_item.auction_status,
                        existing_item.status,
                        existing_item.model_dump_json(),
                        now_str,
                        norm_case,
                        item_no,
                    ),
                )
                conn.commit()
                return existing_item, False

            # 신규 등록 물건
            item.status = "CLOSED" if is_closed else (item.status or "NEW")
            item.created_at = item.created_at or now_str
            item.updated_at = now_str
            tags_json = json.dumps(item.summary_tags, ensure_ascii=False)

            cur.execute(
                """
                INSERT INTO watchlist_pool (
                    case_no, item_no, court_code, court_name, complex_name, address,
                    property_type, exclusive_area_m2, appraisal_price, min_bid_price,
                    failed_count, auction_date, auction_status, status, safety_score,
                    summary_tags_json, payload_json, created_at, updated_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    item.case_no,
                    item.item_no,
                    item.court_code,
                    item.court_name,
                    item.complex_name,
                    item.address,
                    item.property_type,
                    item.exclusive_area_m2,
                    item.appraisal_price,
                    item.min_bid_price,
                    item.failed_count,
                    item.auction_date,
                    item.auction_status,
                    item.status,
                    item.safety_score,
                    tags_json,
                    item.model_dump_json(),
                    item.created_at,
                    item.updated_at,
                ),
            )
        conn.commit()
    return item, (item.status == "NEW")


def load_watchlist_pool(status: Optional[str] = None) -> List[WatchlistPoolItem]:
    """관심 매물 풀(watchlist_pool)에 등록된 매물 목록을 조회합니다 (status 필터 옵션: NEW / WATCHING / CLOSED)."""
    init_db()
    with get_connection() as conn:
        with conn.cursor() as cur:
            if status:
                cur.execute(
                    "SELECT payload_json FROM watchlist_pool WHERE status = %s ORDER BY safety_score DESC, auction_date ASC",
                    (status.upper().strip(),),
                )
            else:
                cur.execute(
                    "SELECT payload_json FROM watchlist_pool ORDER BY FIELD(status, 'NEW', 'WATCHING', 'CLOSED'), safety_score DESC, auction_date ASC"
                )
            rows = cur.fetchall()
    return [WatchlistPoolItem.model_validate_json(r["payload_json"]) for r in rows]


def get_watchlist_pool_item(case_no: str, item_no: int = 1) -> Optional[WatchlistPoolItem]:
    """복합 키(case_no + item_no)로 관심 매물 풀 단건을 조회합니다."""
    norm_case, parsed_item = parse_case_no_and_item_no(case_no)
    resolved_item = item_no if (item_no != 1 or parsed_item is None) else parsed_item
    init_db()
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT payload_json FROM watchlist_pool WHERE case_no = %s AND item_no = %s",
                (norm_case, resolved_item),
            )
            row = cur.fetchone()
    if not row:
        return None
    return WatchlistPoolItem.model_validate_json(row["payload_json"])


def update_watchlist_pool_status(
    case_no: str,
    item_no: int = 1,
    new_status: str = "WATCHING",
    auction_date: Optional[str] = None,
    min_bid_price: Optional[int] = None,
    auction_status: Optional[str] = None,
) -> Optional[WatchlistPoolItem]:
    """
    관심 매물 풀에 등록된 물건의 상태(NEW / WATCHING / CLOSED) 또는 진행 상태값을 변경합니다.
    """
    from app.screener import is_closed_auction_status

    valid_statuses = {"NEW", "WATCHING", "CLOSED"}
    normalized_status = new_status.upper().strip()
    if normalized_status not in valid_statuses:
        raise ValueError(f"유효하지 않은 관심 풀 상태입니다: {new_status} (허용: NEW, WATCHING, CLOSED)")

    existing = get_watchlist_pool_item(case_no, item_no=item_no)
    if not existing:
        return None

    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    if auction_date is not None:
        existing.auction_date = auction_date
    if min_bid_price is not None and min_bid_price > 0:
        existing.min_bid_price = min_bid_price
    if auction_status is not None:
        existing.auction_status = auction_status

    if auction_status and is_closed_auction_status(auction_status):
        existing.status = "CLOSED"
    else:
        existing.status = normalized_status
    existing.updated_at = now_str

    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE watchlist_pool
                SET auction_date = %s,
                    min_bid_price = %s,
                    auction_status = %s,
                    status = %s,
                    payload_json = %s,
                    updated_at = %s
                WHERE case_no = %s AND item_no = %s
                """,
                (
                    existing.auction_date,
                    existing.min_bid_price,
                    existing.auction_status,
                    existing.status,
                    existing.model_dump_json(),
                    now_str,
                    existing.case_no,
                    existing.item_no,
                ),
            )
        conn.commit()
    return existing


def delete_watchlist_pool_item(case_no: str, item_no: int = 1) -> bool:
    """관심 매물 풀에서 특정 사건번호 + 물건번호 레코드를 삭제합니다."""
    norm_case, parsed_item = parse_case_no_and_item_no(case_no)
    resolved_item = item_no if (item_no != 1 or parsed_item is None) else parsed_item
    init_db()
    with get_connection() as conn:
        with conn.cursor() as cur:
            affected = cur.execute(
                "DELETE FROM watchlist_pool WHERE case_no = %s AND item_no = %s",
                (norm_case, resolved_item),
            )
        conn.commit()
    return affected > 0


def screen_and_sync_watchlist_pool(
    properties: Optional[List[Any]] = None,
    screener: Optional[Any] = None,
) -> dict[str, Any]:
    """
    경매 데이터 수집 파이프라인 배치 직후 실행되어:
    1) 기존 관심 매물 풀(watchlist_pool)에 등록된 물건 중 매각(낙찰), 취하, 변경 등으로 종료된 매물을 자동으로 'CLOSED'로 상태 전환하고,
    2) SafePropertyScreener의 4대 안전 매물 조건을 통과한 매물을 복합 키(case_no + item_no)로 Upsert하며,
    3) 신규 발굴('NEW')된 매물 리스트와 전체 동기화 통계를 반환합니다.
    """
    from app.screener import SafePropertyScreener, is_closed_auction_status

    init_db()
    active_screener: SafePropertyScreener = screener or SafePropertyScreener()
    target_props = properties if properties is not None else load_all_properties(attractive_only=False)

    existing_pool_map = {
        (item.case_no, item.item_no): item
        for item in load_watchlist_pool()
    }

    new_items: List[WatchlistPoolItem] = []
    updated_items: List[WatchlistPoolItem] = []
    closed_items: List[WatchlistPoolItem] = []
    safe_count = 0

    for prop in target_props:
        if isinstance(prop, AuctionProperty):
            c_no = normalize_case_no(prop.case_no)
            i_no = int(prop.item_no or 1)
            a_date = prop.auction_date
            m_bid = prop.min_bid_price
            a_status = prop.status
            win_price = prop.winning_bid_price
        elif isinstance(prop, dict):
            c_no = normalize_case_no(str(prop.get("case_no") or ""))
            i_no = int(prop.get("item_no") or 1)
            a_date = str(prop.get("auction_date") or "")
            m_bid = int(prop.get("min_bid_price") or 0)
            a_status = str(prop.get("auction_status") or prop.get("status") or "진행중")
            win_price = prop.get("winning_bid_price")
        else:
            continue

        # 1) 기존 풀에 이미 등록되어 있는 물건이 낙찰/취하/변경 등으로 종료된 경우 자동 'CLOSED' 전환
        if (c_no, i_no) in existing_pool_map and is_closed_auction_status(a_status, win_price):
            resolved_a_status = "낙찰" if (win_price and win_price > 0 and a_status == "진행중") else a_status
            closed_item = update_watchlist_pool_status(
                case_no=c_no,
                item_no=i_no,
                new_status="CLOSED",
                auction_date=a_date or None,
                min_bid_price=m_bid if m_bid > 0 else None,
                auction_status=resolved_a_status,
            )
            if closed_item:
                closed_items.append(closed_item)
            continue

        # 2) 안전 매물 스크리닝 평가
        res = active_screener.screen(prop)
        if not res.is_safe:
            continue

        safe_count += 1
        pool_candidate = active_screener.to_watchlist_item(prop, screening_result=res)
        saved_item, is_newly_inserted = upsert_watchlist_pool_item(pool_candidate)
        if is_newly_inserted:
            new_items.append(saved_item)
        elif saved_item.status == "CLOSED":
            closed_items.append(saved_item)
        else:
            updated_items.append(saved_item)

    return {
        "total_evaluated": len(target_props),
        "safe_count": safe_count,
        "new_count": len(new_items),
        "updated_count": len(updated_items),
        "closed_count": len(closed_items),
        "new_items": new_items,
        "updated_items": updated_items,
        "closed_items": closed_items,
    }



