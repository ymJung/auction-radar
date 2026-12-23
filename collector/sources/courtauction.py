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
from shared.auction_utils import normalize_case_no, resolve_court_code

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
