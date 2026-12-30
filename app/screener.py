from dataclasses import dataclass, field
from datetime import date
import logging
import re
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Union

from app.config import settings
from app.models import (
    FILTER_STATUS_EXCLUDED_SHARE_SALE,
    AuctionProperty,
    ScreeningResult,
    WatchlistPoolItem,
)
from shared.auction_utils import (
    analyze_share_sale,
    detect_share_auction,
    normalize_case_no,
    resolve_court_code,
)
from shared.location_intel import LocationIntel

logger = logging.getLogger(__name__)


# 경매 진행상태 중 풀에서 자동으로 'CLOSED'(종료)로 전환해야 하는 상태 키워드
CLOSED_AUCTION_STATUS_KEYWORDS: Tuple[str, ...] = (
    "낙찰",
    "매각",
    "취하",
    "변경",
    "기일변경",
    "취소",
    "기각",
    "각하",
    "정지",
    "종료",
    "종결",
    "기일경과",
)

# 권리분석 또는 점유 텍스트가 불명확하거나 파싱 누락으로 판단되는 보수적 제외 키워드
AMBIGUOUS_OR_MISSING_KEYWORDS: Tuple[str, ...] = (
    "파싱누락",
    "파싱 누락",
    "파싱실패",
    "파싱 실패",
    "권리분석 불명",
    "권리관계 불명",
    "권리분석 미상",
    "점유관계 미상",
    "점유현황 미상",
    "점유자 미상",
    "미상 임차인",
    "미상임차인",
    "미상 점유자",
    "미상점유자",
    "임차인 미상",
    "전입세대 미상",
    "확인불가",
    "확인 불가",
    "판단불가",
    "판단 불가",
    "불명확",
    "정보없음",
    "정보 없음",
    "대항력 여지",
    "대항력 유무 불분명",
    "배당요구종기일 미준수",
    "배당요구 미신청",
    "배당요구 하지 않",
    "배당요구하지 않",
    "배당요구종기일 이후",
)


@dataclass
class ScreeningConfig:
    """안전 매물 필터링 임계값 및 조건 설정"""
    allowed_property_types: Tuple[str, ...] = field(
        default_factory=lambda: settings.SAFE_ALLOWED_PROPERTY_TYPES
    )
    excluded_property_types: Tuple[str, ...] = field(
        default_factory=lambda: settings.SAFE_EXCLUDED_PROPERTY_TYPES
    )
    target_city: str = field(default_factory=lambda: settings.SAFE_TARGET_CITY)
    # 빈 튜플/리스트이면 서울특별시 전역 허용, 지정 시 해당 구만 허용 (예: ("광진구", "강동구", "강남구"))
    target_districts: Tuple[str, ...] = field(
        default_factory=lambda: settings.SAFE_TARGET_DISTRICTS
    )
    min_failed_count: int = field(default_factory=lambda: settings.SAFE_MIN_FAILED_COUNT)
    max_min_bid_to_appraisal_ratio: float = field(
        default_factory=lambda: settings.SAFE_MAX_MIN_BID_TO_APPRAISAL_RATIO
    )
    min_market_discount_ratio: float = field(
        default_factory=lambda: settings.SAFE_MIN_MARKET_DISCOUNT_RATIO
    )
    special_right_keywords: Tuple[str, ...] = field(
        default_factory=lambda: settings.SAFE_SPECIAL_RIGHT_KEYWORDS
    )
    # 시세(실거래가 또는 KB시세 하한가) 연동 필수 여부
    require_market_price: bool = True
    # 실거래 API 미연동 추정치 시세 제외 여부
    exclude_estimated_market_price: bool = True
    # 낙찰/취하/기각/변경/정지 등 종료 상태 물건 기본 스크리닝 제외 여부
    exclude_closed_status: bool = True
    # 매각기일 < 기준일 경과 물건 기본 스크리닝 제외 여부 (reference_date 전달 시에도 적용)
    exclude_expired_date: bool = False


def extract_complex_name(prop_or_dict: Union[AuctionProperty, Dict[str, Any]]) -> str:
    """매물 데이터에서 단지명(아파트/주상복합 단지명)을 추출합니다."""
    if isinstance(prop_or_dict, AuctionProperty):
        if prop_or_dict.naver_land and prop_or_dict.naver_land.complex_or_area_name:
            raw_name = prop_or_dict.naver_land.complex_or_area_name.strip()
            # 괄호 부가정보 제거 (예: '공덕래미안 (공덕동)' -> '공덕래미안')
            cleaned = re.sub(r"\s*\([^)]*\)\s*$", "", raw_name).strip()
            if cleaned:
                return cleaned
        addr = prop_or_dict.address or ""
    else:
        if prop_or_dict.get("complex_name"):
            return str(prop_or_dict["complex_name"]).strip()
        naver_land = prop_or_dict.get("naver_land")
        if isinstance(naver_land, dict) and naver_land.get("complex_or_area_name"):
            raw_name = str(naver_land["complex_or_area_name"]).strip()
            cleaned = re.sub(r"\s*\([^)]*\)\s*$", "", raw_name).strip()
            if cleaned:
                return cleaned
        addr = str(prop_or_dict.get("address") or "")

    # 주소에서 지번 뒤의 단지명 추출 시도 (예: '서울특별시 마포구 공덕동 465 공덕래미안 104동 1102호')
    tokens = addr.split()
    candidate_tokens: List[str] = []
    for tok in tokens:
        if tok.startswith(("서울", "경기", "인천")) or tok.endswith(("시", "구", "군", "동", "읍", "면", "로", "길")):
            continue
        if re.match(r"^\d+(?:-\d+)?$", tok):
            continue
        if re.match(r"^\d+(?:동|호|층)$", tok) or "층" in tok or "호" in tok:
            break
        candidate_tokens.append(tok)
    if candidate_tokens:
        return " ".join(candidate_tokens)
    return addr.strip() or "미상단지"


def is_closed_auction_status(
    auction_status: str,
    winning_bid_price: Optional[int] = None,
) -> bool:
    """법원 경매 진행상태가 매각(낙찰), 취하, 변경, 기일경과 등으로 종료된 상태인지 판별합니다."""
    if winning_bid_price is not None and winning_bid_price > 0:
        return True
    st = (auction_status or "").strip()
    if not st:
        return False
    return any(kw in st for kw in CLOSED_AUCTION_STATUS_KEYWORDS)


def is_auction_closed_or_expired(
    auction_status: str,
    auction_date: Optional[str] = None,
    winning_bid_price: Optional[int] = None,
    today_str: Optional[str] = None,
) -> bool:
    """
    경매 물건이 이미 낙찰·종료·취하·정지되었거나, 매각기일이 오늘보다 과거로 지나
    현재 입찰 가능한 활성 매물이 아닌지 판별합니다.
    """
    if is_closed_auction_status(auction_status, winning_bid_price):
        return True
    dt = (auction_date or "").strip()[:10]
    if dt and re.match(r"^\d{4}-\d{2}-\d{2}$", dt):
        ref_today = today_str or date.today().isoformat()
        if dt < ref_today:
            return True
    return False


class SafePropertyScreener:
    """
    경매 데이터 수집 파이프라인에서 권리관계가 깨끗하고 가격 메리트가 확보된 '안전 매물'을
    독립적으로 필터링하고 안전 점수 및 요약 태그를 산출하는 스크리닝 모듈.
    """

    def __init__(self, config: Optional[ScreeningConfig] = None) -> None:
        self.config = config or ScreeningConfig()

    def screen(
        self,
        prop: Union[AuctionProperty, Dict[str, Any], None],
        reference_date: Optional[date] = None,
        exclude_expired_date: Optional[bool] = None,
    ) -> ScreeningResult:
        """
        단일 경매 매물이 4대 안전 매물 조건을 모두 충족하는지 보수적으로 판별합니다.
        권리분석 텍스트가 불명확하거나 필수 파싱 항목이 누락된 경우 보수적으로 제외(is_safe=False)합니다.
        """
        if prop is None:
            return ScreeningResult(
                is_safe=False,
                status="REJECTED",
                safety_score=0,
                summary_tags=[],
                rejection_reasons=["매물 데이터 누락 (None)"],
            )

        data = self._normalize_input(prop)
        rejection_reasons: List[str] = []

        # 0-A. 지분매각(공유지분) 원천 제외 (Hard Filter) — 점수 계산·추천 리스트 진입 전 즉시 차단
        full_share_text = " ".join(
            part
            for part in (
                data["base_right_info"],
                data["occupancy_detail"],
                data["extra_rights_text"],
                data["share_ratio_note"],
                data["share_sale_snippet"],
            )
            if part
        )
        share_info = analyze_share_sale(
            text=full_share_text,
            address=data["address"],
            property_type=data["property_type"],
            exclusive_area_m2=data["original_exclusive_area_m2"] or data["exclusive_area_m2"],
            appraisal_price=data["appraisal_price"],
            reference_market_value=data["reference_market_price"],
        )
        if data["is_share_sale"] or data["is_share_auction"] or share_info["is_share_sale"]:
            share_desc = (
                data["share_sale_reason"]
                or data["share_ratio_note"]
                or str(share_info["reason"])
                or "지분매각(공유지분 경매) 물건"
            )
            share_snippet = (
                data["share_sale_snippet"]
                or str(share_info["snippet"])
                or full_share_text[:120]
            )
            orig_area = data["original_exclusive_area_m2"] or data["exclusive_area_m2"]
            logger.warning(
                "[%s] screener excluded case_no=%s item_no=%s original_exclusive_area_m2=%.2f reason=%s snippet=%r",
                FILTER_STATUS_EXCLUDED_SHARE_SALE,
                data["case_no"],
                data["item_no"],
                orig_area,
                share_desc,
                share_snippet,
            )
            share_reasons = [
                f"[{FILTER_STATUS_EXCLUDED_SHARE_SALE}] 지분매각(공유지분) 매물 원천 제외: {share_desc}"
            ]
            for sp_kw in self.config.special_right_keywords:
                if sp_kw in full_share_text:
                    share_reasons.append(f"매각물건명세서 특수권리 키워드 포함: '{sp_kw}'")
            return ScreeningResult(
                is_safe=False,
                status=FILTER_STATUS_EXCLUDED_SHARE_SALE,
                is_share_sale=True,
                share_sale_snippet=share_snippet,
                safety_score=0,
                summary_tags=[],
                rejection_reasons=share_reasons,
            )

        # 0-B. 필수 필드 및 파싱 이상치 검증 (예외 처리: 보수적 제외)
        if not data["case_no"] or not data["address"] or not data["property_type"]:
            rejection_reasons.append("필수 기본 정보(사건번호/주소/물건유형) 파싱 누락")
        if data["appraisal_price"] <= 0 or data["min_bid_price"] <= 0:
            rejection_reasons.append("감정가 또는 최저매각가격 파싱 누락/비정상(0원 이하)")
        if data["exclusive_area_m2"] <= 0:
            rejection_reasons.append("전용면적 파싱 누락/비정상(0㎡ 이하)")
        if not data["sanity_check_passed"]:
            rejection_reasons.append("파싱 데이터 이상치 검증(Sanity Check) 미통과")
        if not data["base_right_info"].strip() or not data["occupancy_detail"].strip():
            rejection_reasons.append("권리분석 또는 점유현황 텍스트 파싱 누락 (보수적 제외)")

        # 0-C. 종료 상태(낙찰/취하/기각/변경/정지 등) 및 기일경과 물건 제외
        check_expired = (
            exclude_expired_date
            if exclude_expired_date is not None
            else (self.config.exclude_expired_date or reference_date is not None)
        )
        if self.config.exclude_closed_status and is_closed_auction_status(
            data["auction_status"], data["winning_bid_price"]
        ):
            rejection_reasons.append(
                f"종료 물건(복기 대상) 기본 스크리닝 제외: 현재 상태 '{data['auction_status']}'"
            )
        elif check_expired and is_auction_closed_or_expired(
            data["auction_status"],
            data["auction_date"],
            data["winning_bid_price"],
            today_str=reference_date.isoformat() if reference_date else None,
        ):
            rejection_reasons.append(
                f"매각기일 경과/종료 물건 기본 스크리닝 제외: 매각기일 {data['auction_date']} (상태: '{data['auction_status']}')"
            )

        if rejection_reasons:
            return ScreeningResult(
                is_safe=False,
                status="REJECTED",
                safety_score=0,
                summary_tags=[],
                rejection_reasons=rejection_reasons,
            )

        # 1. 물건 유형 및 입지 검사
        self._check_property_type_and_location(data, rejection_reasons)

        # 2. 가격 메리트 (유찰 횟수, 감정가 대비 최저가 비율, 시세 대비 할인율) 검사
        min_bid_ratio, market_discount_ratio, ref_market_price = self._check_price_merit(
            data, rejection_reasons
        )

        # 3. 권리관계 안전성 (인수 리스크, 미상 임차인/배당요구종기일 미준수, 특수권리 키워드) 검사
        self._check_rights_safety(data, rejection_reasons)

        # 4. 명도 용이성 (소유자/채무자 점유 또는 보증금 전액 배당이 확실한 후순위 임차인) 검사
        occupancy_tag = self._check_eviction_ease(data, rejection_reasons)

        is_safe = len(rejection_reasons) == 0
        if not is_safe:
            return ScreeningResult(
                is_safe=False,
                status="REJECTED",
                safety_score=0,
                summary_tags=[],
                rejection_reasons=rejection_reasons,
                min_bid_to_appraisal_ratio=round(min_bid_ratio, 4),
                market_discount_ratio=(
                    round(market_discount_ratio, 4)
                    if market_discount_ratio is not None
                    else None
                ),
                reference_market_price=ref_market_price,
            )

        # 5. 요약 태그 및 안전 점수 생성
        summary_tags = self._build_summary_tags(
            failed_count=data["failed_count"],
            min_bid_ratio=min_bid_ratio,
            market_discount_ratio=market_discount_ratio,
            occupancy_tag=occupancy_tag,
        )
        safety_score = self._calculate_safety_score(
            min_bid_ratio=min_bid_ratio,
            market_discount_ratio=market_discount_ratio,
            occupancy_tag=occupancy_tag,
            unpaid_mgmt_fee=data["unpaid_mgmt_fee"],
        )

        return ScreeningResult(
            is_safe=True,
            safety_score=safety_score,
            summary_tags=summary_tags,
            rejection_reasons=[],
            min_bid_to_appraisal_ratio=round(min_bid_ratio, 4),
            market_discount_ratio=(
                round(market_discount_ratio, 4)
                if market_discount_ratio is not None
                else None
            ),
            reference_market_price=ref_market_price,
        )

    def to_watchlist_item(
        self,
        prop: Union[AuctionProperty, Dict[str, Any]],
        screening_result: Optional[ScreeningResult] = None,
        status: str = "NEW",
    ) -> WatchlistPoolItem:
        """스크리닝 결과를 바탕으로 WatchlistPoolItem 모델을 생성합니다."""
        res = screening_result or self.screen(prop)
        data = self._normalize_input(prop)
        resolved_status = "CLOSED" if is_closed_auction_status(
            data["auction_status"], data["winning_bid_price"]
        ) else status
        return WatchlistPoolItem(
            case_no=data["case_no"],
            item_no=data["item_no"],
            court_code=data["court_code"],
            court_name=data["court_name"],
            complex_name=data["complex_name"],
            address=data["address"],
            property_type=data["property_type"],
            exclusive_area_m2=data["exclusive_area_m2"],
            appraisal_price=data["appraisal_price"],
            min_bid_price=data["min_bid_price"],
            reference_market_price=res.reference_market_price or data["reference_market_price"] or 0,
            failed_count=data["failed_count"],
            auction_date=data["auction_date"],
            auction_status=data["auction_status"],
            status=resolved_status,
            safety_score=res.safety_score,
            summary_tags=list(res.summary_tags),
        )

    def filter_safe_properties(
        self,
        properties: Sequence[Union[AuctionProperty, Dict[str, Any]]],
    ) -> List[Tuple[Union[AuctionProperty, Dict[str, Any]], ScreeningResult]]:
        """매물 리스트 중 안전 매물 조건을 통과한 (매물, ScreeningResult) 목록만 반환합니다."""
        passed: List[Tuple[Union[AuctionProperty, Dict[str, Any]], ScreeningResult]] = []
        for p in properties:
            res = self.screen(p)
            if res.is_safe:
                passed.append((p, res))
        return passed

    def _normalize_input(
        self,
        prop: Union[AuctionProperty, Dict[str, Any]],
    ) -> Dict[str, Any]:
        """AuctionProperty 객체 또는 dict를 일관된 내부 검증용 dict로 변환합니다."""
        if isinstance(prop, AuctionProperty):
            # 시세 추출: 국토부 실거래 유사면적 평균가 우선, 없으면 추천 기준시세 또는 디스코 실매각가
            molit_price = prop.molit.similar_area_avg_price if prop.molit else 0
            rec_market = (
                prop.recommendation.estimated_market_value
                if prop.recommendation and prop.recommendation.estimated_market_value > 0
                else 0
            )
            ref_market = molit_price if molit_price > 0 else rec_market
            verified_ptype = (
                prop.naver_land.verified_property_type
                if prop.naver_land and prop.naver_land.verified_property_type
                else ""
            )
            court_code = prop.court_code or resolve_court_code(prop.court_name)
            est_kws = ("미연동", "추정치", "감정가기준추정", "감정가 기준 추정")
            molit_trend = (prop.molit.recent_trend if prop.molit else "") or ""
            disco_case = (prop.disco.recent_sold_case if prop.disco else "") or ""
            is_est_price = bool(
                prop.is_estimated_price
                or any(k in molit_trend for k in est_kws)
                or any(k in disco_case for k in est_kws)
            )
            return {
                "case_no": normalize_case_no(prop.case_no),
                "item_no": int(prop.item_no or 1),
                "court_code": court_code,
                "court_name": prop.court_name or "",
                "complex_name": extract_complex_name(prop),
                "address": (prop.address or "").strip(),
                "property_type": (prop.property_type or "").strip(),
                "verified_property_type": verified_ptype.strip(),
                "exclusive_area_m2": float(prop.exclusive_area_m2 or 0.0),
                "original_exclusive_area_m2": float(
                    prop.original_exclusive_area_m2 or prop.exclusive_area_m2 or 0.0
                ),
                "appraisal_price": int(prop.appraisal_price or 0),
                "min_bid_price": int(prop.min_bid_price or 0),
                "failed_count": int(prop.failed_count if prop.failed_count is not None else -1),
                "auction_date": (prop.auction_date or "").strip(),
                "auction_status": (prop.status or "진행중").strip(),
                "winning_bid_price": prop.winning_bid_price,
                "sanity_check_passed": bool(prop.sanity_check_passed),
                "is_estimated_price": is_est_price,
                "has_tenant": prop.has_tenant,
                "occupant_type": (prop.occupant_type or "").strip(),
                "occupancy_detail": (prop.occupancy_detail or "").strip(),
                "has_rights_defect": prop.has_rights_defect,
                "is_violation_building": bool(prop.bdsplanet.is_violation_building if prop.bdsplanet else False),
                "violation_building_note": (prop.bdsplanet.violation_building_note if prop.bdsplanet else "").strip(),
                "is_share_auction": bool(prop.is_share_auction or prop.is_share_sale),
                "is_share_sale": bool(prop.is_share_sale or prop.is_share_auction),
                "share_ratio_note": (prop.share_ratio_note or "").strip(),
                "share_sale_reason": (prop.share_sale_reason or prop.share_ratio_note or "").strip(),
                "share_sale_snippet": (prop.share_sale_snippet or "").strip(),
                "base_right_info": (prop.base_right_info or "").strip(),
                "assumed_rights_amount": int(prop.assumed_rights_amount or 0),
                "unpaid_mgmt_fee": int(prop.unpaid_mgmt_fee or 0),
                "reference_market_price": int(ref_market or 0),
                "extra_rights_text": "",
                "is_junior_tenant_fully_covered": False,
            }

        # Dict 입력 처리
        raw_case = str(prop.get("case_no") or "").strip()
        norm_case = normalize_case_no(raw_case) if raw_case else ""
        court_name = str(prop.get("court_name") or "")
        court_code = str(prop.get("court_code") or resolve_court_code(court_name))

        # 시세: kb_lower_price(KB시세 하한가), recent_transaction_price(최근 실거래가), reference_market_price, molit.similar_area_avg_price 지원
        kb_lower = int(prop.get("kb_lower_price") or prop.get("kb_price_lower") or 0)
        recent_tx = int(
            prop.get("recent_transaction_price")
            or prop.get("recent_deal_price")
            or prop.get("reference_market_price")
            or prop.get("market_price")
            or 0
        )
        molit_obj = prop.get("molit")
        if recent_tx <= 0 and isinstance(molit_obj, dict):
            recent_tx = int(molit_obj.get("similar_area_avg_price") or 0)
        rec_obj = prop.get("recommendation")
        if recent_tx <= 0 and isinstance(rec_obj, dict):
            recent_tx = int(rec_obj.get("estimated_market_value") or 0)

        if kb_lower > 0 and recent_tx > 0:
            ref_market = min(kb_lower, recent_tx)
        else:
            ref_market = kb_lower if kb_lower > 0 else recent_tx

        naver_obj = prop.get("naver_land")
        verified_ptype = str(prop.get("verified_property_type") or "")
        if not verified_ptype and isinstance(naver_obj, dict):
            verified_ptype = str(naver_obj.get("verified_property_type") or "")

        extra_texts = [
            str(prop.get("court_doc_html") or ""),
            str(prop.get("remarks") or ""),
            str(prop.get("special_rights") or ""),
            str(prop.get("specification_text") or ""),
            str(prop.get("case_summary") or ""),
            str(prop.get("item_list_text") or ""),
            str(prop.get("auction_snippets") or ""),
        ]

        assumed_amt = prop.get("assumed_rights_amount")
        if assumed_amt is None:
            assumed_amt = prop.get("senior_tenant_deposit_assumed", 0)

        raw_share_flag = bool(prop.get("is_share_sale", False) or prop.get("is_share_auction", False))
        exc_area = float(prop.get("exclusive_area_m2") or 0.0)
        orig_area = float(prop.get("original_exclusive_area_m2") or exc_area or 0.0)

        bds_obj = prop.get("bdsplanet")
        is_violation_bldg = bool(
            prop.get("is_violation_building", False)
            or (isinstance(bds_obj, dict) and bds_obj.get("is_violation_building", False))
        )
        violation_note = str(
            prop.get("violation_building_note")
            or (bds_obj.get("violation_building_note") if isinstance(bds_obj, dict) else "")
            or ""
        ).strip()

        return {
            "case_no": norm_case,
            "item_no": int(prop.get("item_no") or 1),
            "court_code": court_code,
            "court_name": court_name,
            "complex_name": extract_complex_name(prop),
            "address": str(prop.get("address") or "").strip(),
            "property_type": str(prop.get("property_type") or "").strip(),
            "verified_property_type": verified_ptype.strip(),
            "exclusive_area_m2": exc_area,
            "original_exclusive_area_m2": orig_area,
            "appraisal_price": int(prop.get("appraisal_price") or 0),
            "min_bid_price": int(prop.get("min_bid_price") or 0),
            "failed_count": int(prop["failed_count"]) if prop.get("failed_count") is not None else -1,
            "auction_date": str(prop.get("auction_date") or "").strip(),
            "auction_status": str(prop.get("auction_status") or prop.get("status") or "진행중").strip(),
            "winning_bid_price": prop.get("winning_bid_price"),
            "sanity_check_passed": bool(prop.get("sanity_check_passed", True)),
            "is_estimated_price": bool(prop.get("is_estimated_price", False)),
            "has_tenant": prop.get("has_tenant"),
            "occupant_type": str(prop.get("occupant_type") or "").strip(),
            "occupancy_detail": str(prop.get("occupancy_detail") or "").strip(),
            "has_rights_defect": bool(prop.get("has_rights_defect", False)),
            "is_violation_building": is_violation_bldg,
            "violation_building_note": violation_note,
            "is_share_auction": raw_share_flag,
            "is_share_sale": raw_share_flag,
            "share_ratio_note": str(prop.get("share_ratio_note") or "").strip(),
            "share_sale_reason": str(prop.get("share_sale_reason") or prop.get("share_ratio_note") or "").strip(),
            "share_sale_snippet": str(prop.get("share_sale_snippet") or "").strip(),
            "base_right_info": str(prop.get("base_right_info") or "").strip(),
            "assumed_rights_amount": int(assumed_amt if assumed_amt is not None else -1),
            "unpaid_mgmt_fee": int(prop.get("unpaid_mgmt_fee") or 0),
            "reference_market_price": int(ref_market or 0),
            "extra_rights_text": " ".join(t for t in extra_texts if t),
            "is_junior_tenant_fully_covered": bool(
                prop.get("is_junior_tenant_fully_covered", False)
            ),
        }

    def _check_property_type_and_location(
        self,
        data: Dict[str, Any],
        rejection_reasons: List[str],
    ) -> None:
        """
        1. 물건 유형 및 입지
           - 용도: 아파트 (주상복합 포함, 오피스텔/빌라/토지 제외)
           - 지역: 서울특별시 전역 (또는 지정된 관심 구 리스트: 예. 광진구, 강동구, 강남구 등)
        """
        ptype = data["property_type"]
        v_ptype = data["verified_property_type"]
        combined_ptype = f"{ptype} {v_ptype}".strip()

        # 제외 유형(오피스텔, 빌라, 다세대, 연립, 토지, 숙박 등) 포함 시 즉시 제외
        for exc in self.config.excluded_property_types:
            if exc in combined_ptype:
                rejection_reasons.append(
                    f"물건 유형 부적합: '{ptype}' (제외 대상 '{exc}' 포함 — 아파트/주상복합만 허용)"
                )
                break
        else:
            # 허용 유형(아파트, 주상복합) 포함 여부 확인
            if not any(allw in combined_ptype for allw in self.config.allowed_property_types):
                rejection_reasons.append(
                    f"물건 유형 부적합: '{ptype}' (아파트/주상복합만 허용)"
                )

        # 지역 검사: 서울특별시 여부
        address = data["address"]
        target_city = self.config.target_city
        is_target_city = (
            address.startswith(target_city)
            or f"{target_city}특별시" in address
            or f"{target_city}시" in address
        )
        if not is_target_city:
            rejection_reasons.append(
                f"지역 조건 미충족: '{address}' ({target_city}특별시 소재 매물만 허용)"
            )
            return

        # 관심 구(target_districts)가 지정된 경우 해당 구 포함 여부 확인
        if self.config.target_districts:
            if not any(gu in address for gu in self.config.target_districts):
                allowed_gu_str = ", ".join(self.config.target_districts)
                rejection_reasons.append(
                    f"관심 구 조건 미충족: '{address}' (지정 관심 구: {allowed_gu_str})"
                )

    def _check_price_merit(
        self,
        data: Dict[str, Any],
        rejection_reasons: List[str],
    ) -> Tuple[float, Optional[float], Optional[int]]:
        """
        2. 가격 메리트 (유찰 및 할인율)
           - 유찰 횟수: 1회 이상 유찰된 물건 (유찰횟수 >= 1)
           - 최저가 비율: 감정가 대비 최저매각가격 비율이 80% 이하 (최저가 / 감정가 <= 0.80)
           - (시세 연동 시) 최근 실거래가 또는 KB시세 하한가 대비 최저가가 최소 15% 이상 저렴할 것
        """
        failed_count = data["failed_count"]
        if failed_count < self.config.min_failed_count:
            rejection_reasons.append(
                f"유찰 횟수 미달: {failed_count}회 유찰 (최소 {self.config.min_failed_count}회 이상 유찰 필요)"
            )

        appraisal = max(data["appraisal_price"], 1)
        min_bid = data["min_bid_price"]
        min_bid_ratio = min_bid / appraisal

        if min_bid_ratio > self.config.max_min_bid_to_appraisal_ratio + 1e-6:
            rejection_reasons.append(
                f"감정가 대비 최저가 비율 초과: {min_bid_ratio * 100:.1f}% "
                f"(기준 {self.config.max_min_bid_to_appraisal_ratio * 100:.0f}% 이하)"
            )

        ref_market = data["reference_market_price"]
        market_discount_ratio: Optional[float] = None
        if (
            self.config.require_market_price
            and self.config.exclude_estimated_market_price
            and data.get("is_estimated_price")
        ):
            rejection_reasons.append(
                "⚠️ 실거래 API 미연동 추정치 기반 — 실제 실거래 시세 확인 전 안전 매물 선정 보류"
            )
        elif ref_market and ref_market > 0:
            market_discount_ratio = (ref_market - min_bid) / ref_market
            if market_discount_ratio < self.config.min_market_discount_ratio - 1e-6:
                rejection_reasons.append(
                    f"시세 대비 최저가 할인율 부족: 시세 대비 {market_discount_ratio * 100:.1f}% 저렴 "
                    f"(최소 {self.config.min_market_discount_ratio * 100:.0f}% 이상 저렴해야 함)"
                )
        elif self.config.require_market_price:
            rejection_reasons.append(
                "시세(최근 실거래가 또는 KB시세 하한가) 데이터 누락 (보수적 제외)"
            )

        return min_bid_ratio, market_discount_ratio, (ref_market if ref_market > 0 else None)

    def _check_rights_safety(
        self,
        data: Dict[str, Any],
        rejection_reasons: List[str],
    ) -> None:
        """
        3. 권리관계 안전성 (인수 리스크 제거)
           - 말소기준권리 이후 전입한 대항력 있는 선순위 임차인이 없을 것 (선순위 임차인 보증금 인수액 == 0)
           - 배당요구종기일 미준수 또는 대항력 여지가 있는 미상 임차인/점유자가 없을 것
           - 매각물건명세서 상 특수권리(유치권, 법정지상권, 분묘기지권, 선순위 가처분/가등기, 지분매각, 재매각) 키워드가 포함되지 않을 것
        """
        base_right = data["base_right_info"]
        occ_detail = data["occupancy_detail"]
        extra_text = data["extra_rights_text"]
        full_rights_text = f"{base_right} {occ_detail} {extra_text}".strip()

        # 3-0. 불명확/미상/배당요구종기일 미준수 텍스트 검사 (예외 처리 & 미상 점유자 차단)
        for amb_kw in AMBIGUOUS_OR_MISSING_KEYWORDS:
            if amb_kw in full_rights_text:
                rejection_reasons.append(
                    f"권리/점유 리스크 또는 불명확 텍스트 감지: '{amb_kw}' (보수적 제외)"
                )
                break

        # 3-1. 선순위 임차인 보증금 인수액 및 권리상 하자 플래그 검사
        if data["assumed_rights_amount"] != 0:
            rejection_reasons.append(
                f"인수 권리/보증금 존재: {data['assumed_rights_amount']:,}원 (인수액 0원이어야 함)"
            )
        if data.get("is_violation_building"):
            v_note = data.get("violation_building_note") or "건축물대장 표제부 위반건축물 등재"
            rejection_reasons.append(
                f"🚨 건축물대장 위반건축물 등재 ({v_note} — 정책대출·전세보증보험 불가 및 이행강제금 리스크)"
            )
        if data["has_rights_defect"]:
            rejection_reasons.append("권리상 하자 플래그(has_rights_defect=True) 존재")

        # 텍스트 상 선순위 대항력 임차인 / 보증금 인수 문구 검사 (명시적 '없음/0원' 문구는 안전으로 구분)
        sanitized_for_senior = full_rights_text
        for safe_phrase in (
            "선순위 임차인 없음",
            "선순위임차인 없음",
            "선순위 대항력 임차인 없음",
            "대항력 있는 임차인 없음",
            "대항력있는 임차인 없음",
            "대항력 없음",
            "대항력없음",
            "보증금 인수 위험 0원",
            "보증금 인수 위험 없음",
            "보증금 인수 없음",
            "인수할 권리나 보증금 없음",
            "인수할 사항 없음",
            "인수권리 없음",
            "인수 권리 0원",
            "인수보증금 0원",
        ):
            sanitized_for_senior = sanitized_for_senior.replace(safe_phrase, "")

        for danger_senior_kw in (
            "선순위 임차인",
            "선순위임차인",
            "선순위 대항력",
            "대항력 있는 임차인",
            "대항력있는 임차인",
            "보증금 인수",
            "보증금 전액 매수인 인수",
            "보증금 매수인 인수",
            "미배당분 매수인 인수",
        ):
            if danger_senior_kw in sanitized_for_senior:
                rejection_reasons.append(
                    f"선순위 대항력 임차인 또는 보증금 인수 리스크 감지: '{danger_senior_kw}'"
                )
                break

        # 3-2. 특수권리 키워드 포함 여부 검사 (매각물건명세서 등)
        for sp_kw in self.config.special_right_keywords:
            if sp_kw in full_rights_text:
                rejection_reasons.append(
                    f"매각물건명세서 특수권리 키워드 포함: '{sp_kw}'"
                )

        # 3-3. 지분매각(공유지분 경매) 다층 감지 차단 (대지지분 오탐 방지 + 시세 괴리·서울 저감정가 감지 포함)
        detected_share, detected_share_note = detect_share_auction(
            text=full_rights_text,
            address=data["address"],
            property_type=data["property_type"],
            exclusive_area_m2=data["exclusive_area_m2"],
            appraisal_price=data["appraisal_price"],
            reference_market_value=data["reference_market_price"],
        )
        if data.get("is_share_auction") or detected_share:
            share_desc = data.get("share_ratio_note") or detected_share_note or "지분매각(공유지분 경매) 물건"
            rejection_reasons.append(f"지분매각(공유지분) 매물 제외: {share_desc}")

    def _check_eviction_ease(
        self,
        data: Dict[str, Any],
        rejection_reasons: List[str],
    ) -> str:
        """
        4. 명도 용이성
           - 점유 현황이 '소유자(채무자) 점유'이거나, 보증금 전액 배당이 확실한 '후순위 임차인'일 것
        Returns:
           통과 시 요약 태그 문자열 ('소유자점유' 또는 '후순위임차인(전액배당)')
        """
        occ_type = data["occupant_type"]
        occ_detail = data["occupancy_detail"]
        base_right = data["base_right_info"]
        combined_occ = f"{occ_type} {occ_detail} {base_right}"

        # 미상 점유자 또는 제3자/불명 점유는 즉시 제외
        if any(bad in occ_type for bad in ("미상", "불명", "제3자", "공실", "숙박", "영업")):
            rejection_reasons.append(f"명도 용이성 미충족 (점유자 유형: '{occ_type}')")
            return ""

        # Case A: 소유자(채무자) 점유
        is_owner_type = occ_type in ("소유자", "채무자", "소유자(채무자)", "채무자(소유자)")
        if is_owner_type and not data["has_tenant"]:
            return "소유자점유"

        # Case B: 보증금 전액 배당이 확실한 후순위 임차인
        is_tenant_involved = ("임차인" in occ_type) or ("후순위" in occ_type) or bool(data["has_tenant"])
        if is_tenant_involved:
            is_junior = (
                data["is_junior_tenant_fully_covered"]
                or ("후순위" in combined_occ)
                or ("말소기준권리 이후 전입" in combined_occ)
                or ("대항력 없음" in combined_occ)
                or ("대항력없음" in combined_occ)
            )
            is_full_dividend = (
                data["is_junior_tenant_fully_covered"]
                or ("전액 배당" in combined_occ)
                or ("전액배당" in combined_occ)
            )
            no_assumed_deposit = (data["assumed_rights_amount"] == 0) and (not data["has_rights_defect"])

            if is_junior and is_full_dividend and no_assumed_deposit:
                return "후순위임차인(전액배당)"

            rejection_reasons.append(
                "임차인 점유 매물이나 '보증금 전액 배당이 확실한 후순위 임차인' 요건이 확인되지 않음 (보수적 제외)"
            )
            return ""

        rejection_reasons.append(
            f"명도 용이성 미충족: 점유 현황('{occ_type}')이 소유자(채무자) 점유 또는 전액배당 후순위 임차인이 아님"
        )
        return ""

    def _build_summary_tags(
        self,
        failed_count: int,
        min_bid_ratio: float,
        market_discount_ratio: Optional[float],
        occupancy_tag: str,
    ) -> List[str]:
        """
        3-3. 안전 점수 및 요약 태그 생성
        예: ["1회유찰", "시세대비-20%", "선순위임차인없음", "소유자점유"]
        """
        tags: List[str] = [f"{failed_count}회유찰"]
        if market_discount_ratio is not None and market_discount_ratio > 0:
            discount_pct = int(round(market_discount_ratio * 100))
            tags.append(f"시세대비-{discount_pct}%")
        else:
            app_discount_pct = int(round((1.0 - min_bid_ratio) * 100))
            tags.append(f"감정가대비-{app_discount_pct}%")

        tags.append("선순위임차인없음")
        if occupancy_tag:
            tags.append(occupancy_tag)
        return tags

    def _calculate_safety_score(
        self,
        min_bid_ratio: float,
        market_discount_ratio: Optional[float],
        occupancy_tag: str,
        unpaid_mgmt_fee: int,
    ) -> int:
        """안전 매물 종합 점수(0~100점) 산출"""
        score = 80
        # 시세 할인율 가산점 (최대 +10점)
        if market_discount_ratio is not None:
            extra_disc = max(0.0, market_discount_ratio - self.config.min_market_discount_ratio)
            score += min(10, int(round(extra_disc * 50)) + 3)
        else:
            app_disc = max(0.0, 1.0 - min_bid_ratio)
            score += min(8, int(round(app_disc * 25)))

        # 점유 형태 가산점
        if occupancy_tag == "소유자점유":
            score += 5
        elif occupancy_tag == "후순위임차인(전액배당)":
            score += 3

        # 미납관리비 건전성 가산점
        if unpaid_mgmt_fee <= 1_000_000:
            score += 5
        elif unpaid_mgmt_fee <= 3_000_000:
            score += 2
        elif unpaid_mgmt_fee > 5_000_000:
            score -= 5

        return max(1, min(100, score))


def format_watchlist_alert_message(new_items: Sequence[WatchlistPoolItem]) -> str:
    """
    신규 발굴(status='NEW')되어 관심 매물 풀에 적재된 안전 매물 요약 리스트를
    알림(Telegram 등) 전송용 HTML 포맷 메시지로 생성합니다.
    포함 항목: 사건번호, 단지명, 전용면적, 감정가/최저가, 매각기일, 안전 태그
    """
    if not new_items:
        return ""

    def _fmt_price(won: int) -> str:
        man = won // 10_000
        eok = man // 10_000
        rem = man % 10_000
        if eok > 0 and rem > 0:
            return f"{eok}억 {rem:,}만원"
        if eok > 0:
            return f"{eok}억원"
        return f"{man:,}만원"

    lines = [
        f"🛡 <b>[안전 경매 매물 신규 발굴 알림 — NEW {len(new_items)}건]</b>",
        "권리관계 무하자 · 가격 메리트(유찰/시세할인) · 명도 용이성 기준을 모두 통과한 신규 안전 매물입니다.",
        "━━━━━━━━━━━━━━━━━━━━",
    ]
    for idx, item in enumerate(new_items, 1):
        case_label = (
            f"{item.case_no} (물건번호 {item.item_no})"
            if item.item_no > 1
            else item.case_no
        )
        tags_str = " ".join(f"<code>#{t}</code>" for t in item.summary_tags)
        ratio_pct = (
            int(round((item.min_bid_price / item.appraisal_price) * 100))
            if item.appraisal_price > 0
            else 0
        )
        lines.append(
            f"\n<b>{idx}. [{case_label}] {item.complex_name}</b> (안전점수 {item.safety_score}점)\n"
            f" • <b>전용면적</b>: {item.exclusive_area_m2}㎡ ({item.property_type})\n"
            f" • <b>감정가 / 최저가</b>: {_fmt_price(item.appraisal_price)} / <b>{_fmt_price(item.min_bid_price)}</b> ({ratio_pct}%)\n"
            f" • <b>매각기일</b>: {item.auction_date} ({item.failed_count}회 유찰)\n"
            f" • <b>안전 태그</b>: {tags_str}"
        )

    return "\n".join(lines)


HONEY_SEOUL_CORE_DISTRICTS: Tuple[str, ...] = (
    "강남구",
    "서초구",
    "송파구",
    "용산구",
    "성동구",
    "마포구",
    "광진구",
    "중구",
    "종로구",
    "양천구",
    "영등포구",
    "동작구",
    "강동구",
    "서대문구",
    "성북구",
)


@dataclass
class HoneyDealRankedItem:
    """정기리포트 꿀매물 TOP 10 선정 결과 항목 (대단지·가격·권리·역세권·학군 종합)"""

    rank: int
    prop: AuctionProperty
    complex_name: str
    honey_score: int
    households: int
    pyeong: float
    min_bid_ratio_pct: int
    reference_market_price: int
    safety_margin_won: int
    reasons: List[str] = field(default_factory=list)
    caution_note: str = ""
    location_intel: Optional[LocationIntel] = None
    transit_score: int = 0
    school_score: int = 0


def _resolve_reference_market_price(prop: AuctionProperty) -> Tuple[int, bool]:
    """실거래/추정 시세 중 신뢰 가능한 기준 시세와 검증 완료 여부를 반환합니다."""
    verified = not bool(prop.is_estimated_price)
    if prop.molit and prop.molit.total_tx_count > 0 and prop.molit.similar_area_avg_price > 0:
        return int(prop.molit.similar_area_avg_price), True
    if prop.recommendation and prop.recommendation.estimated_market_value > 0:
        return int(prop.recommendation.estimated_market_value), verified
    if prop.disco and prop.disco.nearby_sold_price_avg > 0:
        return int(prop.disco.nearby_sold_price_avg), verified
    return int(prop.appraisal_price or 0), False


def _extract_honey_complex_name(prop: AuctionProperty) -> str:
    """단지명이 법정동명(예: '신대방동')으로만 추출된 경우 주소 본문에서 실제 아파트 단지명을 추출합니다."""
    cand = extract_complex_name(prop)
    addr = (prop.address or "").strip()
    if cand and not re.match(r"^[가-힣0-9]+(?:동|동\d+가|가)$", cand):
        return cand
    # 주소 패턴: '... XX동 719 동작상떼빌 101동 ...' 또는 '... (삼성동,삼성동센트럴아이파크)'
    m_paren = re.search(r"\([^,)]+,\s*([^)]+)\)", addr)
    if m_paren:
        extracted = m_paren.group(1).strip()
        if extracted:
            return extracted
    m_body = re.search(
        r"(?:동|가)\s+\d+(?:-\d+)?\s+([가-힣A-Za-z0-9·\-\s]{2,28}?)(?=\s+(?:제?\d+동|제?\d+층|\d+층|\d+호|[가-힣A-Za-z]+동\s+\d+층)|$)",
        addr,
    )
    if m_body:
        extracted = m_body.group(1).strip()
        if extracted and not re.match(r"^\d", extracted):
            return extracted
    return cand or "아파트"


def select_honey_deals_top10(
    properties: Sequence[AuctionProperty],
    *,
    limit: Optional[int] = None,
    max_min_bid_price: Optional[int] = None,
    min_exclusive_area_m2: Optional[float] = None,
    preferred_city: Optional[str] = None,
    reference_date: Optional[date] = None,
    location_intel_map: Optional[Dict[Tuple[str, str, int], LocationIntel]] = None,
) -> List[HoneyDealRankedItem]:
    """
    진행 중인 경매 매물 중 '서울 · 대단지 선호 · 최저가 12억 이하 · 20평대(전용 49㎡) 이상 ·
    권리상 하자 없음 · 지분매각 제외' 조건으로
    대단지 + 가격할인 + 권리안전 + 역세권 + 학군(초품아·학군티어·학원가)을 종합 평가해 TOP N을 선정합니다.
    """
    top_n = max(1, int(limit if limit is not None else settings.HONEY_TOP10_LIMIT))
    cap_price = int(
        max_min_bid_price
        if max_min_bid_price is not None
        else settings.HONEY_TOP10_MAX_MIN_BID
    )
    min_area = float(
        min_exclusive_area_m2
        if min_exclusive_area_m2 is not None
        else settings.HONEY_TOP10_MIN_AREA_M2
    )
    city_kw = (
        preferred_city
        if preferred_city is not None
        else settings.HONEY_TOP10_PREFERRED_CITY
    ).strip()
    today_str = (reference_date or date.today()).isoformat()

    fallback_intel_by_case: Dict[Tuple[str, int], LocationIntel] = {}
    if location_intel_map:
        for (_, cn, ino), intel in location_intel_map.items():
            fallback_intel_by_case[(normalize_case_no(cn), int(ino))] = intel

    scored_rows: List[Tuple[Tuple[int, int, int, int, str], HoneyDealRankedItem]] = []
    seen_keys: set[Tuple[str, str, int]] = set()

    for p in properties:
        # 1) 중복 제거
        norm_cn = normalize_case_no(p.case_no)
        key = (
            resolve_court_code(p.court_name or p.court_code or ""),
            norm_cn,
            int(p.item_no or 1),
        )
        if key in seen_keys:
            continue

        # 2) 아파트/주상복합 전용
        ptype = (p.property_type or "").strip()
        if not ("아파트" in ptype or "주상복합" in ptype):
            continue

        # 3) 지분매각 원천 제외
        if (
            p.is_share_auction
            or p.is_share_sale
            or p.filter_status == FILTER_STATUS_EXCLUDED_SHARE_SALE
        ):
            continue
        share_check = analyze_share_sale(
            text=" ".join(
                t for t in (p.base_right_info, p.occupancy_detail, p.unpaid_mgmt_note) if t
            ),
            address=p.address or "",
            property_type=ptype,
            exclusive_area_m2=float(p.exclusive_area_m2 or 0.0),
            appraisal_price=int(p.appraisal_price or 0),
        )
        if share_check.get("is_share_sale"):
            continue

        # 4) 진행 중 & 기일 미경과 매물만
        status_str = (p.status or "").strip()
        if any(kw in status_str for kw in CLOSED_AUCTION_STATUS_KEYWORDS):
            continue
        if p.winning_bid_price and p.winning_bid_price > 0:
            continue
        if not p.auction_date or p.auction_date < today_str:
            continue

        # 5) 지역 · 예산 · 평형 필터
        addr = (p.address or "").strip()
        if city_kw and not addr.startswith(city_kw):
            continue
        if p.min_bid_price <= 0 or p.appraisal_price <= 0:
            continue
        if cap_price > 0 and p.min_bid_price > cap_price:
            continue
        area_m2 = float(p.exclusive_area_m2 or 0.0)
        if area_m2 < min_area:
            continue

        # 6) 명백한 권리상 하자·특수권리 제외
        if p.has_rights_defect or int(p.assumed_rights_amount or 0) > 0:
            continue
        risk_blob = f"{p.base_right_info or ''} {p.occupancy_detail or ''}"
        if any(
            kw in risk_blob
            for kw in (
                "유치권",
                "법정지상권",
                "대지권미등기",
                "대지권 미등기",
                "선순위 가처분",
                "선순위가처분",
                "선순위 가등기",
                "선순위가등기",
                "위반건축물",
            )
        ):
            continue

        seen_keys.add(key)

        # ---- 종합 꿀매물 점수 산출 (100점 만점: 대단지24 + 가격24 + 권리16 + 역세권18 + 학군18) ----
        households = int(p.bdsplanet.household_count or 0) if p.bdsplanet else 0
        min_ratio = p.min_bid_price / p.appraisal_price
        min_ratio_pct = int(round(min_ratio * 100))
        ref_mkt, mkt_verified = _resolve_reference_market_price(p)
        margin_won = max(0, ref_mkt - p.min_bid_price)
        pyeong = round(area_m2 / 3.3058, 1)

        intel: Optional[LocationIntel] = None
        if location_intel_map:
            intel = location_intel_map.get(key) or fallback_intel_by_case.get(
                (norm_cn, int(p.item_no or 1))
            )

        score = 0
        reasons: List[str] = []

        # ① 대단지 프리미엄 (최대 24점)
        if households >= 1500:
            score += 24
            reasons.append(f"초대단지 {households:,}세대")
        elif households >= 1000:
            score += 20
            reasons.append(f"1,000세대+ 대단지({households:,}세대)")
        elif households >= 500:
            score += 15
            reasons.append(f"500세대+ 대단지({households:,}세대)")
        elif households >= 300:
            score += 8
            reasons.append(f"중형단지 {households:,}세대")

        # ② 할인율 & 안전마진 (최대 24점)
        if p.failed_count >= 2 or min_ratio <= 0.70:
            score += 18
            reasons.append(f"{p.failed_count}회 유찰({min_ratio_pct}%)")
        elif p.failed_count == 1 or min_ratio <= 0.82:
            score += 12
            reasons.append(f"{p.failed_count}회 유찰({min_ratio_pct}%)")
        elif mkt_verified and ref_mkt > p.min_bid_price:
            score += 8
            reasons.append("신건 시세이하")
        else:
            score += 5

        if mkt_verified:
            if margin_won >= 150_000_000:
                score += 6
            elif margin_won >= 80_000_000:
                score += 4
        else:
            if margin_won >= 200_000_000:
                score += 3
            elif margin_won >= 100_000_000:
                score += 2

        # ③ 권리·점유 안전성 (최대 16점)
        if not p.has_tenant and (p.occupant_type or "") == "소유자":
            score += 11
            reasons.append("임차표기無·권리깨끗")
        elif not p.has_tenant:
            score += 8
            reasons.append("임차표기無")
        else:
            score += 2
        score += 5
        if int(p.unpaid_mgmt_fee or 0) > 3_000_000:
            score -= 5

        # ④ 역세권 점수 (최대 18점)
        transit_score = 0
        if intel and intel.station_dist_m is not None:
            if intel.is_super_station_area:
                transit_score += 14
                reasons.append(f"초역세권({intel.station_name} {intel.station_dist_m}m)")
            elif intel.is_station_area:
                transit_score += 11
                reasons.append(f"역세권({intel.station_name} {intel.station_dist_m}m)")
            elif intel.is_near_station_area:
                transit_score += 6
                reasons.append(f"준역세권({intel.station_name})")
            else:
                transit_score += 1
            if intel.is_multi_line_station:
                transit_score += 2
            if intel.has_golden_line:
                transit_score += 2
        score += transit_score

        # ⑤ 학군 · 초품아 · 학원가 점수 (최대 18점)
        school_score = 0
        if intel:
            if intel.school_tier == "S":
                school_score += 7
                reasons.append(f"S학군({intel.school_tier_label})")
            elif intel.school_tier == "A":
                school_score += 5
                reasons.append(f"A학군({intel.school_tier_label})")
            elif intel.school_tier == "B":
                school_score += 3
            else:
                school_score += 1

            if intel.is_chopuma:
                school_score += 5
                reasons.append("초품아")
            elif intel.nearest_elem_dist_m is not None and intel.nearest_elem_dist_m <= 550:
                school_score += 3
            elif intel.nearest_elem_dist_m is not None and intel.nearest_elem_dist_m <= 800:
                school_score += 1

            if intel.academy_800m_count >= 100:
                school_score += 6
                reasons.append(f"대형학원가({intel.academy_800m_count}곳)")
            elif intel.academy_800m_count >= 50:
                school_score += 4
                reasons.append(f"학원가({intel.academy_800m_count}곳)")
            elif intel.academy_800m_count >= 20:
                school_score += 2
            elif intel.academy_800m_count >= 10:
                school_score += 1
        else:
            # LocationIntel 미전달 시에도 서울 핵심 자치구 기본 입지 보정 유지
            if any(gu in addr for gu in HONEY_SEOUL_CORE_DISTRICTS):
                school_score += 4
            elif addr.startswith("서울"):
                school_score += 2
        score += school_score

        # 평형·매력도·호재 보정 (총점 상한 100점)
        if area_m2 >= 66.116:
            score += 3
        elif area_m2 >= 59.0:
            score += 1
        if p.is_attractive or int(p.attractiveness_score or 0) >= 70:
            score += 3
        if (p.asil and p.asil.is_redev_zone) or (
            p.official_price and p.official_price.can_zero_gap_invest
        ):
            score += 2

        final_score = max(1, min(100, score))

        caution_parts: List[str] = []
        if p.has_tenant:
            caution_parts.append("임차인 대항력·배당요구 확인필요")
        if int(p.unpaid_mgmt_fee or 0) > 0:
            caution_parts.append(f"미납관리비 {p.unpaid_mgmt_fee // 10_000:,}만원")

        item = HoneyDealRankedItem(
            rank=0,
            prop=p,
            complex_name=_extract_honey_complex_name(p),
            honey_score=final_score,
            households=households,
            pyeong=pyeong,
            min_bid_ratio_pct=min_ratio_pct,
            reference_market_price=ref_mkt,
            safety_margin_won=margin_won,
            reasons=reasons[:5],
            caution_note=" · ".join(caution_parts),
            location_intel=intel,
            transit_score=transit_score,
            school_score=school_score,
        )
        sort_key = (
            -final_score,
            -households,
            -(transit_score + school_score),
            -margin_won,
            p.min_bid_price,
            p.auction_date or "9999-12-31",
        )
        scored_rows.append((sort_key, item))

    scored_rows.sort(key=lambda pair: pair[0])
    top_items: List[HoneyDealRankedItem] = []
    for idx, (_, item) in enumerate(scored_rows[:top_n], 1):
        item.rank = idx
        top_items.append(item)
    return top_items
