from typing import Any, Dict, List, Optional
from pydantic import BaseModel, Field, model_validator

from shared.config import settings

FILTER_STATUS_ACTIVE = "ACTIVE"
FILTER_STATUS_EXCLUDED_SHARE_SALE = "EXCLUDED_SHARE_SALE"

AREA_STATUS_VERIFIED = "VERIFIED"
AREA_STATUS_UNVERIFIED = "AREA_UNVERIFIED"
AREA_STATUS_SANITY_FAILED = "AREA_SANITY_CHECK_FAILED"

# Collector Job Types (DB Trigger Queue Contract)
JOB_TYPE_RESIDENTIAL_SYNC = "residential_sync"
JOB_TYPE_COUNTRY_HOUSE_SYNC = "country_house_sync"
JOB_TYPE_COUNTRY_HOUSE_ENRICH = "country_house_enrich"
JOB_TYPE_STATUS_SYNC = "status_sync"
JOB_TYPE_CASE_ENRICH = "case_enrich"
JOB_TYPE_FULL_REFRESH = "full_refresh"

JOB_STATUS_PENDING = "PENDING"
JOB_STATUS_RUNNING = "RUNNING"
JOB_STATUS_DONE = "DONE"
JOB_STATUS_FAILED = "FAILED"


class DiscoData(BaseModel):
    """① 디스코: 지도에서 실제 팔린 가격 (인근 매각/실거래 데이터)"""
    nearby_sold_price_avg: int = Field(..., description="지도 반경 내 유사 매물 실제 매각가 평균(원)")
    recent_sold_case: str = Field(..., description="최근 인근 실제 매각 사례 요약")
    price_per_pyeong: int = Field(..., description="인근 실거래 평당가(원)")
    distance_m: int = Field(default=120, description="기준 매물과의 거리(m)")
    matched_area_m2: Optional[float] = Field(default=None, description="매칭된 인근 사례 전용면적(㎡) — SSOT ±5㎡ 검증용")
    matched_property_type: str = Field(default="", description="매칭된 인근 사례 물건종류 (아파트/오피스텔 등)")
    source_url: str = Field(default_factory=lambda: settings.DISCO_BASE_URL, description="디스코 지도 참조 링크")


class MolitTransactionItem(BaseModel):
    """국토부 실거래 개별 거래 건"""
    contract_date: str
    building_name: str
    exclusive_area_m2: float
    floor: int
    deal_amount: int  # 원 단위
    property_type: str = Field(default="", description="실거래 물건종류 (아파트/오피스텔/연립다세대 등)")


class MolitJeonseItem(BaseModel):
    """국토부 전월세 실거래 개별 순수 전세 거래 건 (monthly_rent == 0)"""
    contract_date: str
    building_name: str
    exclusive_area_m2: float
    floor: int
    deposit_amount: int  # 원 단위 (전세 보증금)
    monthly_rent: int = 0
    contract_type: str = Field(default="", description="계약구분 (신규 / 갱신 등)")
    property_type: str = Field(default="", description="실거래 물건종류 (아파트/오피스텔/연립다세대)")


class MolitData(BaseModel):
    """② 국토부 실거래: 그 동네 매매 + 전월세 실거래 통째로 받기"""
    dong_name: str = Field(..., description="법정동 명칭")
    lawd_cd: str = Field(..., description="법정동 코드(5자리, 시군구 코드)")
    bjdong_cd: str = Field(default="", description="법정동 코드(10자리, 시도+시군구+법정동 전체 코드)")
    total_tx_count: int = Field(..., description="최근 수집된 동네 전체 거래 건수")
    similar_area_avg_price: int = Field(..., description="동일/유사 면적 실거래 평균가(원)")
    min_deal_price: int = Field(..., description="동네 유사 면적 최저 실거래가(원)")
    max_deal_price: int = Field(..., description="동네 유사 면적 최고 실거래가(원)")
    recent_trend: str = Field(..., description="동네 실거래 추세 (상승/보합/강보합 등)")
    transactions: List[MolitTransactionItem] = Field(default_factory=list, description="동네 실거래 표본 목록")
    # 1순위 공공데이터 확장: 국토부 전월세(순수 전세) 실거래가
    jeonse_tx_count: int = Field(default=0, description="국토부 순수 전세(월세=0) SSOT 일치 실거래 건수")
    jeonse_avg_deposit: int = Field(default=0, description="국토부 순수 전세 실거래 보증금 평균(원)")
    jeonse_min_deposit: int = Field(default=0, description="국토부 순수 전세 실거래 보증금 최저(원)")
    jeonse_max_deposit: int = Field(default=0, description="국토부 순수 전세 실거래 보증금 최고(원)")
    jeonse_new_contract_avg: int = Field(default=0, description="국토부 신규 전세 계약 평균 보증금(원, 갱신 제외)")
    jeonse_transactions: List[MolitJeonseItem] = Field(default_factory=list, description="국토부 순수 전세 실거래 표본 목록")
    candidate_total_count: int = Field(default=0, description="동네 전체 실거래 후보 건수 (면적·유형 필터 전)")
    candidate_area_min: Optional[float] = Field(default=None, description="동네 실거래 후보 최소 전용면적(㎡)")
    candidate_area_max: Optional[float] = Field(default=None, description="동네 실거래 후보 최대 전용면적(㎡)")
    candidate_area_distribution: List[str] = Field(default_factory=list, description="동네 실거래 후보 대표 면적 분포 요약")
    mismatch_diagnostic: str = Field(default="", description="실거래 매칭 0건 시 SSOT 기준면적 vs 동네 후보 면적 분포 진단 요약")
    source_url: str = Field(default_factory=lambda: settings.MOLIT_RT_BASE_URL, description="국토부 실거래가 공개시스템")


class AsilData(BaseModel):
    """③ 아실: 재개발 구역도 + 경매물건"""
    is_redev_zone: bool = Field(..., description="재개발/재건축/정비구역 포함 또는 인접 여부")
    redev_zone_name: str = Field(..., description="정비구역 명칭 (예: 신속통합기획 2차 후보지, 모아타운, 해당없음)")
    redev_stage: str = Field(..., description="진행 단계 (예: 구역지정, 조합설립인가, 사업시행인가, 해당없음)")
    asil_case_summary: str = Field(..., description="아실 경매물건 권리/입지 코멘트")
    source_url: str = Field(default_factory=lambda: settings.ASIL_BASE_URL, description="아실 참조 링크")


class BdsPlanetData(BaseModel):
    """④ 부동산플래닛 · 건축물대장 · K-apt: 건물 연식/노후도, 위반건축물, 단지 세대수/주차/관리비"""
    approval_date: str = Field(..., description="사용승인일 (YYYY-MM-DD)")
    built_year: int = Field(..., description="준공연도")
    building_age_years: int = Field(..., description="건물 연식 (2026년 기준 몇 년 됐는지)")
    total_floors: int = Field(..., description="건물 총 층수")
    household_count: int = Field(default=0, description="단지 총 세대수 (예: 9510, 미확인 시 0)")
    structure_type: str = Field(default="철근콘크리트조", description="주구조")
    age_condition_grade: str = Field(..., description="연식 상태 등급 (신축급/준신축/구축/노후-재개발기대)")
    # 1순위 공공데이터 확장: 국토부 건축물대장(위반건축물) + K-apt(관리비/주차/난방)
    building_registry_verified: bool = Field(default=False, description="국토부 건축물대장 OpenAPI 교차검증 완료 여부")
    is_violation_building: bool = Field(default=False, description="건축물대장 위반건축물 등재 여부 (대출/보증보험 불가 및 이행강제금 리스크)")
    violation_building_note: str = Field(default="", description="위반건축물 상세 감지 근거 및 주의 안내")
    kapt_code: str = Field(default="", description="K-apt 공동주택 단지 코드")
    kapt_verified: bool = Field(default=False, description="K-apt 공동주택관리정보시스템 공식 연동 여부")
    heating_type: str = Field(default="", description="K-apt 난방방식 (지역난방/개별난방/중앙난방 등)")
    total_parking_count: int = Field(default=0, description="K-apt/건축물대장 총 주차대수")
    parking_per_household: float = Field(default=0.0, description="세대당 주차대수")
    kapt_monthly_common_mgmt_fee: int = Field(default=0, description="K-apt 공식 월평균 공용관리비 추정/조회액(원)")
    source_url: str = Field(default_factory=lambda: settings.BDSPLANET_BASE_URL, description="부동산플래닛 링크")


class OfficialPriceData(BaseModel):
    """⑤ 공시가격알리미: 전세보증보험 한도 (공시가 × 126%, 10월 기준)"""
    official_price: int = Field(..., description="공동/개별주택 공시가격(원)")
    reference_year: int = Field(default=2026, description="공시 기준연도")
    rule_multiplier: float = Field(default=1.26, description="전세보증보험 산정 배수 (126%, 10월 기준)")
    jeonse_insurance_limit: int = Field(..., description="전세보증보험 가입 한도 (공시가 × 126%, 원)")
    can_zero_gap_invest: bool = Field(..., description="추천 입찰가가 전세보증보험 한도 이하인지 여부 (레버리지 용이성)")
    source_url: str = Field(default_factory=lambda: settings.REALTYPRICE_BASE_URL, description="공시가격알리미 링크")


class NaverLandData(BaseModel):
    """⑥ 네이버부동산: 현재 시장 매매/전세 호가 및 단지 물건종류 재검증"""
    complex_or_area_name: str = Field(..., description="단지명 또는 인근 구역명")
    asking_sale_min: int = Field(..., description="현재 네이버부동산 매매 최저 호가(원)")
    asking_sale_avg: int = Field(..., description="현재 네이버부동산 매매 평균 호가(원)")
    asking_jeonse_avg: int = Field(..., description="현재 네이버부동산 전세 평균 호가(원)")
    active_listing_count: int = Field(..., description="현재 등록된 매물 수")
    jeonse_listing_count: Optional[int] = Field(
        default=None,
        description="실제 수집된 전세 매물/실거래 표본 수 (0이면 전세 시세 미확인)",
    )
    jeonse_is_verified: Optional[bool] = Field(
        default=None,
        description="실제 전세 시세 표본 기반 확인 여부 (False이면 수동 조회 필요)",
    )
    matched_area_m2: Optional[float] = Field(
        default=None,
        description="네이버부동산 매칭 평형 전용면적(㎡) — SSOT ±5㎡ 검증용",
    )
    verified_property_type: str = Field(default="", description="네이버부동산·실거래 단지 대조를 통해 재검증된 물건종류 (아파트/오피스텔/다세대(빌라))")
    verification_source: str = Field(default="", description="물건종류 재검증 출처 및 판정 근거")
    source_url: str = Field(default_factory=lambda: settings.NAVER_LAND_BASE_URL, description="네이버부동산 링크")


class BidRecommendation(BaseModel):
    """낙찰 추적 데이터 기반 입찰가 추천 결과"""
    conservative_bid: int = Field(..., description="안정형(보수적) 추천 입찰가(원) - 낙찰확률 약 40~45%")
    conservative_win_prob: float = Field(..., description="안정형 예상 낙찰 확률(%)")

    optimal_bid: int = Field(..., description="적정 추천 입찰가(원) - 낙찰확률 약 70%, 수익/확률 최적 균형")
    optimal_win_prob: float = Field(..., description="적정 추천가 예상 낙찰 확률(%)")
    optimal_ratio_to_appraisal: float = Field(..., description="적정 추천가의 감정가 대비 낙찰가율(%)")
    optimal_ratio_to_market: float = Field(..., description="적정 추천가의 실거래 시세 대비 비율(%)")

    aggressive_bid: int = Field(..., description="공격형(필승) 추천 입찰가(원) - 낙찰확률 약 88%+")
    aggressive_win_prob: float = Field(..., description="공격형 예상 낙찰 확률(%)")

    estimated_market_value: int = Field(..., description="6대 사이트 교차 분석 기반 추정 시세(원)")
    assumed_unpaid_mgmt_fee: int = Field(..., description="인수 예상 미납관리비(공용부분 중심 차감액, 원)")
    estimated_eviction_and_tax: int = Field(..., description="소유자 명도협의금 및 취득세/부대비용 추정액(원)")
    expected_net_profit: int = Field(..., description="적정 입찰가 낙찰 시 모든 비용(미납관리비 포함) 차감 후 예상 안전마진(원)")
    similar_cases_count: int = Field(..., description="참조한 유사 조건 과거 낙찰 추적 사례 수")
    is_estimated_price: bool = Field(
        default=False,
        description="실거래/디스코 API 미연동 감정가 기준 추정치 기반 산출 여부",
    )
    rationale: List[str] = Field(default_factory=list, description="입찰가 산정 세부 근거")


class AuctionProperty(BaseModel):
    """경매 매물 통합 모델 (권리/점유/미납관리비 + 6대 사이트 데이터 + 낙찰추천)"""
    id: Optional[int] = None
    court_code: str = Field(default="000210", description="법원코드 (예: 서울중앙지방법원 000210)")
    case_no: str = Field(..., description="사건번호 (예: 2025타경104821)")
    item_no: int = Field(default=1, description="물건번호 (기본 1, 다중 물건 사건 시 1, 2, ...)")
    court_name: str = Field(..., description="관할법원")
    property_type: str = Field(..., description="물건종류 (아파트/오피스텔/다세대빌라/근린주택)")
    address: str = Field(..., description="소재지 주소")
    exclusive_area_m2: float = Field(..., description="전용면적(㎡) — 등기/건축물대장상 원 전용면적 기준")
    ssot_exclusive_area_m2: float = Field(
        default=0.0,
        description="대법원 경매 물건상세(현황조사서·등기부·건물내역) SSOT 전용면적(㎡) — 외부 매칭 덮어쓰기 금지",
    )
    original_exclusive_area_m2: float = Field(
        default=0.0,
        description="등기/건축물대장상 원 전용면적(㎡) — 지분매각 로그 저장 및 시세 매칭 보호용(매각 지분 면적 아님)",
    )
    land_share_m2: float = Field(default=0.0, description="대지권 면적(㎡)")

    appraisal_price: int = Field(..., description="감정가(원)")
    min_bid_price: int = Field(..., description="최저매각가격(원)")
    bid_deposit: int = Field(default=0, description="매수신청보증금(입찰보증금, 원)")
    failed_count: int = Field(..., description="유찰 횟수")
    auction_date: str = Field(..., description="매각기일 (YYYY-MM-DD)")
    status: str = Field(default="진행중", description="진행상태 (진행중 / 낙찰 / 유찰)")

    # 이상치 검증(Sanity Check) 플래그 및 경고
    area_verification_status: str = Field(
        default=AREA_STATUS_VERIFIED,
        description="전용면적 검증 상태 ('VERIFIED' / 'AREA_UNVERIFIED' / 'AREA_SANITY_CHECK_FAILED')",
    )
    area_verification_warning: str = Field(
        default="",
        description="전용면적 미검증 또는 평당가 이상치 경고 메시지 (P0 최우선 노출)",
    )
    land_share_unverified: bool = Field(
        default=False,
        description="대지권 면적 미확인(파싱 누락) 여부 — 임의 폴백 계산 금지",
    )
    sanity_check_passed: bool = Field(default=True, description="파싱 데이터 이상치 검증(Sanity Check) 통과 여부")
    sanity_warnings: List[str] = Field(default_factory=list, description="파싱 이상치 검증 경고 메시지 목록")
    is_estimated_price: bool = Field(
        default=False,
        description="시세/실거래 출처가 API 미연동·추정치·감정가기준추정 기반인지 여부",
    )
    market_price_status: str = Field(
        default="검증 완료",
        description="시세 검증 상태 ('검증 완료' / '시세 미검증')",
    )
    estimated_price_reasons: List[str] = Field(
        default_factory=list,
        description="추정치 시세 판정 근거 목록",
    )
    area_matching_warnings: List[str] = Field(
        default_factory=list,
        description="외부 시세/단지 매칭 시 SSOT 전용면적(±5㎡) 또는 혼합단지 물건종류 불일치로 폐기된 로그",
    )
    failed_count_warning: str = Field(
        default="",
        description="유찰 횟수 교차 검증 불일치 경고 또는 보정 내역",
    )

    @property
    def case_with_item_label(self) -> str:
        return f"{self.case_no} (물건번호 {self.item_no})"

    # 핵심 필터 조건 1: 임차인 유무 & 소유자 거주 여부
    has_tenant: bool = Field(..., description="임차인 존재 여부 (False여야 매력 물건)")
    occupant_type: str = Field(..., description="점유자 유형 ('소유자', '임차인', '공실')")
    occupancy_detail: str = Field(..., description="현황조사서 점유관계 요약")

    # 핵심 필터 조건 2: 권리상 하자 여부 및 지분매각(공유지분 경매) 여부
    has_rights_defect: bool = Field(..., description="권리상 인수 하자 존재 여부 (False여야 매력 물건)")
    base_right_info: str = Field(..., description="말소기준권리 및 소멸/인수 내역")
    assumed_rights_amount: int = Field(default=0, description="인수해야 할 권리 금액(원)")
    is_share_auction: bool = Field(
        default=False,
        description="지분매각(공유지분 경매) 여부 (is_share_sale과 자동 동기화) — True일 경우 원천 제외(EXCLUDED_SHARE_SALE)",
    )
    is_share_sale: bool = Field(
        default=False,
        description="지분매각(공유지분) 원천 제외 플래그 — True일 경우 점수 계산·추천 리스트·대출/126% 시뮬레이션 즉시 차단",
    )
    filter_status: str = Field(
        default=FILTER_STATUS_ACTIVE,
        description="필터 판정 상태 ('ACTIVE' / 'EXCLUDED_SHARE_SALE')",
    )
    share_ratio_note: str = Field(
        default="",
        description="지분매각 감지 근거 및 지분 비율 안내 (예: '지분 경매(1/2 지분) 감지 — 공유자 우선매수신고권 및 대출 불가 주의')",
    )
    share_sale_reason: str = Field(
        default="",
        description="지분매각 원천 제외 사유 (디버깅·로그 확인용)",
    )
    share_sale_snippet: str = Field(
        default="",
        description="지분매각 감지에 사용된 원본 텍스트 스니펫 (디버깅·로그 확인용)",
    )

    # 핵심 필터 조건 3: 미납 관리비
    unpaid_mgmt_fee: int = Field(default=0, description="확인/탐문된 총 미납 관리비(원)")
    unpaid_mgmt_months: int = Field(default=0, description="미납 개월 수")
    unpaid_mgmt_note: str = Field(default="", description="미납 관리비 상세 내역 및 공용관리비 인수 안내")

    # 6대 사이트 교차 분석 데이터
    disco: DiscoData
    molit: MolitData
    asil: AsilData
    bdsplanet: BdsPlanetData
    official_price: OfficialPriceData
    naver_land: NaverLandData

    # 매력도 판정 및 추천 입찰가
    is_attractive: bool = Field(default=False, description="사용자 핵심 조건(임차인無+소유자거주+권리하자無+관리비적정) 충족 여부")
    rejection_reasons: List[str] = Field(default_factory=list, description="조건 미충족 시 사유 목록")
    attractiveness_score: int = Field(default=0, description="매력도 종합 점수 (0~100)")
    recommendation: Optional[BidRecommendation] = None

    # 실제 낙찰 결과 추적 (낙찰 완료 시 기록)
    winning_bid_price: Optional[int] = Field(default=None, description="실제 낙찰가(원)")
    winning_bid_ratio: Optional[float] = Field(default=None, description="실제 낙찰가율(감정가 대비 %)")
    bidders_count: Optional[int] = Field(default=None, description="실제 응찰자 수")

    @model_validator(mode="after")
    def _sync_share_sale_and_original_area(self) -> "AuctionProperty":
        if self.is_share_sale or self.is_share_auction:
            self.is_share_sale = True
            self.is_share_auction = True
            if self.filter_status == FILTER_STATUS_ACTIVE:
                self.filter_status = FILTER_STATUS_EXCLUDED_SHARE_SALE
        if self.ssot_exclusive_area_m2 > 0:
            self.exclusive_area_m2 = self.ssot_exclusive_area_m2
            if self.original_exclusive_area_m2 <= 0:
                self.original_exclusive_area_m2 = self.ssot_exclusive_area_m2
        elif self.original_exclusive_area_m2 <= 0 and self.exclusive_area_m2 > 0:
            self.original_exclusive_area_m2 = self.exclusive_area_m2
            self.ssot_exclusive_area_m2 = self.exclusive_area_m2
        elif self.ssot_exclusive_area_m2 <= 0 and self.exclusive_area_m2 > 0:
            self.ssot_exclusive_area_m2 = self.original_exclusive_area_m2 or self.exclusive_area_m2
        return self


class WinningBidRecord(BaseModel):
    """과거 및 실시간 추적된 낙찰 결과 히스토리 (입찰가 추천 학습/통계 및 백테스팅 시뮬레이션용)"""
    id: Optional[int] = None
    court_code: str = Field(default="000210", description="법원코드")
    case_no: str
    item_no: int = Field(default=1, description="물건번호")
    court_name: str
    property_type: str
    region_name: str
    exclusive_area_m2: float
    building_age_years: int
    is_redev_zone: bool
    has_tenant: bool
    occupant_type: str
    has_rights_defect: bool
    unpaid_mgmt_fee: int
    failed_count: int
    appraisal_price: int
    min_bid_price: int
    market_value_at_bid: int
    official_price: int
    winning_bid_price: int
    second_bid_price: int = Field(default=0, description="차순위(2등) 입찰가(원)")
    winning_bid_ratio_appraisal: float  # 감정가 대비 낙찰가율(%)
    winning_bid_ratio_market: float     # 실거래 시세 대비 낙찰가율(%)
    bidders_count: int
    sold_date: str

    # 과거 데이터 기준 AI 제시(추천) 입찰가 및 수익·2등 격차 시뮬레이션 결과
    suggested_conservative_bid: int = Field(default=0, description="당시 기준 제시 보수적 입찰가(원)")
    suggested_optimal_bid: int = Field(default=0, description="당시 기준 제시 적정 입찰가(원)")
    suggested_aggressive_bid: int = Field(default=0, description="당시 기준 제시 공격형 입찰가(원)")
    suggested_optimal_ratio_appraisal: float = Field(default=0.0, description="제시 적정가의 감정가 대비 비율(%)")
    suggested_optimal_ratio_market: float = Field(default=0.0, description="제시 적정가의 시세 대비 비율(%)")

    assumed_unpaid_mgmt_fee: int = Field(default=0, description="공용부분 인수 미납관리비 추산액(원)")
    estimated_eviction_and_tax: int = Field(default=0, description="명도비 및 취득세 등 부대비용 추산액(원)")

    suggested_optimal_net_profit: int = Field(default=0, description="제시 적정가로 낙찰되었다면 얻었을 순수익/이득(원)")
    suggested_conservative_net_profit: int = Field(default=0, description="제시 보수적 입찰가로 낙찰 시 순수익/이득(원)")
    suggested_aggressive_net_profit: int = Field(default=0, description="제시 공격형 입찰가로 낙찰 시 순수익/이득(원)")
    actual_winner_net_profit: int = Field(default=0, description="실제 1등 낙찰자의 순수익/이득(원)")
    profit_diff_vs_actual: int = Field(default=0, description="제시 적정가 낙찰 시 실제 1등 대비 추가 이득 차액(원)")

    gap_1st_to_2nd_price: int = Field(default=0, description="실제 1등 낙찰가와 2등 입찰가의 차액(원)")
    gap_1st_to_2nd_ratio: float = Field(default=0.0, description="1등과 2등의 감정가 대비 격차(%p)")
    gap_suggested_to_1st: int = Field(default=0, description="제시 적정가와 실제 1등 낙찰가의 차이(원, 제시가 - 1등가)")
    gap_suggested_to_2nd: int = Field(default=0, description="제시 적정가와 실제 2등 입찰가의 차이(원, 제시가 - 2등가)")

    would_win_with_optimal: bool = Field(default=False, description="제시 적정가로 실제 1등 낙찰 가능했는지 여부")
    would_beat_2nd_with_optimal: bool = Field(default=False, description="제시 적정가로 실제 2등(차순위)을 이겼는지 여부")
    would_win_with_aggressive: bool = Field(default=False, description="제시 공격형 입찰가로 실제 1등 낙찰 가능했는지 여부")
    simulation_badge: str = Field(default="", description="과거 입찰 시뮬레이션 핵심 배지")
    simulation_verdict: str = Field(default="", description="과거 입찰 시뮬레이션 상세 분석 코멘트")


class CaseSearchHistoryRecord(BaseModel):
    """사건번호 검색 히스토리 및 이후 경매 진행·유찰·낙찰 상황 추적 레코드"""
    court_code: str = Field(default="000210", description="관할법원 코드")
    case_no: str = Field(..., description="사건번호 (예: 2025타경2577)")
    item_no: int = Field(default=1, description="물건번호")
    court_name: str = Field(default="", description="관할법원 명칭")
    address: str = Field(default="", description="소재지 주소")
    property_type: str = Field(default="아파트", description="물건종류")
    exclusive_area_m2: float = Field(default=0.0, description="전용면적(㎡)")

    # 최초 검색 시점 스냅샷 및 당시 AI 추천 입찰가
    appraisal_price: int = Field(default=0, description="감정평가액(원)")
    initial_min_bid_price: int = Field(default=0, description="최초 검색 당시 최저매각가(원)")
    initial_failed_count: int = Field(default=0, description="최초 검색 당시 유찰횟수")
    initial_auction_date: str = Field(default="", description="최초 검색 당시 매각기일")
    suggested_conservative_bid: int = Field(default=0, description="검색 당시 AI 추천 보수적 입찰가(원)")
    suggested_optimal_bid: int = Field(default=0, description="검색 당시 AI 추천 적정 입찰가(원)")
    suggested_aggressive_bid: int = Field(default=0, description="검색 당시 AI 추천 공격형 입찰가(원)")
    estimated_market_value: int = Field(default=0, description="추정 실거래 시세(원)")

    # 이후 추적·업데이트된 최신 진행 및 낙찰 현황
    current_status: str = Field(default="진행중", description="현재 상태 (진행중 / 유찰(차기진행) / 낙찰 / 기일변경 / 기일경과)")
    current_min_bid_price: int = Field(default=0, description="현재 최저매각가(원)")
    current_failed_count: int = Field(default=0, description="현재 유찰횟수")
    current_auction_date: str = Field(default="", description="현재(또는 최근) 매각기일")
    last_failed_date: Optional[str] = Field(default=None, description="최근 유찰일자 (YYYY-MM-DD)")
    newly_failed_in_last_sync: bool = Field(default=False, description="최근 동기화/주간 체크에서 새롭게 유찰(또는 추가 유찰) 감지 여부")
    last_notified_failed_count: int = Field(default=0, description="텔레그램 유찰 알림이 마지막으로 발송된 시점의 유찰횟수")

    # 낙찰(매각) 완료 시 실제 결과 및 AI 추천가 대비 성적표
    winning_bid_price: Optional[int] = Field(default=None, description="실제 1등 낙찰가(원)")
    second_bid_price: Optional[int] = Field(default=None, description="실제 2등 차순위 입찰가(원)")
    winning_bid_ratio_appraisal: Optional[float] = Field(default=None, description="감정가 대비 낙찰가율(%)")
    winning_bid_ratio_market: Optional[float] = Field(default=None, description="시세 대비 낙찰가율(%)")
    bidders_count: Optional[int] = Field(default=None, description="응찰자 수")
    sold_date: Optional[str] = Field(default=None, description="매각(낙찰) 일자")

    would_win_with_optimal: Optional[bool] = Field(default=None, description="당시 추천 적정가로 1등 낙찰 가능 여부")
    would_beat_2nd_with_optimal: Optional[bool] = Field(default=None, description="당시 추천 적정가로 2등 제침 여부")
    gap_optimal_vs_winning: Optional[int] = Field(default=None, description="추천 적정가 - 실제 1등 낙찰가 차액(원)")
    outcome_note: str = Field(default="", description="이후 진행/유찰/낙찰 상황 업데이트 요약 노트")

    # 검색 이력 메타데이터
    search_count: int = Field(default=1, description="누적 검색/조회 횟수")
    search_source: str = Field(default="web", description="최근 검색 경로 (web / telegram / api / migrated)")
    first_searched_at: str = Field(default="", description="최초 검색 일시")
    last_searched_at: str = Field(default="", description="최근 검색 일시")
    last_status_synced_at: str = Field(default="", description="최근 낙찰/진행현황 동기화 일시")


class ScreeningResult(BaseModel):
    """안전 경매 매물 스크리닝(SafePropertyScreener) 판정 결과"""
    is_safe: bool = Field(..., description="안전 매물 필터링 조건 전체 통과 여부")
    status: str = Field(
        default="PASSED",
        description="스크리닝 판정 상태 ('PASSED' / 'REJECTED' / 'EXCLUDED_SHARE_SALE')",
    )
    is_share_sale: bool = Field(default=False, description="지분매각 원천 제외 여부")
    share_sale_snippet: str = Field(default="", description="지분매각 감지 원본 텍스트 스니펫")
    safety_score: int = Field(default=0, description="안전 점수 (0~100)")
    summary_tags: List[str] = Field(
        default_factory=list,
        description="필터 통과 근거 요약 태그 (예: ['1회유찰', '시세대비-20%', '선순위임차인없음', '소유자점유'])",
    )
    rejection_reasons: List[str] = Field(
        default_factory=list,
        description="필터 미통과 시 상세 제외 사유 목록",
    )
    min_bid_to_appraisal_ratio: float = Field(
        default=1.0,
        description="감정가 대비 최저매각가격 비율 (예: 0.80)",
    )
    market_discount_ratio: Optional[float] = Field(
        default=None,
        description="시세(최근 실거래가 또는 KB시세 하한가) 대비 최저가 할인율 (예: 0.20 -> 20% 저렴)",
    )
    reference_market_price: Optional[int] = Field(
        default=None,
        description="비교 기준 시세(최근 실거래가 또는 KB시세 하한가, 원)",
    )


class WatchlistPoolItem(BaseModel):
    """관심 매물 풀(Watchlist Pool) 적재 레코드 (복합 키: case_no + item_no)"""
    case_no: str = Field(..., description="사건번호 (예: 2026타경104821)")
    item_no: int = Field(default=1, description="물건번호 (기본 1)")
    court_code: str = Field(default="000210", description="법원코드")
    court_name: str = Field(default="", description="관할법원")
    complex_name: str = Field(default="", description="단지명")
    address: str = Field(default="", description="소재지 주소")
    property_type: str = Field(default="아파트", description="물건 유형 (아파트/주상복합)")
    exclusive_area_m2: float = Field(default=0.0, description="전용면적(㎡)")
    appraisal_price: int = Field(default=0, description="감정가(원)")
    min_bid_price: int = Field(default=0, description="최저매각가격(원)")
    reference_market_price: int = Field(default=0, description="기준 시세(실거래가/KB하한가, 원)")
    failed_count: int = Field(default=0, description="유찰 횟수")
    auction_date: str = Field(default="", description="매각기일 (YYYY-MM-DD)")
    auction_status: str = Field(default="진행중", description="법원 경매 진행상태 (진행중/낙찰/취하/변경 등)")
    status: str = Field(
        default="NEW",
        description="관심 풀 상태 ('NEW': 신규 발굴, 'WATCHING': 관심 확정, 'CLOSED': 매각/취하/변경 종료)",
    )
    safety_score: int = Field(default=0, description="안전 점수 (0~100)")
    summary_tags: List[str] = Field(default_factory=list, description="안전 매물 요약 태그 리스트")
    created_at: str = Field(default="", description="최초 풀 적재 일시")
    updated_at: str = Field(default="", description="최근 상태 갱신 일시")


def compute_country_house_age_info(
    built_year: Optional[int],
    reference_year: int = 2026,
) -> tuple[Optional[int], str]:
    """전원주택/단독주택 준공(또는 추정)연도로부터 경과연수와 노후도 등급을 계산합니다."""
    if not built_year or built_year < 1900 or built_year > reference_year + 2:
        return None, "연식미확인"
    age = max(0, reference_year - built_year)
    if age <= 5:
        return age, f"신축급 ({age}년차)"
    if age <= 10:
        return age, f"준신축 ({age}년차)"
    if age <= 15:
        return age, f"양호 ({age}년차)"
    if age <= 25:
        return age, f"구축 ({age}년차)"
    return age, f"노후 ({age}년차)"


class CountryHouseAuction(BaseModel):
    """서울·경기 전원주택/단독주택 경매 전용 모델 (텔레그램 자동전송 제외, 웹 지도/로드뷰 전용)"""
    court_code: str = Field(..., description="법원코드 (예: B000214)")
    court_name: str = Field(default="", description="관할법원명")
    dept_name: str = Field(default="", description="담당계 (예: 경매8계)")
    sa_no: str = Field(default="", description="법원 내부 사건번호 (예: 20250130001705)")
    case_no: str = Field(..., description="표시 사건번호 (예: 2025타경1705)")
    item_no: int = Field(default=1, description="물건번호")

    # 분류 및 소재지
    usage_name: str = Field(default="단독주택", description="법원 원천 용도명")
    house_category: str = Field(
        default="단독주택",
        description="세부 분류 (전원주택 / 타운하우스 / 단독주택 / 농가·기타주택)",
    )
    sido: str = Field(default="", description="시도 (서울특별시 / 경기도)")
    sigungu: str = Field(default="", description="시군구 (예: 양평군, 용인시, 종로구)")
    dong_myeon: str = Field(default="", description="읍면동")
    jibun_address: str = Field(..., description="지번 주소")
    road_address: str = Field(default="", description="도로명 주소")

    # 가격 및 일정
    appraisal_price: int = Field(default=0, description="감정가(원)")
    min_bid_price: int = Field(default=0, description="최저매각가격(원)")
    failed_count: int = Field(default=0, description="유찰 횟수")
    auction_date: str = Field(default="", description="매각기일 (YYYY-MM-DD)")
    status: str = Field(default="진행중", description="진행상태 (진행중 / 낙찰 / 종료 등)")

    # 면적 (㎡ / 평)
    building_area_m2: float = Field(default=0.0, description="건물 연면적 합계(㎡)")
    land_area_m2: float = Field(default=0.0, description="전체 토지 면적 합계(㎡)")
    residential_land_m2: float = Field(default=0.0, description="대지(주택부지) 면적(㎡)")
    land_breakdown: str = Field(default="", description="지목별 토지 내역 (예: 대 327㎡, 전 120㎡)")
    building_detail_raw: str = Field(default="", description="건물 층별 원문 내역")

    # 노후도 및 건물 스펙
    structure_type: str = Field(default="", description="주구조 (철근콘크리트조, 목조, 경량철골조, 벽돌조 등)")
    roof_type: str = Field(default="", description="지붕 형태 (경사지붕, 평슬래브, 징크, 기와 등)")
    floors_info: str = Field(default="", description="층수 정보 (예: 지상 2층 / 지하 1층)")
    built_year: Optional[int] = Field(default=None, description="준공(또는 등기)연도")
    approval_date: Optional[str] = Field(default=None, description="사용승인일 (YYYY-MM-DD)")
    built_year_source: str = Field(
        default="미확인",
        description="연식 출처 (사용승인일 / 등기연도(추정) / 수동입력 / 미확인)",
    )
    building_age_years: Optional[int] = Field(default=None, description="건물 경과 연수")
    age_grade: str = Field(default="연식미확인", description="노후도 등급")

    # 권리·특이사항
    is_share_auction: bool = Field(default=False, description="지분매각 여부 (is_share_sale과 자동 동기화)")
    is_share_sale: bool = Field(default=False, description="지분매각 원천 제외 플래그")
    filter_status: str = Field(default=FILTER_STATUS_ACTIVE, description="필터 판정 상태 ('ACTIVE' / 'EXCLUDED_SHARE_SALE')")
    share_sale_reason: str = Field(default="", description="지분매각 제외 사유")
    share_sale_snippet: str = Field(default="", description="지분매각 감지 원본 텍스트 스니펫")
    is_bulk_sale: bool = Field(default=False, description="일괄매각 여부")
    has_unlisted_building: bool = Field(default=False, description="제시외 건물 포함 여부")
    remarks: str = Field(default="", description="물건 비고")
    base_right_info: str = Field(default="", description="말소기준권리 요약")
    assumed_rights_note: str = Field(default="", description="매수인 인수 권리/특이사항")
    location_summary: str = Field(default="", description="감정평가요항표 위치 및 주위환경")
    building_summary: str = Field(default="", description="감정평가요항표 건물 구조/마감/창호")
    zoning: str = Field(default="", description="용도지역/지구")

    # 좌표 (카카오맵 지오코딩 캐시 및 법원 원천 좌표)
    lat: Optional[float] = Field(default=None, description="WGS84 위도")
    lng: Optional[float] = Field(default=None, description="WGS84 경도")
    raw_x: Optional[str] = Field(default=None, description="법원경매 원천 X좌표")
    raw_y: Optional[str] = Field(default=None, description="법원경매 원천 Y좌표")

    # 썸네일 및 메타
    thumbnail_file: str = Field(default="", description="저장된 대표 외관 썸네일 파일명")
    detail_fetched: bool = Field(default=False, description="법원경매 상세정보 조회 완료 여부")
    user_memo: str = Field(default="", description="사용자 개인 메모")
    created_at: str = Field(default="", description="최초 수집 일시")
    updated_at: str = Field(default="", description="최근 갱신 일시")

    @property
    def building_pyeong(self) -> float:
        return round(self.building_area_m2 / 3.3058, 1) if self.building_area_m2 > 0 else 0.0

    @property
    def land_pyeong(self) -> float:
        return round(self.land_area_m2 / 3.3058, 1) if self.land_area_m2 > 0 else 0.0

    @property
    def residential_land_pyeong(self) -> float:
        return round(self.residential_land_m2 / 3.3058, 1) if self.residential_land_m2 > 0 else 0.0

    @property
    def min_bid_ratio_pct(self) -> float:
        if self.appraisal_price <= 0:
            return 0.0
        return round((self.min_bid_price / self.appraisal_price) * 100.0, 1)

    @model_validator(mode="after")
    def _sync_country_house_share_sale(self) -> "CountryHouseAuction":
        if self.is_share_sale or self.is_share_auction:
            self.is_share_sale = True
            self.is_share_auction = True
            if self.filter_status == FILTER_STATUS_ACTIVE:
                self.filter_status = FILTER_STATUS_EXCLUDED_SHARE_SALE
        return self


class CollectorJob(BaseModel):
    """수집기 워커 DB 트리거 큐 레코드 (`collector_jobs`)"""
    id: int
    job_type: str = Field(..., description="작업 유형 (residential_sync / country_house_sync / country_house_enrich / status_sync / case_enrich / full_refresh)")
    dedupe_key: str = Field(default="", description="중복 실행 방지 키")
    payload: Dict[str, Any] = Field(default_factory=dict, description="요청 파라미터")
    status: str = Field(default=JOB_STATUS_PENDING, description="PENDING / RUNNING / DONE / FAILED")
    progress_message: str = Field(default="", description="진행 상태 문구")
    result: Dict[str, Any] = Field(default_factory=dict, description="완료 결과 요약")
    error_message: str = Field(default="", description="실패 시 에러 메시지")
    requested_by: str = Field(default="web", description="요청 주체 (web / telegram / scheduler / cli)")
    worker_id: str = Field(default="", description="처리한 워커 ID")
    created_at: str = Field(default="")
    started_at: Optional[str] = Field(default=None)
    finished_at: Optional[str] = Field(default=None)
    updated_at: str = Field(default="")


class CollectorRun(BaseModel):
    """수집기 실행 이력 레코드 (`collector_runs`)"""
    id: int
    job_type: str
    trigger_source: str = Field(default="schedule", description="schedule / trigger / cli")
    status: str = Field(default="RUNNING", description="RUNNING / DONE / FAILED")
    scanned_count: int = Field(default=0)
    inserted_count: int = Field(default=0)
    updated_count: int = Field(default=0)
    excluded_count: int = Field(default=0)
    message: str = Field(default="")
    details: Dict[str, Any] = Field(default_factory=dict)
    started_at: str = Field(default="")
    finished_at: Optional[str] = Field(default=None)


class CollectorHeartbeat(BaseModel):
    """수집기 워커 생존 상태 레코드 (`collector_heartbeat`)"""
    worker_id: str
    status: str = Field(default="IDLE", description="IDLE / RUNNING / STOPPED")
    current_job_id: Optional[int] = Field(default=None)
    current_job_type: Optional[str] = Field(default=None)
    last_heartbeat_at: str = Field(default="")
    started_at: str = Field(default="")
    meta: Dict[str, Any] = Field(default_factory=dict)
