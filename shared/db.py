"""Shared MySQL connection manager and schema initializer for both `collector` and `app`."""

from __future__ import annotations

from contextlib import contextmanager
from typing import Generator

import pymysql
from pymysql.cursors import DictCursor

from shared.config import settings

_INITIALIZED_DB_KEYS: set[tuple[str, int, str]] = set()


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


def init_db(force: bool = False) -> None:
    db_key = (settings.MYSQL_HOST, int(settings.MYSQL_PORT), settings.MYSQL_DATABASE)
    if not force and db_key in _INITIALIZED_DB_KEYS:
        return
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
                    lat DOUBLE NULL,
                    lng DOUBLE NULL,
                    payload_json LONGTEXT NOT NULL,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                    PRIMARY KEY (court_code, case_no, item_no),
                    INDEX idx_case_item (case_no, item_no)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                """
            )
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
            if "lat" not in cols:
                cur.execute(
                    "ALTER TABLE auction_properties ADD COLUMN lat DOUBLE NULL AFTER attractiveness_score"
                )
            if "lng" not in cols:
                cur.execute(
                    "ALTER TABLE auction_properties ADD COLUMN lng DOUBLE NULL AFTER lat"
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

            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS large_apt_alert_log (
                    case_no VARCHAR(64) NOT NULL,
                    item_no INT NOT NULL DEFAULT 1,
                    household_count INT NOT NULL DEFAULT 0,
                    last_notified_failed_count INT NOT NULL DEFAULT 0,
                    last_notified_min_bid BIGINT NOT NULL DEFAULT 0,
                    last_notified_at VARCHAR(32) NOT NULL DEFAULT '',
                    PRIMARY KEY (case_no, item_no),
                    INDEX idx_large_apt_notified_at (last_notified_at)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                """
            )

            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS country_house_auctions (
                    court_code VARCHAR(16) NOT NULL,
                    case_no VARCHAR(64) NOT NULL,
                    item_no INT NOT NULL DEFAULT 1,
                    sido VARCHAR(32) NOT NULL DEFAULT '',
                    sigungu VARCHAR(64) NOT NULL DEFAULT '',
                    house_category VARCHAR(32) NOT NULL DEFAULT '단독주택',
                    status VARCHAR(32) NOT NULL DEFAULT '진행중',
                    min_bid_price BIGINT NOT NULL DEFAULT 0,
                    appraisal_price BIGINT NOT NULL DEFAULT 0,
                    failed_count INT NOT NULL DEFAULT 0,
                    auction_date VARCHAR(32) NOT NULL DEFAULT '',
                    building_area_m2 DOUBLE NOT NULL DEFAULT 0.0,
                    land_area_m2 DOUBLE NOT NULL DEFAULT 0.0,
                    built_year INT NULL,
                    is_share_auction TINYINT(1) NOT NULL DEFAULT 0,
                    detail_fetched TINYINT(1) NOT NULL DEFAULT 0,
                    lat DOUBLE NULL,
                    lng DOUBLE NULL,
                    payload_json LONGTEXT NOT NULL,
                    created_at VARCHAR(32) NOT NULL DEFAULT '',
                    updated_at VARCHAR(32) NOT NULL DEFAULT '',
                    PRIMARY KEY (court_code, case_no, item_no),
                    INDEX idx_ch_region (sido, sigungu),
                    INDEX idx_ch_category (house_category),
                    INDEX idx_ch_auction_date (auction_date),
                    INDEX idx_ch_built_year (built_year),
                    INDEX idx_ch_min_bid (min_bid_price)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                """
            )

            # ---- Collector <-> App DB Contract Tables ----
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS collector_jobs (
                    id BIGINT NOT NULL AUTO_INCREMENT,
                    job_type VARCHAR(64) NOT NULL,
                    dedupe_key VARCHAR(128) NOT NULL DEFAULT '',
                    payload_json LONGTEXT NOT NULL,
                    status VARCHAR(32) NOT NULL DEFAULT 'PENDING',
                    progress_message VARCHAR(512) NOT NULL DEFAULT '',
                    result_json LONGTEXT NULL,
                    error_message TEXT NULL,
                    requested_by VARCHAR(64) NOT NULL DEFAULT 'web',
                    worker_id VARCHAR(64) NOT NULL DEFAULT '',
                    created_at VARCHAR(32) NOT NULL,
                    started_at VARCHAR(32) NULL,
                    finished_at VARCHAR(32) NULL,
                    updated_at VARCHAR(32) NOT NULL,
                    PRIMARY KEY (id),
                    INDEX idx_cj_status_created (status, created_at),
                    INDEX idx_cj_type_status (job_type, status),
                    INDEX idx_cj_dedupe (job_type, dedupe_key, status)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                """
            )

            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS collector_runs (
                    id BIGINT NOT NULL AUTO_INCREMENT,
                    job_type VARCHAR(64) NOT NULL,
                    trigger_source VARCHAR(32) NOT NULL DEFAULT 'schedule',
                    status VARCHAR(32) NOT NULL DEFAULT 'RUNNING',
                    scanned_count INT NOT NULL DEFAULT 0,
                    inserted_count INT NOT NULL DEFAULT 0,
                    updated_count INT NOT NULL DEFAULT 0,
                    excluded_count INT NOT NULL DEFAULT 0,
                    message VARCHAR(512) NOT NULL DEFAULT '',
                    details_json LONGTEXT NULL,
                    started_at VARCHAR(32) NOT NULL,
                    finished_at VARCHAR(32) NULL,
                    PRIMARY KEY (id),
                    INDEX idx_cr_type_started (job_type, started_at)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                """
            )

            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS collector_heartbeat (
                    worker_id VARCHAR(64) NOT NULL,
                    status VARCHAR(32) NOT NULL DEFAULT 'IDLE',
                    current_job_id BIGINT NULL,
                    current_job_type VARCHAR(64) NULL,
                    last_heartbeat_at VARCHAR(32) NOT NULL,
                    started_at VARCHAR(32) NOT NULL,
                    meta_json TEXT NULL,
                    PRIMARY KEY (worker_id)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                """
            )

            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS property_location_cache (
                    court_code VARCHAR(16) NOT NULL DEFAULT '000210',
                    case_no VARCHAR(64) NOT NULL,
                    item_no INT NOT NULL DEFAULT 1,
                    lat DOUBLE NULL,
                    lng DOUBLE NULL,
                    nearest_elem_name VARCHAR(128) NOT NULL DEFAULT '',
                    nearest_elem_dist_m INT NULL,
                    nearest_middle_name VARCHAR(128) NOT NULL DEFAULT '',
                    nearest_middle_dist_m INT NULL,
                    schools_800m_count INT NOT NULL DEFAULT 0,
                    academy_500m_count INT NOT NULL DEFAULT 0,
                    academy_800m_count INT NOT NULL DEFAULT 0,
                    school_tier VARCHAR(8) NOT NULL DEFAULT 'C',
                    school_tier_label VARCHAR(64) NOT NULL DEFAULT '',
                    station_name VARCHAR(64) NOT NULL DEFAULT '',
                    station_lines_json TEXT NOT NULL,
                    station_dist_m INT NULL,
                    station_walk_min INT NULL,
                    nearby_station_count INT NOT NULL DEFAULT 0,
                    source VARCHAR(32) NOT NULL DEFAULT 'offline',
                    updated_at VARCHAR(32) NOT NULL DEFAULT '',
                    PRIMARY KEY (court_code, case_no, item_no),
                    INDEX idx_plc_case_item (case_no, item_no)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                """
            )
        conn.commit()
    _INITIALIZED_DB_KEYS.add(db_key)
