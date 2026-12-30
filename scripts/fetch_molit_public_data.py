#!/usr/bin/env python3
"""
공공데이터포털(data.go.kr) 국토교통부 실거래가 OpenAPI 수집 및 파일 덤프 스크립트.

활용 신청 필요 API (공공데이터포털 검색명):
  1. 국토교통부_아파트 매매 실거래가 자료          -> RTMSDataSvcAptTrade
  2. 국토교통부_아파트 전월세 실거래가 자료        -> RTMSDataSvcAptRent
  3. 국토교통부_오피스텔 매매 실거래가 자료        -> RTMSDataSvcOffiTrade
  4. 국토교통부_오피스텔 전월세 실거래가 자료      -> RTMSDataSvcOffiRent
  5. 국토교통부_연립다세대 매매 실거래가 자료      -> RTMSDataSvcRHTrade
  6. 국토교통부_연립다세대 전월세 실거래가 자료    -> RTMSDataSvcRHRent
  7. 국토교통부_건축물대장정보 서비스 (표제부)     -> BldRgstHubService (bld_title)
  8. 국토교통부_공동주택 단지 목록제공 서비스      -> AptListService4 (kapt_list)

사용 예시:
  # 1) .env 또는 ~/.env 에 MOLIT_API_KEY 등록 후 실행 (기본: 강남구 11680, 당월, 아파트 매매)
  uv run python scripts/fetch_molit_public_data.py --lawd-cd 11680 --deal-ymd 202611 --dong 일원동

  # 2) 여러 월 일괄 수집 + CSV 저장
  uv run python scripts/fetch_molit_public_data.py --type apt_trade --lawd-cd 11680 --deal-ymd 202610,202611,202612 --output data/molit_gangnam.csv

  # 3) 키를 인자로 직접 지정해 즉시 테스트
  uv run python scripts/fetch_molit_public_data.py --api-key "발급받은_인증키" --lawd-cd 11680 --deal-ymd 202611
"""

from __future__ import annotations

import argparse
import csv
from datetime import date
import json
import os
from pathlib import Path
import sys
from typing import Any, Dict, List
from urllib.parse import unquote
import xml.etree.ElementTree as ET

import httpx
from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_API_BASE = "https://apis.data.go.kr/1613000"

ENDPOINTS: Dict[str, str] = {
    "apt_trade": "RTMSDataSvcAptTrade/getRTMSDataSvcAptTrade",
    "apt_rent": "RTMSDataSvcAptRent/getRTMSDataSvcAptRent",
    "offi_trade": "RTMSDataSvcOffiTrade/getRTMSDataSvcOffiTrade",
    "offi_rent": "RTMSDataSvcOffiRent/getRTMSDataSvcOffiRent",
    "rh_trade": "RTMSDataSvcRHTrade/getRTMSDataSvcRHTrade",
    "rh_rent": "RTMSDataSvcRHRent/getRTMSDataSvcRHRent",
    "bld_title": "BldRgstHubService/getBrTitleInfo",
    "kapt_list": "AptListService4/getLegaldongAptList4",
}


def load_env_config() -> tuple[str, str]:
    """~/.env 및 프로젝트 .env에서 MOLIT_API_KEY, MOLIT_API_BASE_URL을 로드합니다."""
    home_env = Path.home() / ".env"
    local_env = PROJECT_ROOT / ".env"
    if home_env.exists():
        load_dotenv(home_env, override=False)
    if local_env.exists():
        load_dotenv(local_env, override=True)

    api_key = os.getenv("MOLIT_API_KEY", "").strip()
    end_point = os.getenv("MOLIT_END_POINT", "").strip().rstrip("/")
    api_base = os.getenv("MOLIT_API_BASE_URL", "").strip().rstrip("/")
    if not api_base:
        if "/RTMSDataSvc" in end_point:
            api_base = end_point.rsplit("/RTMSDataSvc", 1)[0]
        else:
            api_base = end_point or DEFAULT_API_BASE
    return api_key, api_base, end_point


def fetch_month_xml(
    *,
    api_base: str,
    endpoint_path: str,
    service_key: str,
    lawd_cd: str,
    deal_ymd: str,
    num_of_rows: int = 1000,
    page_no: int = 1,
    timeout: float = 15.0,
) -> str:
    """특정 시군구코드(LAWD_CD) 및 계약년월(DEAL_YMD)의 실거래 XML 원문을 조회합니다."""
    url = f"{api_base}/{endpoint_path}"
    # 공공데이터포털 Encoding 키가 들어온 경우 이중 인코딩 방지를 위해 unquote 정규화
    normalized_key = unquote(service_key)
    params = {
        "serviceKey": normalized_key,
        "LAWD_CD": lawd_cd[:5],
        "DEAL_YMD": deal_ymd[:6],
        "numOfRows": str(num_of_rows),
        "pageNo": str(page_no),
    }
    with httpx.Client(timeout=timeout, follow_redirects=True) as client:
        resp = client.get(url, params=params)
        resp.raise_for_status()
        return resp.text


def parse_xml_items(xml_text: str, dong_filter: str = "") -> tuple[str, str, List[Dict[str, Any]]]:
    """국토부 실거래 XML 응답에서 결과코드·메시지·거래 항목 리스트를 파싱합니다."""
    root = ET.fromstring(xml_text)
    result_code = (root.findtext(".//resultCode") or "").strip()
    result_msg = (root.findtext(".//resultMsg") or "").strip()

    rows: List[Dict[str, Any]] = []
    for item in root.findall(".//item"):
        record: Dict[str, Any] = {}
        for child in item:
            record[child.tag] = (child.text or "").strip()

        if dong_filter:
            dong_val = record.get("umdNm") or record.get("법정동") or ""
            if dong_filter not in dong_val:
                continue
        rows.append(record)

    return result_code, result_msg, rows


def save_output(records: List[Dict[str, Any]], output_path: Path, meta: Dict[str, Any]) -> None:
    """수집 결과를 JSON 또는 CSV 파일로 저장합니다."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    if output_path.suffix.lower() == ".csv":
        fieldnames: List[str] = []
        for rec in records:
            for k in rec.keys():
                if k not in fieldnames:
                    fieldnames.append(k)
        with output_path.open("w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            if fieldnames:
                writer.writeheader()
                writer.writerows(records)
    else:
        payload = {
            "meta": meta,
            "count": len(records),
            "items": records,
        }
        output_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )


def main() -> int:
    env_key, env_base, env_endpoint = load_env_config()
    default_ym = f"{date.today().year:04d}{date.today().month:02d}"

    parser = argparse.ArgumentParser(
        description="공공데이터포털(data.go.kr) 국토교통부 실거래가 OpenAPI 수집 → JSON/CSV 덤프"
    )
    parser.add_argument(
        "--type",
        choices=list(ENDPOINTS.keys()),
        default="apt_trade",
        help="조회할 실거래 API 유형 (기본: apt_trade)",
    )
    parser.add_argument(
        "--lawd-cd",
        default="11680",
        help="법정동 시군구 코드 5자리 (예: 11680=강남구, 11710=송파구, 11440=마포구)",
    )
    parser.add_argument(
        "--deal-ymd",
        default=default_ym,
        help="계약년월 YYYYMM (쉼표로 복수 월 지정 가능, 예: 202610,202611,202612)",
    )
    parser.add_argument(
        "--dong",
        default="",
        help="법정동 필터 (예: 일원동, 공덕동 — 미지정 시 시군구 전체)",
    )
    parser.add_argument(
        "--bjdong-cd",
        default="",
        help="법정동 코드 10자리 (bld_title / kapt_list 조회 시 사용, 예: 1168011400=강남구 일원동)",
    )
    parser.add_argument(
        "--bun",
        default="0000",
        help="지번 본번 (bld_title 조회 시 사용, 예: 679)",
    )
    parser.add_argument(
        "--ji",
        default="0000",
        help="지번 부번 (bld_title 조회 시 사용, 예: 0)",
    )
    parser.add_argument(
        "--plat-gb",
        default="0",
        help="대지구분코드 (0=대지, 1=산 — bld_title 조회 시 사용)",
    )
    parser.add_argument(
        "--api-key",
        default=env_key,
        help="공공데이터포털 일반 인증키 (미지정 시 .env의 MOLIT_API_KEY 사용)",
    )
    parser.add_argument(
        "--api-base",
        default=env_base,
        help=f"OpenAPI Base URL (기본: {DEFAULT_API_BASE})",
    )
    parser.add_argument(
        "--rows",
        type=int,
        default=1000,
        help="월별 최대 조회 건수 (기본: 1000)",
    )
    parser.add_argument(
        "--output",
        default="",
        help="저장 파일 경로 (.json 또는 .csv, 미지정 시 data/molit_dump_<type>_<lawd>_<ymd>.json)",
    )
    args = parser.parse_args()

    if not args.api_key:
        print(
            "[ERROR] MOLIT_API_KEY가 설정되어 있지 않습니다.\n"
            "  1) 공공데이터포털(https://www.data.go.kr)에서 국토부 실거래가 API 활용신청 후 인증키 발급\n"
            "  2) .env 파일에 MOLIT_API_KEY=<발급키> 등록 또는 --api-key 옵션으로 전달하세요.",
            file=sys.stderr,
        )
        return 1

    months = [m.strip() for m in args.deal_ymd.split(",") if m.strip()]
    endpoint_path = ENDPOINTS[args.type]
    # MOLIT_END_POINT가 해당 서비스(예: .../RTMSDataSvcAptTrade)로 지정된 경우 그대로 활용
    service_prefix = endpoint_path.split("/", 1)[0]
    if env_endpoint.endswith(f"/{service_prefix}") and args.api_base == env_base:
        resolved_base = env_endpoint.rsplit(f"/{service_prefix}", 1)[0]
    else:
        resolved_base = args.api_base.rstrip("/")
    all_records: List[Dict[str, Any]] = []

    if args.type == "bld_title":
        bjd10 = args.bjdong_cd.strip()
        sgg = bjd10[:5] if len(bjd10) >= 10 else args.lawd_cd[:5]
        bjd5 = bjd10[5:10] if len(bjd10) >= 10 else bjd10[:5]
        if len(bjd5) != 5:
            print("[ERROR] bld_title 조회에는 --bjdong-cd (10자리 법정동코드, 예: 1168011400)가 필요합니다.", file=sys.stderr)
            return 1
        with httpx.Client(timeout=15.0, follow_redirects=True) as client:
            resp = client.get(
                f"{resolved_base}/{endpoint_path}",
                params={
                    "serviceKey": unquote(args.api_key),
                    "sigunguCd": sgg,
                    "bjdongCd": bjd5,
                    "platGbCd": args.plat_gb,
                    "bun": args.bun.zfill(4),
                    "ji": args.ji.zfill(4),
                    "numOfRows": str(args.rows),
                    "pageNo": "1",
                    "_type": "json",
                },
            )
            resp.raise_for_status()
            payload_json = resp.json()
            raw_items = (((payload_json.get("response") or {}).get("body") or {}).get("items") or {}).get("item") or []
            if isinstance(raw_items, dict):
                raw_items = [raw_items]
            all_records.extend(raw_items)
            print(f"[OK] bld_title | {sgg}-{bjd5} {args.bun}-{args.ji} -> {len(raw_items)}건 수집")
    elif args.type == "kapt_list":
        bjd10 = args.bjdong_cd.strip()
        if len(bjd10) != 10:
            print("[ERROR] kapt_list 조회에는 --bjdong-cd (10자리 법정동코드, 예: 1168011400)가 필요합니다.", file=sys.stderr)
            return 1
        with httpx.Client(timeout=15.0, follow_redirects=True) as client:
            resp = client.get(
                f"{resolved_base}/{endpoint_path}",
                params={
                    "serviceKey": unquote(args.api_key),
                    "bjdCode": bjd10,
                    "numOfRows": str(args.rows),
                    "pageNo": "1",
                },
            )
            resp.raise_for_status()
            code, msg, items = parse_xml_items(resp.text)
            if code and code not in ("00", "000"):
                print(f"[WARN] kapt_list 응답 오류: resultCode={code}, resultMsg={msg}", file=sys.stderr)
            all_records.extend(items)
            print(f"[OK] kapt_list | bjdCode={bjd10} -> {len(items)}건 수집")
    else:
        for ym in months:
            xml_text = fetch_month_xml(
                api_base=resolved_base,
                endpoint_path=endpoint_path,
                service_key=args.api_key,
                lawd_cd=args.lawd_cd,
                deal_ymd=ym,
                num_of_rows=args.rows,
            )
            code, msg, items = parse_xml_items(xml_text, dong_filter=args.dong.strip())
            if code and code not in ("00", "000"):
                print(f"[WARN] {ym} 응답 오류: resultCode={code}, resultMsg={msg}", file=sys.stderr)
            for it in items:
                it["_deal_ymd"] = ym
                it["_api_type"] = args.type
            all_records.extend(items)
            print(f"[OK] {args.type} | LAWD_CD={args.lawd_cd} | {ym} -> {len(items)}건 수집")

    if args.output:
        out_path = Path(args.output)
        if not out_path.is_absolute():
            out_path = PROJECT_ROOT / out_path
    else:
        ym_tag = months[0] if len(months) == 1 else f"{months[0]}_{months[-1]}"
        dong_tag = f"_{args.dong.strip()}" if args.dong.strip() else ""
        out_path = PROJECT_ROOT / "data" / f"molit_dump_{args.type}_{args.lawd_cd}{dong_tag}_{ym_tag}.json"

    meta = {
        "api_type": args.type,
        "endpoint": f"{args.api_base.rstrip('/')}/{endpoint_path}",
        "lawd_cd": args.lawd_cd,
        "deal_ymds": months,
        "dong_filter": args.dong.strip(),
    }
    save_output(all_records, out_path, meta)
    print(f"[SAVED] 총 {len(all_records)}건 저장 완료 -> {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
