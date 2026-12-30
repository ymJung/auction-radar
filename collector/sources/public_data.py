"""공공데이터포털(data.go.kr) 1순위 OpenAPI 클라이언트 및 순수 파서 모듈.

1) MolitRentClient:
   - 국토교통부 아파트·오피스텔·연립다세대 전월세 실거래가 3종 (순수 전세 monthlyRent==0 필터, 신규 vs 갱신 구분, SSOT ±5㎡ 검증)
2) BuildingRegistryClient:
   - 국토교통부 건축물대장 표제부 (BldRgstHubService/getBrTitleInfo) — 위반건축물 자동 감지 + 공식 사용승인일/층수/세대수/주차대수
3) KaptClient:
   - 국토교통부 K-apt 공동주택 단지 목록/기본·상세정보/공용관리비 — 세대수, 난방방식, 세대당 주차대수, 공식 월평균 공용관리비

모든 외부 API 호출은 인증키 미등록(HTTP 403 SERVICE_KEY_IS_NOT_REGISTERED_ERROR)이나 네트워크 장애 시
예외를 전파하지 않고 안전하게 None/빈 결과로 우아하게 폴백(graceful degradation)합니다.
"""

from __future__ import annotations

from datetime import date
import json
import logging
import os
import re
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import unquote
import xml.etree.ElementTree as ET

import httpx

from shared.auction_utils import AREA_MATCH_TOLERANCE_M2, is_mixed_complex_or_area_compatible
from shared.config import settings
from shared.models import MolitJeonseItem

logger = logging.getLogger(__name__)

DEFAULT_PUBLIC_API_BASE = "https://apis.data.go.kr/1613000"
DEFAULT_HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, application/xml, text/xml, */*;q=0.8",
}

_UNREGISTERED_MARKERS = (
    "SERVICE_KEY_IS_NOT_REGISTERED_ERROR",
    "NO_OPENAPI_SERVICE_ERROR",
    "APPLICATION_ERROR",
    "INVALID_REQUEST_PARAMETER_ERROR",
    "LIMITED_NUMBER_OF_SERVICE_REQUESTS_EXCEEDS_ERROR",
)


def _resolve_api_base() -> str:
    return (settings.MOLIT_API_BASE_URL or DEFAULT_PUBLIC_API_BASE).strip().rstrip("/")


def _normalize_service_key(explicit_key: Optional[str] = None, fallback_env_key: str = "") -> str:
    raw = (explicit_key or fallback_env_key or settings.MOLIT_API_KEY or "").strip()
    return unquote(raw) if raw else ""


def _safe_int(val: Any, default: int = 0) -> int:
    if val is None:
        return default
    if isinstance(val, bool):
        return int(val)
    if isinstance(val, (int, float)):
        return int(val)
    cleaned = re.sub(r"[^0-9\-]", "", str(val).strip())
    if not cleaned or cleaned == "-":
        return default
    try:
        return int(cleaned)
    except ValueError:
        return default


def _safe_float(val: Any, default: float = 0.0) -> float:
    if val is None:
        return default
    if isinstance(val, (int, float)):
        return float(val)
    cleaned = re.sub(r"[^0-9.\-]", "", str(val).strip())
    if not cleaned or cleaned in ("-", "."):
        return default
    try:
        return float(cleaned)
    except ValueError:
        return default


def _normalize_yyyymmdd(raw: Any) -> str:
    digits = re.sub(r"\D", "", str(raw or "").strip())
    if len(digits) >= 8:
        return f"{digits[:4]}-{digits[4:6]}-{digits[6:8]}"
    if len(digits) == 6:
        return f"{digits[:4]}-{digits[4:6]}-01"
    if len(digits) == 4:
        return f"{digits}-01-01"
    return ""


def _parse_json_or_xml_items(raw_text: str) -> Tuple[str, str, List[Dict[str, Any]]]:
    """공공데이터포털 JSON 또는 XML 응답에서 (resultCode, resultMsg, item_list)를 통합 추출합니다."""
    text = (raw_text or "").strip()
    if not text:
        return "", "", []

    # 1) JSON 우선 시도
    if text.startswith("{") or text.startswith("["):
        try:
            data = json.loads(text)
            if isinstance(data, dict):
                resp = data.get("response") or data
                header = resp.get("header") if isinstance(resp, dict) else {}
                body = resp.get("body") if isinstance(resp, dict) else {}
                code = str((header or {}).get("resultCode") or "").strip()
                msg = str((header or {}).get("resultMsg") or "").strip()
                items_node = (body or {}).get("items") if isinstance(body, dict) else None
                if isinstance(items_node, dict):
                    raw_items = items_node.get("item")
                else:
                    raw_items = items_node
                if isinstance(raw_items, list):
                    return code, msg, [it for it in raw_items if isinstance(it, dict)]
                if isinstance(raw_items, dict):
                    return code, msg, [raw_items]
                # K-apt 일부 API는 body.item 또는 body 바로 아래에 단건 dict를 반환함
                if isinstance(body, dict) and isinstance(body.get("item"), dict):
                    return code, msg, [body["item"]]
                if isinstance(body, dict) and isinstance(body.get("item"), list):
                    return code, msg, [it for it in body["item"] if isinstance(it, dict)]
                if isinstance(body, dict) and any(
                    k in body for k in ("kaptCode", "kaptName", "kaptdaCnt", "violtYn", "vltnBldYn")
                ):
                    return code, msg, [body]
                return code, msg, []
        except (ValueError, TypeError):
            pass

    # 2) XML 파싱
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return "", "", []

    code = (root.findtext(".//resultCode") or root.findtext(".//returnReasonCode") or "").strip()
    msg = (root.findtext(".//resultMsg") or root.findtext(".//returnAuthMsg") or "").strip()
    rows: List[Dict[str, Any]] = []
    for item in root.findall(".//item"):
        rec: Dict[str, Any] = {}
        for child in item:
            rec[child.tag] = (child.text or "").strip()
        if rec:
            rows.append(rec)
    return code, msg, rows


class MolitRentClient:
    """국토부 전월세 실거래가 3종 (아파트/오피스텔/연립다세대) OpenAPI 클라이언트 & 순수 파서"""

    RENT_ENDPOINTS: Dict[str, str] = {
        "아파트": "RTMSDataSvcAptRent/getRTMSDataSvcAptRent",
        "오피스텔": "RTMSDataSvcOffiRent/getRTMSDataSvcOffiRent",
        "다세대(빌라)": "RTMSDataSvcRHRent/getRTMSDataSvcRHRent",
    }

    @classmethod
    def resolve_endpoint(cls, property_type: str = "아파트") -> str:
        ptype = (property_type or "").strip()
        if any(k in ptype for k in ("다세대", "빌라", "연립")):
            return cls.RENT_ENDPOINTS["다세대(빌라)"]
        if "오피스텔" in ptype:
            return cls.RENT_ENDPOINTS["오피스텔"]
        return cls.RENT_ENDPOINTS["아파트"]

    @classmethod
    def fetch_rent_xml(
        cls,
        lawd_cd: str,
        property_type: str = "아파트",
        months: int = 6,
        deal_ymd: Optional[str] = None,
        api_key: Optional[str] = None,
        timeout: float = 8.0,
    ) -> str:
        """국토부 전월세 OpenAPI에서 최근 N개월 XML을 조회해 병합 반환합니다. 실패/403 시 빈 XML 반환."""
        key = _normalize_service_key(api_key)
        api_base = _resolve_api_base()
        if not key or not api_base or len((lawd_cd or "").strip()) < 5:
            return "<response><body><items></items></body></response>"

        endpoint_path = cls.resolve_endpoint(property_type)
        endpoint_url = f"{api_base}/{endpoint_path}"

        if deal_ymd:
            target_months = [deal_ymd[:6]]
        else:
            today = date.today()
            target_months = []
            yr, mo = today.year, today.month
            for _ in range(max(1, int(months))):
                target_months.append(f"{yr:04d}{mo:02d}")
                mo -= 1
                if mo == 0:
                    mo = 12
                    yr -= 1

        merged_items_xml: List[str] = []
        try:
            with httpx.Client(headers=DEFAULT_HTTP_HEADERS, timeout=timeout, follow_redirects=True) as client:
                for ymd in target_months:
                    resp = client.get(
                        endpoint_url,
                        params={
                            "serviceKey": key,
                            "LAWD_CD": lawd_cd[:5],
                            "DEAL_YMD": ymd,
                            "numOfRows": "1000",
                            "pageNo": "1",
                        },
                    )
                    if resp.status_code in (401, 403):
                        logger.info(
                            "[MOLIT_RENT] HTTP %s (%s) — 활용신청 미승인 또는 인증키 권한 없음, 폴백 처리",
                            resp.status_code,
                            endpoint_path,
                        )
                        break
                    if resp.status_code != 200 or not resp.text:
                        continue
                    if any(marker in resp.text for marker in _UNREGISTERED_MARKERS):
                        logger.info("[MOLIT_RENT] OpenAPI 미등록/오류 응답(%s) — 폴백 처리", endpoint_path)
                        break
                    if "<item>" not in resp.text:
                        continue
                    try:
                        root = ET.fromstring(resp.text)
                        res_code = (root.findtext(".//resultCode") or "").strip()
                        if res_code and res_code not in ("00", "000"):
                            continue
                        for item_el in root.findall(".//item"):
                            merged_items_xml.append(ET.tostring(item_el, encoding="unicode"))
                    except ET.ParseError:
                        continue
        except Exception as exc:
            logger.debug("[MOLIT_RENT] 호출 실패(%s): %s", endpoint_path, exc)
            return "<response><body><items></items></body></response>"

        if merged_items_xml:
            return f"<response><body><items>{''.join(merged_items_xml)}</items></body></response>"
        return "<response><body><items></items></body></response>"

    @staticmethod
    def parse_rent_xml(
        xml_text: str,
        dong_name: str,
        target_area_m2: float,
        target_property_type: str = "",
        area_tolerance_m2: float = AREA_MATCH_TOLERANCE_M2,
    ) -> Dict[str, Any]:
        """
        국토부 전월세 XML에서 월세==0인 '순수 전세' 실거래만 선별하고,
        법정동 + SSOT 전용면적(±5㎡) + 물건종류(혼합단지 차단)를 만족하는 표본 통계와 목록을 반환합니다.
        """
        empty_result: Dict[str, Any] = {
            "jeonse_tx_count": 0,
            "jeonse_avg_deposit": 0,
            "jeonse_min_deposit": 0,
            "jeonse_max_deposit": 0,
            "jeonse_new_contract_avg": 0,
            "jeonse_transactions": [],
        }
        if not xml_text or "<item" not in xml_text:
            return empty_result

        try:
            root = ET.fromstring(xml_text)
        except ET.ParseError:
            return empty_result

        matched: List[MolitJeonseItem] = []
        norm_dong = (dong_name or "").strip()

        for item in root.findall(".//item"):
            dong = (item.findtext("umdNm") or item.findtext("법정동") or "").strip()
            if norm_dong and dong and (norm_dong not in dong and dong not in norm_dong):
                continue

            # 해제(취소) 계약 제외
            cdeal_type = (item.findtext("cdealType") or item.findtext("해제여부") or "").strip().upper()
            if cdeal_type == "O":
                continue

            # 월세금액 > 0이면 반전세/월세이므로 제외 (순수 전세만 채택)
            raw_monthly = (
                item.findtext("monthlyRent")
                or item.findtext("월세금액")
                or item.findtext("월세")
                or "0"
            ).strip()
            monthly_rent = _safe_int(raw_monthly, 0) * 10_000
            if monthly_rent > 0:
                continue

            raw_deposit = (
                item.findtext("deposit")
                or item.findtext("보증금액")
                or item.findtext("보증금")
                or "0"
            ).strip()
            deposit_amount = _safe_int(raw_deposit, 0) * 10_000  # 만원 -> 원
            if deposit_amount <= 0:
                continue

            area_m2 = _safe_float(
                item.findtext("excluUseAr") or item.findtext("전용면적") or "0",
                0.0,
            )
            if area_m2 <= 0:
                continue

            bldg = (
                item.findtext("aptNm")
                or item.findtext("아파트")
                or item.findtext("offiNm")
                or item.findtext("단지")
                or item.findtext("mhouseNm")
                or item.findtext("연립다세대")
                or norm_dong
            ).strip()

            item_ptype = (item.findtext("propertyType") or item.findtext("물건종류") or "").strip()
            if not item_ptype:
                if item.findtext("offiNm") is not None or item.findtext("오피스텔") is not None or "오피스텔" in bldg:
                    item_ptype = "오피스텔"
                elif item.findtext("mhouseNm") is not None or item.findtext("연립다세대") is not None:
                    item_ptype = "다세대(빌라)"
                elif item.findtext("aptNm") is not None or item.findtext("아파트") is not None:
                    item_ptype = "아파트"

            ok, _ = is_mixed_complex_or_area_compatible(
                ssot_area_m2=target_area_m2,
                ssot_property_type=target_property_type,
                candidate_area_m2=area_m2,
                candidate_property_type=item_ptype,
                candidate_label=bldg,
                tolerance_m2=area_tolerance_m2,
            )
            if not ok:
                continue

            year = (item.findtext("dealYear") or item.findtext("년") or "2026").strip()
            month = (item.findtext("dealMonth") or item.findtext("월") or "01").strip().zfill(2)
            day = (item.findtext("dealDay") or item.findtext("일") or "01").strip().zfill(2)
            floor = _safe_int(item.findtext("floor") or item.findtext("층") or "1", 1)
            contract_type = (item.findtext("contractType") or item.findtext("계약구분") or "").strip()

            matched.append(
                MolitJeonseItem(
                    contract_date=f"{year}-{month}-{day}",
                    building_name=bldg,
                    exclusive_area_m2=area_m2,
                    floor=floor,
                    deposit_amount=deposit_amount,
                    monthly_rent=0,
                    contract_type=contract_type,
                    property_type=item_ptype,
                )
            )

        if not matched:
            return empty_result

        matched.sort(key=lambda x: x.contract_date, reverse=True)
        deposits = [t.deposit_amount for t in matched]
        avg_dep = int(sum(deposits) / len(deposits))
        min_dep = min(deposits)
        max_dep = max(deposits)

        # 신규 계약 평균 (갱신요구권 5% 상한 왜곡 배제)
        new_contracts = [t for t in matched if "신규" in t.contract_type]
        has_renewal = any("갱신" in t.contract_type for t in matched)
        if new_contracts:
            new_avg = int(sum(t.deposit_amount for t in new_contracts) / len(new_contracts))
        elif has_renewal:
            non_renewals = [t for t in matched if "갱신" not in t.contract_type]
            new_avg = (
                int(sum(t.deposit_amount for t in non_renewals) / len(non_renewals))
                if non_renewals
                else 0
            )
        else:
            new_avg = avg_dep

        return {
            "jeonse_tx_count": len(matched),
            "jeonse_avg_deposit": avg_dep,
            "jeonse_min_deposit": min_dep,
            "jeonse_max_deposit": max_dep,
            "jeonse_new_contract_avg": new_avg,
            "jeonse_transactions": matched[:10],
        }


class BuildingRegistryClient:
    """국토부 건축물대장 표제부·기본개요 OpenAPI (BldRgstHubService) 클라이언트 & 파서"""

    TITLE_ENDPOINT = "BldRgstHubService/getBrTitleInfo"
    BASIS_OULN_ENDPOINT = "BldRgstHubService/getBrBasisOulnInfo"

    @staticmethod
    def parse_jibun_from_address(address: str) -> Tuple[str, str, str]:
        """
        지번 주소 문자열에서 (본번 4자리, 부번 4자리, 대지구분코드 '0'=대지/'1'=산)를 추출합니다.
        예: '서울특별시 강남구 일원동 679' -> ('0679', '0000', '0')
            '서울특별시 중구 신당동 290-90 201호' -> ('0290', '0090', '0')
            '경기도 양평군 서종면 문호리 산 12-3' -> ('0012', '0003', '1')
        """
        raw = (address or "").strip()
        if not raw:
            return "", "", "0"
        # 도로명 주소 부분('도로명 ...')이 뒤에 붙은 경우 지번 영역만 우선 탐색
        jibun_part = re.split(r"\b도로명\b|\(도로명", raw)[0]
        m = re.search(
            r"(?:[가-힣0-9]{1,10}(?:동|읍|면|가|리))\s+(산\s*)?(\d{1,4})(?:-(\d{1,4}))?(?!\d)(?!\s*(?:동|층|호|세대|평|㎡)(?:[\s,)\.]|$))",
            jibun_part,
        )
        if not m:
            return "", "", "0"
        plat_gb_cd = "1" if (m.group(1) or "").strip() else "0"
        bun = m.group(2).zfill(4)
        ji = (m.group(3) or "0").zfill(4)
        return bun, ji, plat_gb_cd

    @staticmethod
    def parse_title_response(raw_text: str) -> Optional[Dict[str, Any]]:
        """건축물대장 표제부 JSON/XML 응답에서 위반건축물 여부와 공식 건물 스펙을 파싱합니다."""
        code, _msg, items = _parse_json_or_xml_items(raw_text)
        if code and code not in ("00", "000"):
            return None
        if not items:
            return None

        is_violation = False
        violation_reasons: List[str] = []
        approval_dates: List[str] = []
        total_floors = 0
        hhld_by_dong: Dict[str, int] = {}
        parking_total = 0
        main_purps = ""
        structure_type = ""
        bld_name = ""

        for idx, it in enumerate(items):
            # 1) 위반건축물 여부 검사 (violtYn / vltnBldYn / violBldYn 또는 비고/용도/건물명 텍스트)
            v_flag = str(
                it.get("violtYn")
                or it.get("vltnBldYn")
                or it.get("violBldYn")
                or it.get("violationYn")
                or ""
            ).strip().upper()
            if v_flag in ("Y", "1", "TRUE", "YES", "위반"):
                is_violation = True
                dong_lbl = str(it.get("dongNm") or it.get("bldNm") or f"표제부#{idx + 1}").strip()
                violation_reasons.append(f"건축물대장 위반건축물 등재(violtYn={v_flag}, {dong_lbl})")

            etc_text = " ".join(
                str(it.get(k) or "")
                for k in ("etcPurps", "etcStrct", "bldNm", "rserthqkAblty", "violCn", "etcRoof")
            )
            if "위반건축물" in etc_text and not re.search(r"위반건축물\s*(?:내역\s*)?없음", etc_text):
                is_violation = True
                violation_reasons.append("건축물대장 표제부 텍스트 내 '위반건축물' 기재 감지")

            # 2) 사용승인일
            apr = _normalize_yyyymmdd(it.get("useAprDay"))
            if apr:
                approval_dates.append(apr)

            # 3) 층수, 세대수, 주차대수, 주용도, 구조
            flr = _safe_int(it.get("grndFlrCnt"), 0)
            if flr > total_floors:
                total_floors = flr

            hhld = _safe_int(it.get("hhldCnt"), 0)
            fmly = _safe_int(it.get("fmlyCnt"), 0)
            ho_cnt = _safe_int(it.get("hoCnt"), 0)
            unit_cnt = hhld or fmly or ho_cnt
            dong_key = str(it.get("dongNm") or f"row_{idx}").strip()
            if unit_cnt > hhld_by_dong.get(dong_key, 0):
                hhld_by_dong[dong_key] = unit_cnt

            parking_total += (
                _safe_int(it.get("indrAutoUtcnt") or it.get("indrAutoCnt"), 0)
                + _safe_int(it.get("oudrAutoUtcnt") or it.get("oudrAutoCnt"), 0)
                + _safe_int(it.get("indrMechUtcnt") or it.get("indrMechCnt"), 0)
                + _safe_int(it.get("oudrMechUtcnt") or it.get("oudrMechCnt"), 0)
            )

            if not main_purps and it.get("mainPurpsCdNm"):
                main_purps = str(it["mainPurpsCdNm"]).strip()
            if not structure_type and it.get("strctCdNm"):
                structure_type = str(it["strctCdNm"]).strip()
            if not bld_name and it.get("bldNm"):
                bld_name = str(it["bldNm"]).strip()

        household_count = sum(hhld_by_dong.values()) if hhld_by_dong else 0
        # 가장 이른 사용승인일(또는 유효 첫 번째) 채택
        approval_date = min(approval_dates) if approval_dates else ""
        dedup_reasons = list(dict.fromkeys(violation_reasons))

        return {
            "building_registry_verified": True,
            "is_violation_building": is_violation,
            "violation_building_note": " / ".join(dedup_reasons) if is_violation else "",
            "approval_date": approval_date,
            "main_purps_cd_nm": main_purps,
            "structure_type": structure_type,
            "total_floors": total_floors,
            "household_count": household_count,
            "total_parking_count": parking_total,
            "building_name": bld_name,
            "record_count": len(items),
        }

    @classmethod
    def fetch_title_info(
        cls,
        sigungu_cd: str,
        bjdong_cd: str,
        bun: str,
        ji: str = "0000",
        plat_gb_cd: str = "0",
        api_key: Optional[str] = None,
        timeout: float = 8.0,
    ) -> Optional[Dict[str, Any]]:
        """건축물대장 표제부 OpenAPI를 실시간 호출합니다. 미등록(403)/실패 시 None 반환."""
        key = _normalize_service_key(api_key, settings.BUILDING_REGISTRY_API_KEY)
        sgg = re.sub(r"\D", "", str(sigungu_cd or ""))[:5]
        bjd_digits = re.sub(r"\D", "", str(bjdong_cd or ""))
        bjd5 = bjd_digits[5:10] if len(bjd_digits) >= 10 else bjd_digits[:5]
        bun4 = re.sub(r"\D", "", str(bun or "")).zfill(4) if bun else ""
        ji4 = re.sub(r"\D", "", str(ji or "0")).zfill(4)

        if not key or len(sgg) != 5 or len(bjd5) != 5 or bjd5 == "00000" or not bun4:
            return None

        url = f"{_resolve_api_base()}/{cls.TITLE_ENDPOINT}"
        params = {
            "serviceKey": key,
            "sigunguCd": sgg,
            "bjdongCd": bjd5,
            "platGbCd": str(plat_gb_cd or "0"),
            "bun": bun4,
            "ji": ji4,
            "numOfRows": "20",
            "pageNo": "1",
            "_type": "json",
        }
        try:
            with httpx.Client(headers=DEFAULT_HTTP_HEADERS, timeout=timeout, follow_redirects=True) as client:
                resp = None
                for attempt in range(2):
                    resp = client.get(url, params=params)
                    if resp.status_code in (401, 403):
                        logger.info(
                            "[BLD_REGISTRY] HTTP %s — 건축물대장 OpenAPI 활용신청 미승인/권한 없음, 폴백 처리",
                            resp.status_code,
                        )
                        return None
                    if resp.status_code == 503 or "SERVICETIMEOUT_ERROR" in (resp.text or ""):
                        if attempt == 0:
                            time.sleep(0.6)
                            continue
                        return None
                    break
                if resp is None or resp.status_code != 200 or not resp.text:
                    return None
                if any(marker in resp.text for marker in _UNREGISTERED_MARKERS):
                    return None
                parsed = cls.parse_title_response(resp.text)
                if not parsed:
                    return None

                # 표제부에 위반건축물 플래그가 없으면 기본개요(getBrBasisOulnInfo)에서 vltnBldYn 추가 교차 확인
                if not parsed.get("is_violation_building"):
                    try:
                        ouln_url = f"{_resolve_api_base()}/{cls.BASIS_OULN_ENDPOINT}"
                        r_ouln = client.get(ouln_url, params=params)
                        if (
                            r_ouln.status_code == 200
                            and r_ouln.text
                            and not any(m in r_ouln.text for m in _UNREGISTERED_MARKERS)
                        ):
                            ouln_parsed = cls.parse_title_response(r_ouln.text)
                            if ouln_parsed and ouln_parsed.get("is_violation_building"):
                                parsed["is_violation_building"] = True
                                parsed["violation_building_note"] = ouln_parsed.get("violation_building_note", "")
                    except Exception:
                        pass
                return parsed
        except Exception as exc:
            logger.debug("[BLD_REGISTRY] 호출 실패: %s", exc)
            return None


class KaptClient:
    """국토부 K-apt 공동주택 단지 목록 · 기본/상세정보 · 공용관리비 OpenAPI 클라이언트 & 파서"""

    LIST_ENDPOINT = "AptListService4/getLegaldongAptList4"
    BASIS_ENDPOINT = "AptBasisInfoServiceV6/getAphusBassInfoV6"
    DETAIL_ENDPOINT = "AptBasisInfoServiceV6/getAphusDtlInfoV6"
    COMMON_COST_ENDPOINT = os.getenv("KAPT_MGMT_COST_ENDPOINT", "").strip().lstrip("/")
    # 2026년 K-apt 공용관리비 V3 실측 활성 엔드포인트 목록 (항목별 합산)
    COMMON_COST_V3_ENDPOINTS: Tuple[str, ...] = (
        "AptCmnuseManageCostServiceV3/getHsmpLaborCostInfoV3",
        "AptCmnuseManageCostServiceV3/getHsmpOfcrkCostInfoV3",
        "AptCmnuseManageCostServiceV3/getHsmpCleaningCostInfoV3",
        "AptCmnuseManageCostServiceV3/getHsmpGuardCostInfoV3",
        "AptCmnuseManageCostServiceV3/getHsmpDisinfectionCostInfoV3",
        "AptCmnuseManageCostServiceV3/getHsmpElevatorMntncCostInfoV3",
        "AptCmnuseManageCostServiceV3/getHsmpRepairsCostInfoV3",
        "AptCmnuseManageCostServiceV3/getHsmpFacilityMntncCostInfoV3",
        "AptCmnuseManageCostServiceV3/getHsmpConsignManageFeeInfoV3",
    )

    _COMMON_COST_SUM_KEYS = (
        "cmnuseManageCost",
        "totCost",
        "sumCost",
        "totalCost",
        "sumAmt",
        "costAmt",
    )
    _COMMON_COST_ITEM_KEYS = (
        "lbrCost",       # 인건비
        "pay",           # 급여 (V3)
        "sundryCost",    # 제수당 (V3)
        "bonus",         # 상여금 (V3)
        "pension",       # 퇴직금 (V3)
        "accidentPremium",
        "employPremium",
        "nationalPension",
        "healthPremium",
        "welfareBenefit",
        "ofcCost",       # 제사무비
        "officeSupply",  # 일반사무용품비 (V3)
        "bookSupply",    # 도서인쇄비 (V3)
        "transportCost", # 여비교통비 (V3)
        "taxDue",        # 제세공과금
        "clthCost",      # 피복비
        "eduCost",       # 교육훈련비
        "vhclCost",      # 차량유지비
        "etcCost",       # 그밖의부대비용
        "clnCost",       # 청소비
        "cleanCost",     # 청소비 (V3)
        "guardCost",     # 경비비
        "disinfCost",    # 소독비
        "disinfectCost", # 소독비 (V3)
        "elevCost",      # 승강기유지비
        "elevMntncCost", # 승강기유지비 (V3)
        "hnetwCost",     # 지능형홈네트워크설비유지비
        "repCost",       # 수선비
        "repairsCost",   # 수선비 (V3)
        "fcltyCost",     # 시설유지비
        "facilityCost",  # 시설유지비 (V3)
        "sftychkCost",   # 안전점검비
        "dstrbCost",     # 재해예방비
        "trustCost",     # 위탁관리수수료
        "consignFee",    # 위탁관리수수료 (V3)
    )

    @staticmethod
    def _norm_complex_name(text: str) -> str:
        s = re.sub(r"\([^)]*\)", "", str(text or ""))
        s = re.sub(r"(?:아파트|주상복합|단지|제?\d+동|제?\d+층|제?\d+호)", "", s)
        s = re.sub(r"[^가-힣A-Za-z0-9]", "", s)
        return s.lower()

    @staticmethod
    def parse_complex_list_response(raw_text: str) -> List[Dict[str, str]]:
        code, _msg, items = _parse_json_or_xml_items(raw_text)
        if code and code not in ("00", "000"):
            return []
        out: List[Dict[str, str]] = []
        for it in items:
            kcode = str(it.get("kaptCode") or "").strip()
            kname = str(it.get("kaptName") or "").strip()
            if kcode and kname:
                out.append(
                    {
                        "kaptCode": kcode,
                        "kaptName": kname,
                        "bjdCode": str(it.get("bjdCode") or "").strip(),
                    }
                )
        return out

    @classmethod
    def match_kapt_code(
        cls,
        items: List[Dict[str, str]],
        complex_name: str,
        address: str = "",
    ) -> Optional[Dict[str, str]]:
        """법정동 K-apt 단지 목록에서 대상 단지명/주소와 가장 잘 일치하는 단지를 선택합니다."""
        if not items:
            return None
        target_candidates = [cls._norm_complex_name(complex_name), cls._norm_complex_name(address)]
        target_candidates = [t for t in target_candidates if len(t) >= 2]
        if not target_candidates:
            return None

        best_item: Optional[Dict[str, str]] = None
        best_score = 0.0

        for it in items:
            k_norm = cls._norm_complex_name(it.get("kaptName", ""))
            if len(k_norm) < 2:
                continue
            for tgt in target_candidates:
                if k_norm == tgt:
                    return it
                if k_norm in tgt or tgt in k_norm:
                    ratio = min(len(k_norm), len(tgt)) / max(len(k_norm), len(tgt), 1)
                    score = 0.75 + 0.25 * ratio
                    if score > best_score:
                        best_score = score
                        best_item = it
                else:
                    # 공통 한글 2-gram 유사도
                    k_grams = {k_norm[i : i + 2] for i in range(len(k_norm) - 1)}
                    t_grams = {tgt[i : i + 2] for i in range(len(tgt) - 1)}
                    if k_grams and t_grams:
                        overlap = len(k_grams & t_grams) / max(len(k_grams), 1)
                        if overlap >= 0.6 and overlap > best_score:
                            best_score = overlap
                            best_item = it

        return best_item if best_score >= 0.6 else None

    @staticmethod
    def parse_kapt_basis_response(basis_raw: str, detail_raw: str = "") -> Optional[Dict[str, Any]]:
        """K-apt 기본정보(getAphusBassInfoV6) 및 상세정보(getAphusDtlInfoV6) 응답을 통합 파싱합니다."""
        b_code, _b_msg, b_items = _parse_json_or_xml_items(basis_raw)
        if b_code and b_code not in ("00", "000"):
            return None
        if not b_items:
            return None
        basis = b_items[0]

        detail: Dict[str, Any] = {}
        if detail_raw:
            d_code, _d_msg, d_items = _parse_json_or_xml_items(detail_raw)
            if (not d_code or d_code in ("00", "000")) and d_items:
                detail = d_items[0]

        merged = {**basis, **detail}
        household_count = _safe_int(merged.get("kaptdaCnt") or merged.get("hoCnt"), 0)
        heating_type = str(merged.get("codeHeatNm") or "").strip()
        p_ground = _safe_int(merged.get("kaptdPcnt"), 0)
        p_under = _safe_int(merged.get("kaptdPcntu"), 0)
        total_parking = p_ground + p_under
        parking_per_hh = round(total_parking / household_count, 2) if (total_parking > 0 and household_count > 0) else 0.0
        approval_date = _normalize_yyyymmdd(merged.get("kaptUsedate"))
        total_area_m2 = _safe_float(merged.get("kaptMarea") or merged.get("kaptTarea"), 0.0)

        return {
            "kapt_code": str(merged.get("kaptCode") or "").strip(),
            "kapt_name": str(merged.get("kaptName") or "").strip(),
            "kapt_verified": True,
            "household_count": household_count,
            "heating_type": heating_type,
            "total_parking_count": total_parking,
            "parking_per_household": parking_per_hh,
            "approval_date": approval_date,
            "total_area_m2": total_area_m2,
        }

    @classmethod
    def parse_kapt_common_cost_response(
        cls,
        raw_text: str,
        exclusive_area_m2: float = 0.0,
        household_count: int = 0,
        total_area_m2: float = 0.0,
    ) -> int:
        """
        K-apt 공용관리비 응답에서 단지 전체 월 공용관리비 합계를 산출하고,
        전용면적 비율(또는 세대수)로 환산한 해당 세대 월평균 공용관리비(원, 1,000원 단위 반올림)를 반환합니다.
        """
        code, _msg, items = _parse_json_or_xml_items(raw_text)
        if code and code not in ("00", "000"):
            return 0
        if not items:
            return 0

        row = items[0]
        total_cost = 0
        for sk in cls._COMMON_COST_SUM_KEYS:
            val = _safe_int(row.get(sk), 0)
            if val > 0:
                total_cost = val
                break

        if total_cost <= 0:
            total_cost = sum(_safe_int(row.get(k), 0) for k in cls._COMMON_COST_ITEM_KEYS)

        if total_cost <= 0:
            return 0

        if total_area_m2 > 0 and exclusive_area_m2 > 0:
            per_unit = total_cost * (float(exclusive_area_m2) / float(total_area_m2))
        elif household_count > 0:
            per_unit = total_cost / float(household_count)
        else:
            return 0

        # 월 세대당 공용관리비 합리적 범위(3만원 ~ 150만원) 검증
        if not (30_000 <= per_unit <= 1_500_000):
            return 0
        return int(round(per_unit, -3))

    @classmethod
    def fetch_complex_list_by_bjd(
        cls,
        bjdong_cd: str,
        api_key: Optional[str] = None,
        timeout: float = 8.0,
    ) -> List[Dict[str, str]]:
        key = _normalize_service_key(api_key, settings.KAPT_API_KEY)
        bjd10 = re.sub(r"\D", "", str(bjdong_cd or ""))
        if not key or len(bjd10) != 10 or bjd10.endswith("00000"):
            return []

        url = f"{_resolve_api_base()}/{cls.LIST_ENDPOINT}"
        try:
            with httpx.Client(headers=DEFAULT_HTTP_HEADERS, timeout=timeout, follow_redirects=True) as client:
                resp = client.get(
                    url,
                    params={
                        "serviceKey": key,
                        "bjdCode": bjd10,
                        "numOfRows": "200",
                        "pageNo": "1",
                    },
                )
                if resp.status_code in (401, 403):
                    logger.info("[KAPT] HTTP %s — K-apt OpenAPI 활용신청 미승인/권한 없음, 폴백 처리", resp.status_code)
                    return []
                if resp.status_code != 200 or not resp.text:
                    return []
                if any(marker in resp.text for marker in _UNREGISTERED_MARKERS):
                    return []
                return cls.parse_complex_list_response(resp.text)
        except Exception as exc:
            logger.debug("[KAPT] 단지 목록 호출 실패: %s", exc)
            return []

    @classmethod
    def fetch_complex_info(
        cls,
        bjdong_cd: str,
        complex_name: str,
        address: str = "",
        exclusive_area_m2: float = 0.0,
        api_key: Optional[str] = None,
        timeout: float = 8.0,
    ) -> Optional[Dict[str, Any]]:
        """법정동 10자리 코드 + 단지명으로 K-apt 기본/상세정보 및 월평균 공용관리비를 일괄 조회합니다."""
        key = _normalize_service_key(api_key, settings.KAPT_API_KEY)
        if not key:
            return None

        complex_list = cls.fetch_complex_list_by_bjd(bjdong_cd=bjdong_cd, api_key=key, timeout=timeout)
        matched = cls.match_kapt_code(complex_list, complex_name=complex_name, address=address)
        if not matched:
            return None

        kapt_code = matched["kaptCode"]
        api_base = _resolve_api_base()
        basis_raw = ""
        detail_raw = ""
        cost_raw = ""

        try:
            with httpx.Client(headers=DEFAULT_HTTP_HEADERS, timeout=timeout, follow_redirects=True) as client:
                r_basis = client.get(
                    f"{api_base}/{cls.BASIS_ENDPOINT}",
                    params={"serviceKey": key, "kaptCode": kapt_code},
                )
                if r_basis.status_code == 200 and r_basis.text and not any(
                    m in r_basis.text for m in _UNREGISTERED_MARKERS
                ):
                    basis_raw = r_basis.text
                else:
                    return None

                r_detail = client.get(
                    f"{api_base}/{cls.DETAIL_ENDPOINT}",
                    params={"serviceKey": key, "kaptCode": kapt_code},
                )
                if r_detail.status_code == 200 and r_detail.text and not any(
                    m in r_detail.text for m in _UNREGISTERED_MARKERS
                ):
                    detail_raw = r_detail.text

                parsed = cls.parse_kapt_basis_response(basis_raw, detail_raw)
                if not parsed:
                    return None

                # 공용관리비 조회 (최근 전전월 기준 — K-apt는 통상 2개월 지연 공개)
                today = date.today()
                yr, mo = today.year, today.month - 2
                if mo <= 0:
                    mo += 12
                    yr -= 1
                search_ym = f"{yr:04d}{mo:02d}"

                mgmt_fee = 0
                if cls.COMMON_COST_ENDPOINT:
                    r_cost = client.get(
                        f"{api_base}/{cls.COMMON_COST_ENDPOINT}",
                        params={"serviceKey": key, "kaptCode": kapt_code, "searchDate": search_ym},
                    )
                    if r_cost.status_code == 200 and r_cost.text and not any(
                        m in r_cost.text for m in _UNREGISTERED_MARKERS
                    ):
                        mgmt_fee = cls.parse_kapt_common_cost_response(
                            r_cost.text,
                            exclusive_area_m2=exclusive_area_m2,
                            household_count=int(parsed.get("household_count") or 0),
                            total_area_m2=float(parsed.get("total_area_m2") or 0.0),
                        )
                else:
                    # K-apt 공용관리비 V3 항목별 엔드포인트 합산 조회 (403 미승인 시 첫 요청에서 즉시 중단)
                    combined_total = 0
                    for cost_ep in cls.COMMON_COST_V3_ENDPOINTS:
                        r_c = client.get(
                            f"{api_base}/{cost_ep}",
                            params={"serviceKey": key, "kaptCode": kapt_code, "searchDate": search_ym},
                        )
                        if r_c.status_code in (401, 403) or any(m in (r_c.text or "") for m in _UNREGISTERED_MARKERS):
                            combined_total = 0
                            break
                        if r_c.status_code != 200 or not r_c.text:
                            continue
                        _c_code, _c_msg, c_items = _parse_json_or_xml_items(r_c.text)
                        if (_c_code and _c_code not in ("00", "000")) or not c_items:
                            continue
                        c_row = c_items[0]
                        part_sum = 0
                        for sk in cls._COMMON_COST_SUM_KEYS:
                            v = _safe_int(c_row.get(sk), 0)
                            if v > 0:
                                part_sum = v
                                break
                        if part_sum <= 0:
                            part_sum = sum(
                                _safe_int(v, 0)
                                for k, v in c_row.items()
                                if k not in ("kaptCode", "kaptName", "searchDate", "bjdCode") and _safe_int(v, 0) > 0
                            )
                        combined_total += part_sum

                    if combined_total > 0:
                        total_area_m2 = float(parsed.get("total_area_m2") or 0.0)
                        hh_cnt = int(parsed.get("household_count") or 0)
                        if total_area_m2 > 0 and exclusive_area_m2 > 0:
                            per_unit = combined_total * (float(exclusive_area_m2) / total_area_m2)
                        elif hh_cnt > 0:
                            per_unit = combined_total / float(hh_cnt)
                        else:
                            per_unit = 0
                        if 30_000 <= per_unit <= 1_500_000:
                            mgmt_fee = int(round(per_unit, -3))

                parsed["kapt_monthly_common_mgmt_fee"] = mgmt_fee
                return parsed
        except Exception as exc:
            logger.debug("[KAPT] 단지 상세/관리비 호출 실패(%s): %s", kapt_code, exc)
            return None
