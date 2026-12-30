import os
from pathlib import Path
from dotenv import load_dotenv

# Load ~/.env first, then project .env if present
HOME_ENV_PATH = Path.home() / ".env"
PROJECT_ROOT = Path(__file__).resolve().parent.parent
LOCAL_ENV_PATH = PROJECT_ROOT / ".env"

if HOME_ENV_PATH.exists():
    load_dotenv(HOME_ENV_PATH, override=False)
if LOCAL_ENV_PATH.exists():
    load_dotenv(LOCAL_ENV_PATH, override=True)


class Settings:
    PROJECT_NAME: str = "AuctionRadar (경매 매력물건 발굴 & 입찰가 추천 서버)"
    VERSION: str = "2.0.0"
    DB_PATH: Path = PROJECT_ROOT / "data" / "auction_radar.db"

    # Docker MySQL Configuration
    MYSQL_HOST: str = os.getenv("MYSQL_HOST", "127.0.0.1").strip()
    MYSQL_PORT: int = int(os.getenv("MYSQL_PORT", "3306"))
    MYSQL_USER: str = os.getenv("MYSQL_USER", "").strip()
    MYSQL_PASSWORD: str = os.getenv("MYSQL_PASSWORD", "").strip()
    MYSQL_DATABASE: str = os.getenv("MYSQL_DATABASE", "auction_radar").strip()

    # Telegram Configuration from ~/.env
    TELEGRAM_USER_ID: str = os.getenv("TELEGRAM_USER_ID", "").strip()
    TELEGRAM_BOT_1: str = os.getenv("TELEGRAM_BOT_1", "").strip().replace(" ", "")
    TELEGRAM_BOT_2: str = os.getenv("TELEGRAM_BOT_2", "").strip().replace(" ", "")
    TELEGRAM_BOT_3: str = os.getenv("TELEGRAM_BOT_3", "").strip().replace(" ", "")

    # Optional Open API Keys
    GEMINI_API_KEY: str = os.getenv("GEMINI_API_KEY", "").strip()
    MOLIT_API_KEY: str = os.getenv("MOLIT_API_KEY", "").strip()
    # 공공데이터포털 별도 키가 필요한 경우 개별 지정 가능 (미지정 시 MOLIT_API_KEY 공용 사용)
    BUILDING_REGISTRY_API_KEY: str = os.getenv("BUILDING_REGISTRY_API_KEY", "").strip()
    KAPT_API_KEY: str = os.getenv("KAPT_API_KEY", "").strip()
    KAKAO_JS_KEY: str = os.getenv("KAKAO_JS_KEY", "").strip()
    KAKAO_REST_API_KEY: str = os.getenv("KAKAO_REST_API_KEY", "").strip()

    # 전원주택 경매 썸네일 저장 경로
    COUNTRY_HOUSE_THUMBS_DIR: Path = PROJECT_ROOT / "data" / "country_house_thumbs"

    # Core Auction Policy Constants
    # ⑤ 공시가격알리미 - 전세보증보험 한도 (공시가 × 126%, 10월 기준)
    JEONSE_INSURANCE_RATIO: float = 1.26

    # 미납 관리비: 통상 공용관리비 3년치 인수 리스크 비중 (전체 미납액 중 공용부분 비율 약 75% 가정)
    COMMON_MGMT_FEE_ASSUMPTION_RATIO: float = 0.75
    # 매력 매물 필터링 시 허용 가능한 최대 미납관리비 한도 (감정가의 3% 또는 1,000만원 이하)
    MAX_ACCEPTABLE_UNPAID_MGMT_FEE: int = 10_000_000

    # 안전 경매 매물 스크리닝(SafePropertyScreener) 및 관심 풀(Watchlist Pool) 임계값 상수
    SAFE_ALLOWED_PROPERTY_TYPES: tuple[str, ...] = ("아파트", "주상복합", "주상복합아파트")
    SAFE_EXCLUDED_PROPERTY_TYPES: tuple[str, ...] = (
        "오피스텔",
        "빌라",
        "다세대",
        "연립",
        "토지",
        "대지",
        "임야",
        "상가",
        "근린",
        "숙박",
        "레지던스",
        "단독",
        "다가구",
    )
    SAFE_TARGET_CITY: str = "서울"
    # 빈 튜플이면 서울특별시 전역 허용, 특정 구 지정 시 해당 구만 필터링 (예: ("광진구", "강동구", "강남구"))
    SAFE_TARGET_DISTRICTS: tuple[str, ...] = ()
    SAFE_MIN_FAILED_COUNT: int = 1
    SAFE_MAX_MIN_BID_TO_APPRAISAL_RATIO: float = 0.80
    SAFE_MIN_MARKET_DISCOUNT_RATIO: float = 0.15
    SAFE_SPECIAL_RIGHT_KEYWORDS: tuple[str, ...] = (
        "유치권",
        "법정지상권",
        "분묘기지권",
        "선순위 가처분",
        "선순위가처분",
        "선순위 가등기",
        "선순위가등기",
        "지분매각",
        "지분경매",
        "재매각",
    )

    # 500세대 이상 중·대단지 아파트 경매 전용 알림 임계값
    LARGE_APT_MIN_HOUSEHOLDS: int = int(os.getenv("LARGE_APT_MIN_HOUSEHOLDS", "500"))

    # 정기리포트 꿀매물 TOP 10 선정 기본 조건 (서울 · 대단지 선호 · 최저가 12억 이하 · 공급 20평대↑)
    HONEY_TOP10_LIMIT: int = int(os.getenv("HONEY_TOP10_LIMIT", "10"))
    HONEY_TOP10_MAX_MIN_BID: int = int(os.getenv("HONEY_TOP10_MAX_MIN_BID", "1200000000"))
    HONEY_TOP10_MIN_AREA_M2: float = float(os.getenv("HONEY_TOP10_MIN_AREA_M2", "49.0"))
    HONEY_TOP10_PREFERRED_CITY: str = os.getenv("HONEY_TOP10_PREFERRED_CITY", "서울").strip()

    # Collector Worker & DB Trigger Queue Configuration
    COLLECTOR_POLL_INTERVAL_SEC: float = float(os.getenv("COLLECTOR_POLL_INTERVAL_SEC", "2.0"))
    COLLECTOR_HEARTBEAT_INTERVAL_SEC: float = float(os.getenv("COLLECTOR_HEARTBEAT_INTERVAL_SEC", "15.0"))
    COLLECTOR_TRIGGER_WAIT_TIMEOUT_SEC: float = float(os.getenv("COLLECTOR_TRIGGER_WAIT_TIMEOUT_SEC", "12.0"))
    COLLECTOR_STALE_JOB_MINUTES: int = int(os.getenv("COLLECTOR_STALE_JOB_MINUTES", "45"))
    COLLECTOR_WORKER_STALE_SEC: int = int(os.getenv("COLLECTOR_WORKER_STALE_SEC", "60"))

    # Server Port & Public Dashboard URL
    HOST: str = os.getenv("HOST", "0.0.0.0")
    PORT: int = int(os.getenv("PORT", "8080"))
    DASHBOARD_BASE_URL: str = os.getenv("DASHBOARD_BASE_URL", "").strip().rstrip("/")

    # External Target & Reference Base URLs (loaded from ~/.env or project .env)
    COURTAUCTION_BASE_URL: str = os.getenv("COURTAUCTION_BASE_URL", "").strip().rstrip("/")
    DISCO_BASE_URL: str = os.getenv("DISCO_BASE_URL", "").strip().rstrip("/")
    MOLIT_RT_BASE_URL: str = os.getenv("MOLIT_RT_BASE_URL", "").strip().rstrip("/")
    MOLIT_END_POINT: str = os.getenv("MOLIT_END_POINT", "").strip().rstrip("/")
    MOLIT_API_BASE_URL: str = (
        os.getenv("MOLIT_API_BASE_URL", "").strip().rstrip("/")
        or (
            os.getenv("MOLIT_END_POINT", "").strip().rstrip("/").rsplit("/RTMSDataSvc", 1)[0]
            if "/RTMSDataSvc" in os.getenv("MOLIT_END_POINT", "")
            else os.getenv("MOLIT_END_POINT", "").strip().rstrip("/")
        )
    )
    ASIL_BASE_URL: str = os.getenv("ASIL_BASE_URL", "").strip().rstrip("/")
    BDSPLANET_BASE_URL: str = os.getenv("BDSPLANET_BASE_URL", "").strip().rstrip("/")
    REALTYPRICE_BASE_URL: str = os.getenv("REALTYPRICE_BASE_URL", "").strip().rstrip("/")
    NAVER_LAND_BASE_URL: str = os.getenv("NAVER_LAND_BASE_URL", "").strip().rstrip("/")
    NAVER_LAND_MOBILE_BASE_URL: str = os.getenv("NAVER_LAND_MOBILE_BASE_URL", "").strip().rstrip("/")
    NAVER_SEARCH_BASE_URL: str = os.getenv("NAVER_SEARCH_BASE_URL", "").strip().rstrip("/")

    @property
    def active_telegram_token(self) -> str:
        """Return TELEGRAM_BOT_2 as primary token from ~/.env."""
        load_dotenv(HOME_ENV_PATH, override=True)
        bot2 = os.getenv("TELEGRAM_BOT_2", "").strip().replace(" ", "")
        if bot2 and ":" in bot2:
            return bot2
        for token in (self.TELEGRAM_BOT_1, self.TELEGRAM_BOT_3):
            if token and ":" in token:
                return token
        return ""


settings = Settings()
