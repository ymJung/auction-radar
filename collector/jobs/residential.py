"""
서울·경기 주거용 경매 물건(아파트 · 주상복합 · 오피스텔 · 빌라/다세대 · 연립) 실시간 공식 수집 파이프라인.

- 출처: 대한민국 법원경매정보 공식 WebSquare JSON 목록 API (searchControllerMain.on, COURTAUCTION_BASE_URL 환경변수)
- 수집 대상: 서울특별시(11), 경기도(41) 진행중 물건 중 1회 이상 유찰된 물건
- 원천 제외(Hard Filter): 지분매각(공유지분) 감지 시 EXCLUDED_SHARE_SALE 로그만 남기고 활성 매물에서 즉시 제외
"""

from __future__ import annotations

from datetime import date, datetime, timezone
import logging
import re
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

import httpx

from app.analyzer import evaluate_and_recommend
from shared.models import (
    AsilData,
    AuctionProperty,
    BdsPlanetData,
    DiscoData,
    MolitData,
    NaverLandData,
    OfficialPriceData,
    WinningBidRecord,
)
from collector.jobs.country_house import (
    BASE_URL,
    DEFAULT_PAGE_SIZE,
    SEARCH_URL,
    TARGET_SIDO_CODES,
    WARMUP_URL,
    _build_headers,
    _format_ymd,
    _safe_int,
)
from collector.sources.parsers import (
    BdsPlanetScraper,
    CourtAuctionParser,
    clean_scraped_address,
    normalize_case_no,
    resolve_court_code,
    resolve_lawd_cd,
)

logger = logging.getLogger(__name__)

# (소분류 용도코드, 표준 물건종류 라벨, 시도별 최대 페이지 수)
LIVE_RESIDENTIAL_TARGETS: Tuple[Tuple[str, str, int], ...] = (
    ("20104", "아파트", 8),        # 아파트 · 주상복합 (서울·경기 전수)
    ("20110", "오피스텔", 3),      # 오피스텔
    ("20106", "다세대(빌라)", 3),  # 다세대 · 빌라
    ("20105", "다세대(빌라)", 2),  # 연립주택
)

RIGHTS_RISK_KEYWORDS: Tuple[str, ...] = (
    "유치권",
    "법정지상권",
    "분묘기지권",
    "선순위임차인",
    "선순위 임차인",
    "보증금인수",
    "보증금 인수",
    "대항력",
    "위반건축물",
    "재매각",
    "대지권미등기",
    "대지권 미등기",
    "토지별도등기",
    "선순위가처분",
    "선순위 가처분",
    "선순위가등기",
    "선순위 가등기",
    "임차권등기",
    "매수인 인수",
    "매수인인수",
)


def _normalize_property_type(raw_usg_nm: str, fallback_label: str, address: str) -> str:
    combined = f"{raw_usg_nm or ''} {address or ''}"
    if "주상복합" in combined:
        return "주상복합"
    if "오피스텔" in (raw_usg_nm or ""):
        return "오피스텔"
    if "아파트" in (raw_usg_nm or ""):
        return "아파트"
    if any(k in (raw_usg_nm or "") for k in ("다세대", "연립", "빌라")):
        return "다세대(빌라)"
    if any(k in (raw_usg_nm or "") for k in ("단독", "다가구")):
        return "단독주택"
    if any(k in (raw_usg_nm or "") for k in ("상가", "근린")):
        return "상가·근린"
    return fallback_label


def _extract_area_from_row(row: Dict[str, Any]) -> float:
    """
    대법원 목록 행에서 전용면적을 추출합니다.
    - 소수점 3~4자리(예: 28.306㎡) 오파싱 방지를 위해 앞 경계(?<![0-9\\.])를 적용합니다.
    - 파싱 실패 시 84.0㎡/45.0㎡ 같은 임의 폴백을 금지하고 0.0을 반환하여 AREA_UNVERIFIED로 마킹되게 합니다.
    """
    conv = str(row.get("convAddr") or "")
    area_list = str(row.get("areaList") or "")
    combined = f"{conv} {area_list}".strip()

    orig = CourtAuctionParser.extract_original_exclusive_area_m2(combined, fallback_area_m2=0.0)
    if orig >= 5.0:
        return round(orig, 2)

    m = re.search(r"(?<![0-9\.])(\d{1,4}(?:\.\d{1,4})?)\s*(?:㎡|m2|m²)", combined)
    if m:
        val = float(m.group(1))
        if 5.0 <= val <= 400.0:
            return round(val, 2)
    return 0.0


def _extract_structure_from_conv(conv_addr: str) -> str:
    s = conv_addr or ""
    for pat, label in (
        (r"철골철근콘크리트", "철골철근콘크리트조"),
        (r"철근콘크리트", "철근콘크리트조"),
        (r"벽돌|연와|조적", "벽돌/조적조"),
        (r"경량철골|철골", "철골조"),
    ):
        if re.search(pat, s):
            return label
    return "철근콘크리트조"


def _extract_complex_label(address: str, dong_name: str, prop_type: str) -> str:
    # 괄호 안 단지명 추출: '(삼성동,삼성동센트럴아이파크)' -> '삼성동센트럴아이파크'
    m = re.search(r"\([^,)]+,\s*([^)]+)\)", address or "")
    if m:
        cand = m.group(1).strip()
        if cand and len(cand) >= 2:
            return cand
    return f"{dong_name} ({prop_type})"


def _build_auction_property_from_court_row(
    row: Dict[str, Any],
    fallback_type: str,
    history: List[WinningBidRecord],
) -> Optional[AuctionProperty]:
    """
    대법원 목록 행(dlt_srchResult)을 AuctionProperty로 변환하고 평가합니다.
    지분매각(공유지분) 감지 시 EXCLUDED_SHARE_SALE 로그만 남기고 None을 반환(원천 제외)합니다.
    """
    raw_case = str(row.get("srnSaNo") or "").strip()
    if not raw_case:
        return None
    case_no = normalize_case_no(raw_case)
    item_no = _safe_int(row.get("maemulSer"), 1)
    bo_cd = str(row.get("boCd") or "").strip()
    court_name = str(row.get("jiwonNm") or "").strip() or "서울중앙지방법원"
    court_code = bo_cd.lstrip("B") if bo_cd else resolve_court_code(court_name)

    raw_addr = str(row.get("printSt") or "").strip()
    if not raw_addr:
        raw_addr = " ".join(
            str(row.get(k) or "").strip()
            for k in ("hjguSido", "hjguSigu", "hjguDong", "daepyoLotno")
            if row.get(k)
        )
    if not raw_addr:
        return None
    address = clean_scraped_address(raw_addr)

    usg_nm = str(row.get("dspslUsgNm") or "").strip()
    prop_type = _normalize_property_type(usg_nm, fallback_type, address)
    # 단독/다가구는 전원주택 전용 탭에서 별도 관리하므로 여기서는 집합건물/주거용 중심으로 정리
    if prop_type in ("단독주택", "상가·근린") and fallback_type in ("아파트", "다세대(빌라)", "오피스텔"):
        if "오피스텔" in usg_nm:
            prop_type = "오피스텔"
        elif "아파트" in usg_nm:
            prop_type = "아파트"
        else:
            return None

    appraisal_price = _safe_int(row.get("gamevalAmt"), 0)
    min_bid_price = _safe_int(row.get("notifyMinmaePrice1"), 0) or _safe_int(row.get("minmaePrice"), 0)
    failed_count = _safe_int(row.get("yuchalCnt"), 0)
    auction_date = _format_ymd(row.get("maeGiil"))

    if appraisal_price <= 0 or min_bid_price <= 0 or not auction_date:
        return None

    conv_addr = str(row.get("convAddr") or "").strip()
    mul_bigo = str(row.get("mulBigo") or "").strip()
    maejibun = str(row.get("maejibun") or "").strip()
    area_list = str(row.get("areaList") or "").strip()

    orig_area = _extract_area_from_row(row)
    share_scan_text = " ".join(p for p in (mul_bigo, maejibun, area_list, conv_addr) if p)

    # 지분매각(공유지분) 원천 제외 (Hard Filter)
    share_info = CourtAuctionParser.analyze_share_sale(
        text=share_scan_text,
        address=address,
        property_type=prop_type,
        exclusive_area_m2=orig_area,
        appraisal_price=appraisal_price,
    )
    if share_info["is_share_sale"] or (
        maejibun and re.search(r"지분|/|분의|중", maejibun) and not re.search(r"대지권|토지지분", maejibun)
    ):
        logger.warning(
            "[EXCLUDED_SHARE_SALE] live_collector skipped case_no=%s item_no=%s original_exclusive_area_m2=%.2f reason=%s snippet=%r",
            case_no,
            item_no,
            orig_area,
            share_info["reason"] or f"매각지분 표기: {maejibun}",
            share_info["snippet"] or share_scan_text[:120],
        )
        return None

    # 비고란 특수권리·인수 리스크 판별
    matched_risks = [kw for kw in RIGHTS_RISK_KEYWORDS if kw in mul_bigo]
    has_rights_defect = len(matched_risks) > 0
    has_tenant = any(k in mul_bigo for k in ("선순위임차인", "선순위 임차인", "대항력", "보증금인수", "보증금 인수", "임차권등기"))
    occupant_type = "임차인" if has_tenant else "소유자"

    if mul_bigo:
        base_right_info = (
            f"⚠️ 법원 비고 확인 필요 ({', '.join(matched_risks)}): {mul_bigo[:220]}"
            if has_rights_defect
            else f"법원 목록 비고: {mul_bigo[:220]} (입찰 전 매각물건명세서·등기부 최종 확인)"
        )
    else:
        base_right_info = "대법원 목록 비고 특이사항 없음 (말소기준권리·인수권리는 입찰 전 매각물건명세서 최종 확인)"

    occupancy_detail = (
        f"법원 비고상 임차/대항력 주의 표기 확인 ({mul_bigo[:120]})"
        if has_tenant
        else "대법원 실시간 목록 수집 건 (특이 임차인 표기 없음 · 현황조사서 상세 확인 권장)"
    )

    lawd_cd, bjdong_cd, dong_name = resolve_lawd_cd(address, fallback_dong=str(row.get("hjguDong") or ""))
    complex_name = _extract_complex_label(address, dong_name, prop_type)
    households = (
        BdsPlanetScraper.verify_household_count(
            address=address,
            complex_name=complex_name,
            enable_network=False,
        )
        if "아파트" in prop_type or "주상복합" in prop_type
        else 0
    )

    # 감정가 기반 합리적 기준 시세 추정 (정밀분석 실행 시 6대 사이트 실시간 교차검증으로 교체)
    est_market = int(round(appraisal_price * 1.02, -5))
    # 실제 전세 매물/실거래 표본이 0건이므로 일괄비율(62~68%) 자동 생성 금지 -> 0(미확인) 처리
    est_jeonse = 0
    est_official = int(round(appraisal_price * 0.68, -5))
    est_ins_126 = int(round(est_official * 1.26, -4))
    pyeong = (orig_area / 3.3058) if orig_area > 0 else 0.0
    price_per_pyeong = int(round(est_market / pyeong, -4)) if pyeong > 0 else 0
    area_unverified = orig_area <= 0.0

    bid_deposit = int(round(min_bid_price * (0.20 if "재매각" in mul_bigo else 0.10), -4))
    structure = _extract_structure_from_conv(conv_addr)

    prop = AuctionProperty(
        court_code=court_code,
        case_no=case_no,
        item_no=item_no,
        court_name=court_name,
        property_type=prop_type,
        address=address,
        exclusive_area_m2=orig_area,
        original_exclusive_area_m2=orig_area,
        land_share_m2=0.0,
        area_verification_status="AREA_UNVERIFIED" if area_unverified else "VERIFIED",
        land_share_unverified=True,
        appraisal_price=appraisal_price,
        min_bid_price=min_bid_price,
        bid_deposit=bid_deposit,
        failed_count=failed_count,
        auction_date=auction_date,
        status="유찰(차기진행)" if failed_count >= 1 else "진행중",
        has_tenant=has_tenant,
        occupant_type=occupant_type,
        occupancy_detail=occupancy_detail,
        has_rights_defect=has_rights_defect,
        base_right_info=base_right_info,
        assumed_rights_amount=0,
        is_share_auction=False,
        is_share_sale=False,
        unpaid_mgmt_fee=0,
        unpaid_mgmt_months=0,
        unpaid_mgmt_note="대법원 목록 수집 건 (입찰 전 관리사무소 공용관리비 미납 여부 확인 필요)",
        disco=DiscoData(
            nearby_sold_price_avg=est_market,
            recent_sold_case=f"{dong_name} 감정가 기준 추정 (정밀분석 시 실매각 교차검증)",
            price_per_pyeong=price_per_pyeong,
            distance_m=150,
        ),
        molit=MolitData(
            dong_name=dong_name or str(row.get("hjguDong") or ""),
            lawd_cd=lawd_cd,
            bjdong_cd=bjdong_cd,
            total_tx_count=0,
            similar_area_avg_price=est_market,
            min_deal_price=int(round(est_market * 0.94, -5)),
            max_deal_price=int(round(est_market * 1.06, -5)),
            recent_trend="대법원 실시간 수집 (정밀분석 클릭 시 국토부 실거래 조회)",
            transactions=[],
        ),
        asil=AsilData(
            is_redev_zone=False,
            redev_zone_name="일반 주거지역 (정밀분석 시 확인)",
            redev_stage="미조회",
            asil_case_summary=f"대법원 공식 목록 수집 건 ({usg_nm or prop_type})",
        ),
        bdsplanet=BdsPlanetData(
            approval_date="2012-01-01",
            built_year=2012,
            building_age_years=14,
            age_condition_grade="양호(추정)",
            total_floors=15 if "아파트" in prop_type else 5,
            household_count=households,
            structure_type=structure,
        ),
        official_price=OfficialPriceData(
            reference_year=2026,
            official_price=est_official,
            jeonse_insurance_limit=est_ins_126,
            can_zero_gap_invest=False,
        ),
        naver_land=NaverLandData(
            complex_or_area_name=complex_name,
            asking_sale_min=0,
            asking_sale_avg=0,
            asking_jeonse_avg=est_jeonse,
            active_listing_count=0,
            jeonse_listing_count=0,
            jeonse_is_verified=False,
            verified_property_type=prop_type,
            verification_source="대법원 법원경매정보 공식 용도코드",
        ),
    )
    evaluated = evaluate_and_recommend(prop, history)
    if evaluated.is_share_sale or evaluated.filter_status == "EXCLUDED_SHARE_SALE":
        return None
    return evaluated


def collect_live_residential_auctions(
    sido_codes: Tuple[Tuple[str, str], ...] = TARGET_SIDO_CODES,
    targets: Tuple[Tuple[str, str, int], ...] = LIVE_RESIDENTIAL_TARGETS,
    min_failed_count: int = 1,
    delay_sec: float = 0.85,
    progress_cb: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    """
    대법원 법원경매정보 공식 API에서 서울·경기 주거용 경매(아파트·오피스텔·빌라·연립)
    중 진행 예정 & 유찰 조건을 만족하는 물건을 실시간 수집해 DB에 저장(Upsert)합니다.
    기존에 정밀분석된 매물은 상세 데이터를 보존하면서 최신 기일·최저가·유찰횟수만 안전 갱신합니다.
    """
    from app.database import (
        load_all_properties,
        load_winning_history,
        screen_and_sync_watchlist_pool,
        upsert_property,
    )

    from shared.auction_utils import (
        AuctionMergeIntegrityError,
        assert_auction_merge_integrity,
        make_auction_composite_key,
    )

    today_str = date.today().isoformat()
    history = load_winning_history()
    existing_props = load_all_properties(attractive_only=False)
    existing_by_composite_key: Dict[Tuple[str, str, int], AuctionProperty] = {
        make_auction_composite_key(p.court_code, p.case_no, p.item_no, p.court_name): p
        for p in existing_props
    }

    stats: Dict[str, Any] = {
        "ok": True,
        "started_at": datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S"),
        "scanned_rows": 0,
        "matched_candidates": 0,
        "inserted_new": 0,
        "updated_existing": 0,
        "excluded_share_sale": 0,
        "merge_mismatch_aborted": 0,
        "skipped_low_failed": 0,
        "skipped_past_date": 0,
        "ip_blocked": False,
        "by_type": {},
        "errors": [],
    }

    seen_keys: set[Tuple[str, str, int]] = set()

    if not BASE_URL:
        stats["ok"] = False
        stats["errors"].append("COURTAUCTION_BASE_URL is not configured in .env")
        return stats

    with httpx.Client(timeout=20.0, follow_redirects=True) as client:
        try:
            client.get(WARMUP_URL, headers=_build_headers())
            time.sleep(max(0.8, delay_sec))
        except Exception as exc:
            stats["errors"].append(f"warmup_failed: {exc}")

        for sd_cd, sd_name in sido_codes:
            if stats["ip_blocked"]:
                break
            for scl_cd, type_label, max_pages in targets:
                if stats["ip_blocked"]:
                    break
                page_no = 1
                total_cnt: Optional[int] = None
                fetched = 0

                while page_no <= max_pages:
                    payload = {
                        "dma_pageInfo": {
                            "pageNo": page_no,
                            "pageSize": DEFAULT_PAGE_SIZE,
                            "bfPageNo": "" if page_no == 1 else str(page_no - 1),
                            "startRowNo": str((page_no - 1) * DEFAULT_PAGE_SIZE + 1),
                            "totalCnt": "" if total_cnt is None else str(total_cnt),
                            "totalYn": "Y" if page_no == 1 else "N",
                            "groupTotalCount": "",
                        },
                        "dma_srchGdsDtlSrchInfo": {
                            "bidDvsCd": "000331",
                            "mvprpRletDvsCd": "00031R",
                            "cortAuctnSrchCondCd": "0004602",
                            "rprsAdongSdCd": sd_cd,
                            "rprsAdongSggCd": "",
                            "rprsAdongEmdCd": "",
                            "lclDspslGdsLstUsgCd": "20000",
                            "mclDspslGdsLstUsgCd": "20100",
                            "sclDspslGdsLstUsgCd": scl_cd,
                            "notifyLoc": "off",
                            "pgmId": "PGJ151F01",
                            "cortStDvs": "2",
                            "statNum": 1,
                        },
                    }
                    try:
                        resp = client.post(
                            SEARCH_URL,
                            json=payload,
                            headers=_build_headers(
                                f"{BASE_URL}/pgj/index.on?w2xPath=/pgj/ui/pgj100/PGJ151M01.xml"
                            ),
                        )
                    except Exception as exc:
                        stats["errors"].append(f"{sd_name} {type_label} p{page_no}: {exc}")
                        break

                    if resp.status_code != 200:
                        stats["errors"].append(f"{sd_name} {type_label} p{page_no} HTTP {resp.status_code}")
                        if resp.status_code in (403, 429):
                            stats["ip_blocked"] = True
                        break

                    try:
                        data = (resp.json() or {}).get("data") or {}
                    except Exception as exc:
                        stats["errors"].append(f"{sd_name} {type_label} p{page_no} json_err: {exc}")
                        break

                    if data.get("ipcheck") is False:
                        stats["ip_blocked"] = True
                        stats["errors"].append(f"{sd_name} {type_label} p{page_no} ipcheck=False")
                        break

                    if total_cnt is None:
                        total_cnt = _safe_int((data.get("dma_pageInfo") or {}).get("totalCnt"), 0)

                    rows = data.get("dlt_srchResult") or []
                    if not rows:
                        break

                    for row in rows:
                        stats["scanned_rows"] += 1
                        raw_case = str(row.get("srnSaNo") or "").strip()
                        if not raw_case:
                            continue
                        norm_case = normalize_case_no(raw_case)
                        item_no = _safe_int(row.get("maemulSer"), 1)
                        row_court_name = str(row.get("jiwonNm") or "").strip()
                        row_court_code = str(row.get("boCd") or "").strip().lstrip("B")
                        key = make_auction_composite_key(
                            row_court_code, norm_case, item_no, row_court_name
                        )
                        if key in seen_keys:
                            continue

                        failed_cnt = _safe_int(row.get("yuchalCnt"), 0)
                        if failed_cnt < min_failed_count:
                            stats["skipped_low_failed"] += 1
                            continue

                        auction_dt = _format_ymd(row.get("maeGiil"))
                        if not auction_dt or auction_dt < today_str:
                            stats["skipped_past_date"] += 1
                            continue

                        seen_keys.add(key)

                        # 기존 저장된 매물이면 복합키(법원코드·사건번호·물건번호) 및 주소·법정동코드 일치 검증 후 최신화
                        existing = existing_by_composite_key.get(key)
                        if existing is not None:
                            row_addr = str(row.get("printSt") or row.get("hjguSido") or "").strip()
                            try:
                                assert_auction_merge_integrity(
                                    base_court_code=existing.court_code,
                                    incoming_court_code=row_court_code,
                                    base_court_name=existing.court_name,
                                    incoming_court_name=row_court_name,
                                    base_lawd_cd=existing.molit.lawd_cd if existing.molit else "",
                                    base_address=existing.address,
                                    incoming_address=row_addr,
                                    case_no=norm_case,
                                    item_no=item_no,
                                    context="residential.sync_merge",
                                )
                            except AuctionMergeIntegrityError as exc:
                                stats["merge_mismatch_aborted"] += 1
                                stats["errors"].append(str(exc))
                                continue
                            if existing.is_share_sale or existing.filter_status == "EXCLUDED_SHARE_SALE":
                                stats["excluded_share_sale"] += 1
                                continue
                            new_min = _safe_int(row.get("notifyMinmaePrice1"), 0) or _safe_int(row.get("minmaePrice"), 0)
                            changed = False
                            if auction_dt and existing.auction_date != auction_dt:
                                existing.auction_date = auction_dt
                                changed = True
                            if new_min > 0 and existing.min_bid_price != new_min:
                                existing.min_bid_price = new_min
                                existing.bid_deposit = int(round(new_min * 0.10, -4))
                                changed = True
                            if existing.failed_count != failed_cnt:
                                existing.failed_count = failed_cnt
                                changed = True
                            if existing.status not in ("진행중", "유찰(차기진행)"):
                                existing.status = "유찰(차기진행)" if failed_cnt >= 1 else "진행중"
                                changed = True
                            if changed:
                                existing = evaluate_and_recommend(existing, history)
                                upsert_property(existing)
                                stats["updated_existing"] += 1
                            stats["matched_candidates"] += 1
                            stats["by_type"][existing.property_type] = stats["by_type"].get(existing.property_type, 0) + 1
                            continue

                        built = _build_auction_property_from_court_row(row, type_label, history)
                        if built is None:
                            stats["excluded_share_sale"] += 1
                            continue

                        upsert_property(built)
                        existing_by_composite_key[key] = built
                        stats["inserted_new"] += 1
                        stats["matched_candidates"] += 1
                        stats["by_type"][built.property_type] = stats["by_type"].get(built.property_type, 0) + 1

                    fetched += len(rows)
                    if progress_cb:
                        progress_cb(
                            f"[{sd_name} · {type_label}] {page_no}p 스캔 ({fetched}/{total_cnt}건) · 신규 {stats['inserted_new']}건 / 지분제외 {stats['excluded_share_sale']}건"
                        )

                    if total_cnt and fetched >= total_cnt:
                        break
                    if len(rows) < DEFAULT_PAGE_SIZE:
                        break

                    page_no += 1
                    time.sleep(delay_sec)

                time.sleep(delay_sec * 0.7)

    try:
        wl_res = screen_and_sync_watchlist_pool()
        stats["watchlist_safe_count"] = wl_res.get("safe_count", 0)
    except Exception as exc:
        stats["errors"].append(f"watchlist_sync: {exc}")

    stats["finished_at"] = datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S")
    return stats
