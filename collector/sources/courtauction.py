"""
대법원 법원경매정보 공식 JSON API 기반 실시간 사건 진행/낙찰/종료 상태 동기화 모듈 (COURTAUCTION_BASE_URL 환경변수 사용).

- PGJ15A (/pgj/pgj15A/selectAuctnCsSrchRslt.on): 사건상세조회 (진행중·낙찰·취하·종국 모두 조회 가능, 실제 낙찰가 dspslAmt 포함)
- PGJ15B (/pgj/pgj15B/selectAuctnCsSrchRslt.on): 물건상세조회 (현재 진행중인 최신 매각기일·최저매각가격·유찰횟수 조회)
"""

from __future__ import annotations

from datetime import date
import logging
import re
import time
from typing import Any, Dict, List, Optional

import httpx

from shared.config import settings
from shared.auction_utils import (
    analyze_share_sale,
    clean_scraped_address,
    extract_original_exclusive_area_m2,
    normalize_case_no,
    resolve_court_code,
)

# 서울·수도권 주요 지방법원·지원 공식 코드 탐색 우선순위 (법원명 미지정 단건 조회용)
CAPITAL_COURT_SEARCH_ORDER: tuple[str, ...] = (
    "B000210",  # 서울중앙
    "B000211",  # 서울동부
    "B000212",  # 서울남부
    "B000213",  # 서울북부
    "B000215",  # 서울서부
    "B000250",  # 수원
    "B000251",  # 성남
    "B000254",  # 안양
    "B250826",  # 안산
    "B000253",  # 평택
    "B000252",  # 여주
    "B000214",  # 의정부
    "B214807",  # 고양
    "B214804",  # 남양주
    "B000240",  # 인천
    "B000241",  # 부천
)

SCL_USAGE_CODE_TO_TYPE: Dict[str, str] = {
    "20104": "아파트",
    "20110": "오피스텔",
    "20106": "다세대(빌라)",
    "20105": "다세대(빌라)",
    "20101": "단독주택",
    "20102": "단독주택",
    "20103": "근린주택",
}

logger = logging.getLogger(__name__)

COURT_BASE_URL = settings.COURTAUCTION_BASE_URL
COURT_WARMUP_URL = f"{COURT_BASE_URL}/pgj/index.on?w2xPath=/pgj/ui/pgj100/PGJ159M00.xml" if COURT_BASE_URL else ""
COURT_CASE_DETAIL_URL = f"{COURT_BASE_URL}/pgj/pgj15A/selectAuctnCsSrchRslt.on" if COURT_BASE_URL else ""
COURT_ITEM_DETAIL_URL = f"{COURT_BASE_URL}/pgj/pgj15B/selectAuctnCsSrchRslt.on" if COURT_BASE_URL else ""

# 주소 시군구 기반 서울·경기 관할법원 공식 코드 추정 매핑
ADDRESS_JURISDICTION_COURTS: List[tuple[tuple[str, ...], tuple[str, ...]]] = [
    (("강남구", "서초구", "관악구", "동작구", "종로구", "중구"), ("B000210",)),
    (("송파구", "강동구", "광진구", "성동구"), ("B000211",)),
    (("영등포구", "강서구", "양천구", "구로구", "금천구"), ("B000212",)),
    (("노원구", "도봉구", "강북구", "중랑구", "동대문구", "성북구"), ("B000213",)),
    (("마포구", "서대문구", "은평구", "용산구"), ("B000215", "B000210")),
    (("남양주시", "구리시", "가평군"), ("B214804", "B000214")),
    (("고양시", "파주시"), ("B214807", "B000214")),
    (("의정부시", "양주시", "포천시", "동두천시", "연천군", "철원군"), ("B000214",)),
    (("부천시", "김포시"), ("B000241", "B000240")),
    (("인천",), ("B000240",)),
    (("성남시", "하남시", "광주시"), ("B000251", "B000250")),
    (("수원시", "용인시", "화성시", "오산시"), ("B000250", "B000240")),
    (("안산시", "광명시", "시흥시"), ("B250826", "B000250")),
    (("안양시", "군포시", "의왕시", "과천시"), ("B000254", "B000250")),
    (("평택시", "안성시"), ("B000253", "B000250")),
    (("여주시", "이천시", "양평군"), ("B000252", "B000250")),
]


def _court_headers(referer: str) -> Dict[str, str]:
    return {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept": "application/json",
        "Content-Type": "application/json; charset=UTF-8",
        "Origin": COURT_BASE_URL,
        "Referer": referer,
        "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
        "SC-Userid": "SYSTEM",
        "submissionid": "mf_wfm_mainFrame_sbm_selectAuctnCsSrchRslt",
    }


def _fmt_ymd(ymd: Optional[str]) -> str:
    s = re.sub(r"[^0-9]", "", str(ymd or ""))
    if len(s) == 8:
        return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    return ""


def case_no_to_sa_no(case_no: str) -> str:
    """'2024타경5531' -> '20240130005531' (대법원 내부 14자리 사건번호)"""
    norm = normalize_case_no(case_no)
    m = re.match(r"^(\d{4})타경(\d+)$", norm)
    if not m:
        return ""
    return f"{m.group(1)}0130{int(m.group(2)):06d}"


def normalize_b_court_code(code: Optional[str]) -> str:
    c = str(code or "").strip().upper()
    if not c:
        return ""
    return c if c.startswith("B") else f"B{c}"


def infer_candidate_court_codes(
    court_code: str = "",
    court_name: str = "",
    address: str = "",
) -> List[str]:
    """DB 법원코드·법원명·소재지 주소에서 대법원 조회 후보 법원코드 목록을 중복 없이 우선순위대로 생성합니다."""
    candidates: List[str] = []

    def _add(code: str) -> None:
        nc = normalize_b_court_code(code)
        if nc and nc not in candidates:
            candidates.append(nc)

    if court_name:
        _add(resolve_court_code(court_name))
    if court_code:
        _add(court_code)
    if address:
        for keywords, codes in ADDRESS_JURISDICTION_COURTS:
            if any(kw in address for kw in keywords):
                for cc in codes:
                    _add(cc)
    if not candidates:
        _add("B000210")
    return candidates


def create_courtauction_session(timeout: float = 15.0) -> httpx.Client:
    """대법원 법원경매정보 세션 쿠키를 워밍업한 httpx.Client를 반환합니다."""
    client = httpx.Client(timeout=timeout, follow_redirects=True)
    if not COURT_WARMUP_URL:
        return client
    try:
        client.get(
            COURT_WARMUP_URL,
            headers={
                "User-Agent": _court_headers(COURT_WARMUP_URL)["User-Agent"],
                "Accept-Language": "ko-KR,ko;q=0.9",
            },
        )
        time.sleep(0.35)
    except Exception:
        pass
    return client


def fetch_courtauction_live_status(
    case_no: str,
    item_no: int = 1,
    court_code: str = "",
    court_name: str = "",
    address: str = "",
    appraisal_price: int = 0,
    client: Optional[httpx.Client] = None,
    delay_sec: float = 0.2,
) -> Optional[Dict[str, Any]]:
    """
    대법원 법원경매정보 공식 API에서 단일 사건/물건의 최신 진행·낙찰·유찰·종결 상태를 조회합니다.

    Returns None if the case cannot be found or COURT_BASE_URL is not configured (e.g., network error or synthetic demo seed).
    Otherwise returns a dict compatible with sync_searched_cases_auction_status().
    """
    if not COURT_BASE_URL:
        return None
    sa_no = case_no_to_sa_no(case_no)
    if not sa_no:
        return None

    own_client = client is None
    if own_client:
        client = create_courtauction_session()

    candidates = infer_candidate_court_codes(
        court_code=court_code, court_name=court_name, address=address
    )
    referer_case = f"{COURT_BASE_URL}/pgj/index.on?w2xPath=/pgj/ui/pgj100/PGJ159M00.xml"
    referer_item = f"{COURT_BASE_URL}/pgj/index.on?w2xPath=/pgj/ui/pgj100/PGJ15BM01.xml"

    try:
        matched_cc = ""
        case_data: Dict[str, Any] = {}
        for cc in candidates:
            for attempt in range(2):
                try:
                    resp = client.post(
                        COURT_CASE_DETAIL_URL,
                        json={"dma_srchCsDtlInf": {"cortOfcCd": cc, "csNo": sa_no}},
                        headers=_court_headers(referer_case),
                    )
                    if resp.status_code == 200:
                        data = (resp.json() or {}).get("data") or {}
                        if data.get("ipcheck") is False:
                            time.sleep(1.2)
                            continue
                        if data.get("dma_csBasInf"):
                            matched_cc = cc
                            case_data = data
                        break
                except Exception as exc:
                    logger.debug("PGJ15A query failed for %s @ %s: %s", case_no, cc, exc)
                if attempt == 0:
                    time.sleep(0.8)
            if matched_cc:
                break
            if delay_sec > 0:
                time.sleep(delay_sec)

        if not matched_cc or not case_data:
            return None

        bas = case_data.get("dma_csBasInf") or {}
        ultmt_cd = str(bas.get("ultmtDvsCd") or "000").strip()
        ultmt_ymd = _fmt_ymd(bas.get("csUltmtYmd"))
        susp_cd = str(bas.get("auctnSuspStatCd") or "00").strip()

        objs = case_data.get("dlt_dspslGdsDspslObjctLst") or []
        item_obj = next(
            (o for o in objs if int(o.get("dspslGdsSeq") or 1) == int(item_no)),
            objs[0] if objs else {},
        )
        dxdys = [
            x
            for x in (case_data.get("dlt_rletCsGdsDtsDxdyInf") or [])
            if int(x.get("dspslGdsSeq") or 1) == int(item_no)
        ]

        sale_rows = [x for x in dxdys if str(x.get("auctnDxdyKndCd") or "") == "01"]
        dec_rows = [x for x in dxdys if str(x.get("auctnDxdyKndCd") or "") == "02"]

        raw_dspsl_amt = int(item_obj.get("dspslAmt") or 0) if isinstance(item_obj, dict) else 0
        raw_eval_amt = int(item_obj.get("aeeEvlAmt") or 0) if isinstance(item_obj, dict) else 0
        eval_amt = raw_eval_amt or appraisal_price
        obj_sale_ymd = _fmt_ymd(item_obj.get("dspslDxdyYmd")) if isinstance(item_obj, dict) else ""

        sold_row = next(
            (x for x in reversed(sale_rows) if str(x.get("auctnDxdyRsltCd") or "") == "001"),
            None,
        )
        approved_dec = next(
            (x for x in reversed(dec_rows) if str(x.get("auctnDxdyRsltCd") or "") == "003"),
            None,
        )
        failed_rows = [x for x in sale_rows if str(x.get("auctnDxdyRsltCd") or "") == "002"]
        last_failed_ymd = _fmt_ymd(failed_rows[-1].get("dxdyYmd")) if failed_rows else None

        # 1) 매각(낙찰) 완료 판정: 매각기일 결과 '001'(매각), 매각허가결정 '003', 또는 실제 낙찰가(dspslAmt > 0)
        if sold_row is not None or approved_dec is not None or raw_dspsl_amt > 0:
            sold_dt = (
                _fmt_ymd(sold_row.get("dxdyYmd"))
                if sold_row
                else (obj_sale_ymd or (_fmt_ymd(approved_dec.get("dxdyYmd")) if approved_dec else ""))
            )
            win_price = raw_dspsl_amt
            ratio_pct = round((win_price / eval_amt) * 100, 1) if (win_price > 0 and eval_amt > 0) else 0.0
            note = (
                f"대법원 공식 조회 확인: {sold_dt} 매각(낙찰) 완료"
                + (f" (낙찰가 {win_price:,}원 · 감정가 대비 {ratio_pct}%)" if win_price > 0 else "")
            )
            return {
                "source": "courtauction_live",
                "matched_court_code": matched_cc.lstrip("B"),
                "status": "낙찰",
                "auction_date": sold_dt or obj_sale_ymd,
                "sold_date": sold_dt or obj_sale_ymd,
                "winning_bid_price": win_price if win_price > 0 else None,
                "failed_count": len(failed_rows),
                "last_failed_date": last_failed_ymd,
                "outcome_note": note,
            }

        # 2) 사건 종국 (취하/취소/기각 등 낙찰 없이 종료)
        if ultmt_cd not in ("", "000") or ultmt_ymd:
            return {
                "source": "courtauction_live",
                "matched_court_code": matched_cc.lstrip("B"),
                "status": "종료(취하·기각)",
                "auction_date": ultmt_ymd or obj_sale_ymd,
                "failed_count": len(failed_rows),
                "last_failed_date": last_failed_ymd,
                "outcome_note": f"대법원 공식 조회 확인: 사건 종국 완료 (종국코드 {ultmt_cd}, 종국일 {ultmt_ymd or '-'})",
            }

        # 3) 진행중 물건 상세 조회 (PGJ15B) — 차기 매각기일, 최신 최저가, 유찰횟수 정확 동기화
        if delay_sec > 0:
            time.sleep(delay_sec)
        live_res: Dict[str, Any] = {}
        try:
            r_item = client.post(
                COURT_ITEM_DETAIL_URL,
                json={
                    "dma_srchGdsDtlSrch": {
                        "csNo": sa_no,
                        "cortOfcCd": matched_cc,
                        "dspslGdsSeq": str(item_no),
                        "pgmId": "PGJ151F01",
                        "srchInfo": "",
                    }
                },
                headers=_court_headers(referer_item),
            )
            if r_item.status_code == 200:
                live_res = ((r_item.json() or {}).get("data") or {}).get("dma_result") or {}
        except Exception as exc:
            logger.debug("PGJ15B query failed for %s @ %s: %s", case_no, matched_cc, exc)

        if live_res:
            dspsl_info = live_res.get("dspslGdsDxdyInfo") or {}
            gds_list = live_res.get("gdsDspslDxdyLst") or []
            next_ymd = _fmt_ymd(dspsl_info.get("dspslDxdyYmd"))
            flbd_cnt = int(dspsl_info.get("flbdNcnt") or len(failed_rows))
            latest_min_bid = 0
            for row in reversed(gds_list):
                if str(row.get("auctnDxdyKndCd") or "") == "01" and row.get("tsLwsDspslPrc"):
                    latest_min_bid = int(row["tsLwsDspslPrc"])
                    if not next_ymd and row.get("dxdyYmd"):
                        next_ymd = _fmt_ymd(row.get("dxdyYmd"))
                    break
            today_str = date.today().isoformat()
            if next_ymd and next_ymd >= today_str:
                st = "유찰(차기진행)" if flbd_cnt >= 1 else "진행중"
                note = f"대법원 공식 조회 확인: 차기 매각기일 {next_ymd} ({flbd_cnt}회 유찰" + (
                    f", 최저가 {latest_min_bid:,}원)" if latest_min_bid > 0 else ")"
                )
                return {
                    "source": "courtauction_live",
                    "matched_court_code": matched_cc.lstrip("B"),
                    "status": st,
                    "auction_date": next_ymd,
                    "min_bid_price": latest_min_bid if latest_min_bid > 0 else None,
                    "failed_count": flbd_cnt,
                    "last_failed_date": last_failed_ymd,
                    "outcome_note": note,
                }

        # 4) 진행 공고에 없고 정지/기일미지정인 경우
        if susp_cd not in ("", "00"):
            return {
                "source": "courtauction_live",
                "matched_court_code": matched_cc.lstrip("B"),
                "status": "정지/변경",
                "auction_date": obj_sale_ymd or (last_failed_ymd or ""),
                "failed_count": len(failed_rows),
                "last_failed_date": last_failed_ymd,
                "outcome_note": f"대법원 공식 조회 확인: 경매 정지/변경 상태 (상태코드 {susp_cd}, 현재 공고 미진행)",
            }

        latest_past_ymd = _fmt_ymd(sale_rows[-1].get("dxdyYmd")) if sale_rows else obj_sale_ymd
        return {
            "source": "courtauction_live",
            "matched_court_code": matched_cc.lstrip("B"),
            "status": "기일경과(미지정)",
            "auction_date": latest_past_ymd,
            "failed_count": len(failed_rows),
            "last_failed_date": last_failed_ymd,
            "outcome_note": f"대법원 공식 조회 확인: 최근 기일({latest_past_ymd or '-'}) 이후 현재 신규 공고 미지정",
        }
    finally:
        if own_client:
            client.close()


def _parse_area_number_m2(text: str, min_val: float = 5.0, max_val: float = 1000.0) -> float:
    """
    텍스트에서 ㎡/m2 단위 면적 숫자를 안전하게 추출합니다.
    - 소수점 최대 4자리(예: '28.306㎡', '12.0913㎡') 및 콤마 천단위를 정확히 파싱합니다.
    - 숫자 앞 경계(?<![0-9\\.])를 강제하여 '28.306㎡'의 소수부 '306'이 정수 '306.0㎡'로 오파싱되는 버그를 원천 차단합니다.
    """
    raw = (text or "").strip()
    if not raw:
        return 0.0
    for m in re.finditer(r"(?<![0-9\.,])(\d{1,3}(?:,\d{3})+|\d{1,5})(?:\.(\d{1,4}))?\s*(?:㎡|m2|m²)", raw):
        int_part = m.group(1).replace(",", "")
        dec_part = m.group(2)
        num_str = f"{int_part}.{dec_part}" if dec_part is not None else int_part
        try:
            val = float(num_str)
        except ValueError:
            continue
        if min_val <= val <= max_val:
            return round(val, 2)
    return 0.0


def _parse_positive_float(val: Any) -> float:
    if val is None:
        return 0.0
    s = str(val).replace(",", "").strip()
    m = re.search(r"(?<![0-9\.])(\d+(?:\.\d{1,6})?)", s)
    if not m:
        return 0.0
    try:
        num = float(m.group(1))
        return num if num > 0 else 0.0
    except ValueError:
        return 0.0


def parse_pgj15b_exclusive_area_and_land_share(
    dma_result: Dict[str, Any],
) -> Dict[str, Any]:
    """
    대법원 물건상세 API(PGJ15B) 응답(dma_result)에서 집합건물/오피스텔/주거용 물건의
    SSOT 전용면적(㎡)과 대지권면적(㎡)을 정확히 추출합니다.

    - 전용면적 우선순위:
      1) gdsDspslObjctLst 중 전유(rletDvsDts == '전유') 항목의 objctArDts / pjbBuldList
      2) bldSdtrDtlLstAll 중 전유(rletDvsDts == '전유') 행의 bldSdtrDtlDts (1동 전체 층별 연면적 혼입 차단)
      3) gdsDspslObjctLst[0]의 objctArDts / pjbBuldList
    - 대지권면적(rgltLandLstAll):
      1) rgltRateNmrtVal(분자) / rgltRateDnmnVal(분모) × 전체 대지면적(landArDts 또는 landAr)
      2) rgltLandDtlDts 내 명시적 '대지권 ... ㎡' 표기
    - 파싱 실패·누락 시 임의 폴백(59㎡, 감정가 역산, 전용×0.45 등)을 절대 수행하지 않고 0.0 및 AREA_UNVERIFIED 상태로 반환합니다.
    """
    objs = dma_result.get("gdsDspslObjctLst") or []
    bld_all = dma_result.get("bldSdtrDtlLstAll") or []
    land_all = dma_result.get("rgltLandLstAll") or []

    exclusive_area = 0.0
    area_source = ""

    # 1) gdsDspslObjctLst: 전유 항목 최우선, 없으면 첫 항목
    obj_candidates: List[dict] = []
    if isinstance(objs, list):
        jeonyu_objs = [
            o for o in objs if isinstance(o, dict) and "전유" in str(o.get("rletDvsDts") or "")
        ]
        other_objs = [
            o for o in objs if isinstance(o, dict) and o not in jeonyu_objs
        ]
        obj_candidates = jeonyu_objs + other_objs[:1]

    for obj in obj_candidates:
        is_jeonyu = "전유" in str(obj.get("rletDvsDts") or "")
        area_text = " ".join(
            str(x).strip()
            for x in (obj.get("objctArDts") or "", obj.get("pjbBuldList") or "")
            if x
        )
        if not area_text:
            continue
        parsed = extract_original_exclusive_area_m2(area_text, fallback_area_m2=0.0)
        if parsed <= 0 and (is_jeonyu or not re.search(r"대지|토지|임야|전\s|답\s", area_text)):
            parsed = _parse_area_number_m2(area_text, min_val=5.0, max_val=500.0)
        if parsed > 0:
            exclusive_area = round(parsed, 2)
            area_source = "pgj15b.gdsDspslObjctLst"
            break

    # 2) bldSdtrDtlLstAll: 오직 '전유' 행(rletDvsDts에 '전유' 포함)에서만 보조 추출 (1동 전체 층별 면적 혼입 원천 차단)
    if exclusive_area <= 0 and isinstance(bld_all, list):
        for grp in bld_all:
            rows = grp if isinstance(grp, list) else [grp]
            for brow in rows:
                if not isinstance(brow, dict):
                    continue
                dvs = str(brow.get("rletDvsDts") or "").strip()
                if "전유" not in dvs:
                    continue
                dts = str(brow.get("bldSdtrDtlDts") or "").strip()
                if not dts:
                    continue
                parsed = extract_original_exclusive_area_m2(dts, fallback_area_m2=0.0)
                if parsed <= 0:
                    parsed = _parse_area_number_m2(dts, min_val=5.0, max_val=500.0)
                if parsed > 0:
                    exclusive_area = round(parsed, 2)
                    area_source = "pgj15b.bldSdtrDtlLstAll.전유"
                    break
            if exclusive_area > 0:
                break

    # 3) 대지권면적(rgltLandLstAll): landArDts × (rgltRateNmrtVal / rgltRateDnmnVal) 우선 계산
    land_share_total = 0.0
    land_source = ""
    if isinstance(land_all, list):
        for grp in land_all:
            rows = grp if isinstance(grp, list) else [grp]
            for lrow in rows:
                if not isinstance(lrow, dict):
                    continue
                nmrt = _parse_positive_float(lrow.get("rgltRateNmrtVal"))
                dnmn = _parse_positive_float(lrow.get("rgltRateDnmnVal"))
                land_total = _parse_area_number_m2(
                    str(lrow.get("landArDts") or lrow.get("landAr") or ""),
                    min_val=0.1,
                    max_val=10_000_000.0,
                )
                if land_total <= 0:
                    land_total = _parse_positive_float(lrow.get("landAr"))

                if nmrt > 0 and dnmn > 0 and land_total > 0:
                    share_val = land_total * (nmrt / dnmn)
                    if 0.01 <= share_val <= land_total + 1e-6:
                        land_share_total += share_val
                        land_source = "pgj15b.rgltLandLstAll.ratio"
                        continue

                # 비율 분자/분모가 누락된 경우에만 rgltLandDtlDts의 명시적 대지권 면적 텍스트 파싱
                ldts = str(lrow.get("rgltLandDtlDts") or "").strip()
                if ldts:
                    m_ratio = re.search(
                        r"(?<![0-9\.])(\d+(?:\.\d{1,6})?)\s*(?:㎡|m2|m²)?\s*중\s*(?<![0-9\.])(\d+(?:\.\d{1,6})?)",
                        ldts,
                    )
                    if m_ratio:
                        tot_v = float(m_ratio.group(1))
                        part_v = float(m_ratio.group(2))
                        if 0.01 <= part_v <= tot_v:
                            land_share_total += part_v
                            land_source = "pgj15b.rgltLandDtlDts.part"
                            continue
                    m_explicit = re.search(
                        r"대지권(?:면적|지분)?[^\d]{0,12}(?<![0-9\.])(\d{1,4}(?:\.\d{1,4})?)\s*(?:㎡|m2|m²)",
                        ldts,
                    )
                    if m_explicit:
                        land_share_total += float(m_explicit.group(1))
                        land_source = "pgj15b.rgltLandDtlDts.explicit"

    land_share_m2 = round(land_share_total, 2) if land_share_total > 0 else 0.0
    area_unverified = exclusive_area <= 0.0
    land_share_unverified = land_share_m2 <= 0.0

    return {
        "exclusive_area_m2": exclusive_area,
        "land_share_m2": land_share_m2,
        "area_source": area_source,
        "land_source": land_source,
        "area_verification_status": "AREA_UNVERIFIED" if area_unverified else "VERIFIED",
        "land_share_unverified": land_share_unverified,
    }


def _extract_official_approval_and_floors(
    bld_detail_all: Any,
    eval_points: Any,
) -> tuple[str, int]:
    """PGJ15B 건물내역(bldSdtrDtlLstAll) 및 감정평가요항표(aeeWevlMnpntLst)에서 사용승인일·총층수를 추출합니다."""
    texts: List[str] = []
    if isinstance(bld_detail_all, list):
        for grp in bld_detail_all:
            if isinstance(grp, list):
                for row in grp:
                    if isinstance(row, dict) and row.get("bldSdtrDtlDts"):
                        texts.append(str(row["bldSdtrDtlDts"]))
            elif isinstance(grp, dict) and grp.get("bldSdtrDtlDts"):
                texts.append(str(grp["bldSdtrDtlDts"]))
    if isinstance(eval_points, list):
        for row in eval_points:
            if isinstance(row, dict) and row.get("aeeWevlMnpntCtt"):
                texts.append(str(row["aeeWevlMnpntCtt"]))
    combined = "\n".join(texts)

    total_floors = 0
    m_fl = re.search(r"(?:평지붕|경사지붕|지상|총)?\s*(\d{1,2})\s*층\s*(?:다세대|연립|아파트|오피스텔|근린|주택|건물|중)", combined)
    if m_fl:
        fl = int(m_fl.group(1))
        if 1 <= fl <= 80:
            total_floors = fl
    if total_floors == 0:
        m_fl2 = re.search(r"(?:지상|총\s*층수|총)\s*(\d{1,2})\s*층", combined)
        if m_fl2:
            fl = int(m_fl2.group(1))
            if 1 <= fl <= 80:
                total_floors = fl

    approval_date = ""
    m_app = re.search(
        r"(19[789]\d|20[012]\d)\s*[년\.\-/]\s*(\d{1,2})\s*[월\.\-/]\s*(\d{1,2})?\s*일?\s*(?:사용승인|준공|보존등기)",
        combined,
    )
    if not m_app:
        m_app = re.search(
            r"(?:사용승인일?|준공일?|사용승인\s*일자)[^\d]{0,12}(19[789]\d|20[012]\d)\s*[년\.\-/]\s*(\d{1,2})(?:\s*[월\.\-/]\s*(\d{1,2}))?",
            combined,
        )
    if m_app:
        yr = int(m_app.group(1))
        mo = int(m_app.group(2)) if m_app.group(2) and 1 <= int(m_app.group(2)) <= 12 else 6
        dy = int(m_app.group(3)) if m_app.group(3) and 1 <= int(m_app.group(3)) <= 31 else 15
        if 1965 <= yr <= 2026:
            approval_date = f"{yr:04d}-{mo:02d}-{dy:02d}"

    return approval_date, total_floors


def fetch_courtauction_item_detail(
    case_no: str,
    item_no: int = 1,
    court_code: str = "",
    court_name: str = "",
    address: str = "",
    search_all_capital_courts: bool = True,
    client: Optional[httpx.Client] = None,
    delay_sec: float = 0.12,
) -> Optional[Dict[str, Any]]:
    """
    대법원 법원경매정보 공식 물건상세 API(PGJ15B)에서 단일 사건/물건의 원천 사실 데이터를 조회합니다.
    (관할법원, 정확한 소재지, 공식 법정동코드, 물건종류, 전용면적, 감정가, 최저가, 유찰횟수, 매각기일, 권리/비고, 지분매각 여부)
    """
    if not COURT_BASE_URL:
        return None
    norm_case = normalize_case_no(case_no)
    sa_no = case_no_to_sa_no(norm_case)
    if not sa_no:
        return None

    candidates: List[str] = []
    explicit_court_scope = bool((court_code or "").strip() or (court_name or "").strip() or (address or "").strip())
    if explicit_court_scope:
        candidates = infer_candidate_court_codes(
            court_code=court_code, court_name=court_name, address=address
        )
    # 관할법원/소재지가 명시된 경우 타 법원 동일 사건번호(예: 수원 vs 인천 2025타경1373) 혼입 방지를 위해 전체 법원 폴백 차단
    if search_all_capital_courts and not explicit_court_scope:
        for cc in CAPITAL_COURT_SEARCH_ORDER:
            if cc not in candidates:
                candidates.append(cc)
    if not candidates:
        candidates = list(CAPITAL_COURT_SEARCH_ORDER)

    own_client = client is None
    if own_client:
        client = create_courtauction_session()

    referer_item = f"{COURT_BASE_URL}/pgj/index.on?w2xPath=/pgj/ui/pgj100/PGJ15BM01.xml"
    try:
        matched_cc = ""
        res_data: Dict[str, Any] = {}
        for cc in candidates:
            for attempt in range(2):
                try:
                    r_item = client.post(
                        COURT_ITEM_DETAIL_URL,
                        json={
                            "dma_srchGdsDtlSrch": {
                                "csNo": sa_no,
                                "cortOfcCd": cc,
                                "dspslGdsSeq": str(max(1, int(item_no))),
                                "pgmId": "PGJ151F01",
                                "srchInfo": "",
                            }
                        },
                        headers=_court_headers(referer_item),
                    )
                    if r_item.status_code == 200:
                        body_data = (r_item.json() or {}).get("data") or {}
                        if body_data.get("ipcheck") is False:
                            time.sleep(1.0)
                            continue
                        dma = body_data.get("dma_result") or {}
                        if dma and (dma.get("csBaseInfo") or dma.get("dspslGdsDxdyInfo")):
                            matched_cc = cc
                            res_data = dma
                        break
                except Exception as exc:
                    logger.debug("PGJ15B detail fetch failed for %s @ %s: %s", norm_case, cc, exc)
                if attempt == 0:
                    time.sleep(0.5)
            if matched_cc:
                break
            if delay_sec > 0:
                time.sleep(delay_sec)

        if not matched_cc or not res_data:
            return None

        cs_bas = res_data.get("csBaseInfo") or {}
        dxdy = res_data.get("dspslGdsDxdyInfo") or {}
        objs = res_data.get("gdsDspslObjctLst") or []
        dxdys = res_data.get("gdsDspslDxdyLst") or []
        bld_all = res_data.get("bldSdtrDtlLstAll") or []
        eval_pts = res_data.get("aeeWevlMnpntLst") or []
        land_all = res_data.get("rgltLandLstAll") or []

        obj0 = objs[0] if (isinstance(objs, list) and objs) else {}
        official_court_name = str(cs_bas.get("cortOfcNm") or cs_bas.get("cortSptNm") or court_name or "").strip()
        official_court_code = matched_cc.lstrip("B")

        raw_addr = str(obj0.get("userPrintSt") or "").strip()
        if not raw_addr:
            parts = [
                str(obj0.get(k) or "").strip()
                for k in ("adongSdNm", "adongSggNm", "adongEmdNm", "rprsLtnoAddr", "bldNm")
                if obj0.get(k)
            ]
            raw_addr = " ".join(parts)
        official_addr = clean_scraped_address(re.sub(r"\s+", " ", raw_addr).strip())

        sd_cd = str(obj0.get("rprsAdongSdCd") or "").strip()
        sgg_cd = str(obj0.get("rprsAdongSggCd") or "").strip()
        emd_cd = str(obj0.get("rprsAdongEmdCd") or "").strip()
        ri_cd = str(obj0.get("rprsAdongRiCd") or "00").strip() or "00"
        lawd_cd = f"{sd_cd}{sgg_cd}" if (len(sd_cd) == 2 and len(sgg_cd) == 3) else ""
        bjdong_cd = f"{lawd_cd}{emd_cd}{ri_cd}" if (lawd_cd and len(emd_cd) == 3) else ""
        dong_name = str(obj0.get("adongEmdNm") or "").strip()
        bld_name = str(obj0.get("bldNm") or "").strip()

        scl_cd = str(obj0.get("sclDspslGdsLstUsgCd") or "").strip()
        prop_type = SCL_USAGE_CODE_TO_TYPE.get(scl_cd, "")
        remarks_raw = " ".join(
            str(dxdy.get(k) or "").strip()
            for k in ("dspslGdsRmk", "gdsSpcfcRmk")
            if dxdy.get(k)
        )
        if not prop_type:
            if "아파트" in official_addr or "아파트" in remarks_raw:
                prop_type = "아파트"
            elif "오피스텔" in official_addr or "오피스텔" in remarks_raw:
                prop_type = "오피스텔"
            elif any(k in remarks_raw for k in ("다세대", "연립", "빌라")):
                prop_type = "다세대(빌라)"
            else:
                prop_type = "아파트"

        parsed_area = parse_pgj15b_exclusive_area_and_land_share(res_data)
        exclusive_area = float(parsed_area["exclusive_area_m2"])
        land_share_m2 = float(parsed_area["land_share_m2"])
        area_verification_status = str(parsed_area["area_verification_status"])
        land_share_unverified = bool(parsed_area["land_share_unverified"])

        appraisal_price = int(dxdy.get("aeeEvlAmt") or obj0.get("aeeEvlAmt") or 0)
        min_bid_price = int(dxdy.get("fstPbancLwsDspslPrc") or 0)
        auction_date = _fmt_ymd(dxdy.get("dspslDxdyYmd"))
        raw_failed_val = dxdy.get("flbdNcnt")
        failed_count = int(raw_failed_val) if raw_failed_val not in (None, "") else None

        for drow in reversed(dxdys):
            if str(drow.get("auctnDxdyKndCd") or "") == "01" and drow.get("tsLwsDspslPrc"):
                if not min_bid_price:
                    min_bid_price = int(drow["tsLwsDspslPrc"])
                if not auction_date and drow.get("dxdyYmd"):
                    auction_date = _fmt_ymd(drow["dxdyYmd"])
                break

        # 법원 원본 유찰 횟수(flbdNcnt)가 누락되었거나 0으로 들어왔을 때 기일 내역 및 최저가/감정가 비율로 교차 검증
        if (failed_count is None or failed_count == 0) and appraisal_price > 0 and min_bid_price > 0:
            from shared.auction_utils import validate_appraisal_and_min_bid as _val_court_prices

            dxdys_fail_cnt = sum(
                1
                for drow in dxdys
                if isinstance(drow, dict)
                and "유찰" in str(drow.get("auctnDxdyRsltNm") or drow.get("auctnDxdyRsltCdNm") or "")
            )
            if dxdys_fail_cnt > 0:
                failed_count = dxdys_fail_cnt
            else:
                v_chk = _val_court_prices(
                    appraisal_price=appraisal_price,
                    min_bid_price=min_bid_price,
                    failed_count=failed_count,
                    court_name=official_court_name,
                    court_code=official_court_code,
                    address=official_addr,
                )
                failed_count = int(v_chk["failed_count"])
        elif failed_count is None:
            failed_count = 0

        # 공식 지분매각 판별 (분자/분모 > 0 또는 비고/지분표기)
        stk_num = int(obj0.get("dspslStkNmrtVal") or 0)
        stk_den = int(obj0.get("dspslStkDnmnVal") or 0)
        stk_ctt = str(obj0.get("dspslStkCtt") or "").strip()
        is_share_official = bool(stk_num > 0 and stk_den > 0 and stk_num < stk_den)
        share_note = f"대법원 공식 지분매각 ({stk_num}/{stk_den} {stk_ctt})".strip() if is_share_official else ""
        if not is_share_official:
            share_chk = analyze_share_sale(
                text=f"{stk_ctt} {remarks_raw}",
                address=official_addr,
                property_type=prop_type,
                exclusive_area_m2=exclusive_area,
                appraisal_price=appraisal_price,
            )
            if share_chk["is_share_sale"]:
                is_share_official = True
                share_note = str(share_chk["reason"])

        base_right_raw = str(dxdy.get("tprtyRnkHypthcStngDts") or "").strip()
        assumed_parts = [
            re.sub(r"\s+", " ", str(dxdy.get(k) or "")).strip()
            for k in ("ndstrcRghCtt", "sprfcExstcDts")
            if dxdy.get(k)
        ]
        assumed_note = " / ".join(assumed_parts)
        approval_date, total_floors = _extract_official_approval_and_floors(bld_all, eval_pts)

        eval_summary = " ".join(
            re.sub(r"\s+", " ", str(ep.get("aeeWevlMnpntCtt") or "")).strip()
            for ep in eval_pts[:4]
            if isinstance(ep, dict) and ep.get("aeeWevlMnpntCtt")
        )[:400]

        return {
            "source": "courtauction_pgj15b",
            "court_code": official_court_code,
            "court_name": official_court_name,
            "case_no": norm_case,
            "item_no": int(dxdy.get("dspslGdsSeq") or item_no),
            "address": official_addr,
            "complex_name": bld_name,
            "dong_name": dong_name,
            "lawd_cd": lawd_cd,
            "bjdong_cd": bjdong_cd,
            "property_type": prop_type,
            "exclusive_area_m2": exclusive_area,
            "land_share_m2": round(land_share_m2, 2),
            "area_verification_status": area_verification_status,
            "land_share_unverified": land_share_unverified,
            "area_source": parsed_area["area_source"],
            "land_source": parsed_area["land_source"],
            "appraisal_price": appraisal_price,
            "min_bid_price": min_bid_price,
            "failed_count": failed_count,
            "auction_date": auction_date,
            "base_right_raw": base_right_raw,
            "assumed_rights_note": assumed_note,
            "remarks": re.sub(r"\s+", " ", remarks_raw).strip(),
            "approval_date": approval_date,
            "total_floors": total_floors,
            "is_share_sale": is_share_official,
            "share_sale_note": share_note,
            "evaluation_summary": eval_summary,
        }
    finally:
        if own_client:
            client.close()
