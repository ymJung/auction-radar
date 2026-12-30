# ⚖️ AuctionRadar (경매 매력매물 발굴 · 낙찰가 추적 · 입찰가 추천 서버)

> **프로젝트 아키텍처 및 유지보수 가이드**
> 본 문서는 향후 기능 수정이나 조건 변경 시 즉시 컨텍스트를 파악하고 반영할 수 있도록 작성되었습니다.

---

## 1. 프로젝트 핵심 요구사항 및 비즈니스 로직 요약

### A. 매력적인 경매 매물 4대 필터링 조건
법원경매 원천 데이터(현황조사서, 매각물건명세서, 사건내역)를 파싱하여 아래 조건을 **모두 만족**하는 물건만 `is_attractive = True`로 분류합니다:
1. **임차인 없음 (`has_tenant == False`)**: 전입세대 및 현황조사서상 대항력/보증금 인수 리스크가 없는 물건
2. **소유자 거주 중 (`occupant_type == "소유자"`)**: 채무자(소유자) 및 그 가족이 직접 점유·거주하여 명도가 깔끔한 물건
3. **권리상 하자 없음 (`has_rights_defect == False` & `assumed_rights_amount == 0`)**: 말소기준권리 이후 모든 등기 권리가 소멸하고, 유치권·법정지상권·선순위 가처분/가등기·위반건축물 등 매수인 인수 사항이 없는 물건
4. **미납 관리비 검증 및 공용부분 선제 차감 (`unpaid_mgmt_fee`)**:
   - 과도한 장기 체납(기본 한도 `1,000만원` 초과) 물건은 필터에서 제외
   - 허용 범위 내 미납 관리비가 있는 경우, 대법원 판례상 낙찰자가 인수하는 **공용관리비 비중(기본 `75%`, `COMMON_MGMT_FEE_ASSUMPTION_RATIO = 0.75`)**을 산출하여 **추천 입찰가 및 순안전마진에서 선제 차감**

### B. 교차 분석하는 6대 부동산 데이터 소스
추려진 경매 매물의 정확한 시세와 출구 전략(매매/전세 레버리지)을 판단하기 위해 아래 6개 사이트 데이터를 결합합니다:
- **① 디스코 (`DiscoScraper`)**: 지도에서 인근 실제 팔린 가격(매각/실거래 평균가 및 평당가)
- **② 국토부 실거래 (`MolitScraper`)**: 해당 법정동 동네 거래 내역을 통째로 수집하여 유사 전용면적(±15㎡) 평균·최저·최고 실거래가 산출
- **③ 아실 (`AsilScraper`)**: 재개발·재건축 정비구역도(신속통합기획, 모아타운 등) 포함 여부 + 경매물건 분석
- **④ 부동산플래닛 (`BdsPlanetScraper`)**: 건물 사용승인일/준공연도 파싱 → **건물이 몇 년 됐는지(`building_age_years`)** 및 노후도 등급 산출
- **⑤ 공시가격알리미 (`OfficialPriceScraper`)**: 공시가격 조회 및 **전세보증보험 가입 한도(`공시가 × 126%`, 10월 기준)** 자동 계산
  - *핵심 지표*: 추천 입찰가가 `공시가 × 126%` 이하이면 낙찰 후 보증보험 전세 세팅을 통한 **무피/초소액 레버리지 투자 가능(`can_zero_gap_invest = True`)** 매물로 분류
- **⑥ 네이버부동산 (`NaverLandScraper`)**: 현재 시장에 나와 있는 매매 최저호가·평균호가·전세 평균호가

### C. 낙찰 결과 추적 및 3단계 입찰가 추천 로직
- **과거 낙찰 추적 DB (`winning_bid_history`)**: 유사 조건(소유자 거주, 무하자, 건물 연식, 재개발 구역 여부, 물건종류) 매물이 실제로 얼마에 낙찰되었는지(감정가 대비 낙찰가율, 실거래 시세 대비 낙찰가율, 응찰자 수) 추적
- **입찰가 산정 공식 (`app/analyzer.py`)**:
  1. `기준 시세(estimated_market_value)` = 국토부 동네 실거래 평균(40%) + 디스코 인근 실매각가(30%) + 네이버 최저호가×0.96(30%)
  2. `목표 시세대비 낙찰가율` = 유사 물건 과거 평균 시세대비 낙찰가율 + 아실 재개발 구역 프리미엄(`+2.5%p`) + 부동산플래닛 건물 연식 보정(7년 이하 `+1.5%p`, 비재개발 20년 이상 `-2.0%p`)
  3. `적정 추천 입찰가(optimal_bid)` = `(기준 시세 × 목표 시세대비 낙찰가율) - 인수 예상 공용 미납관리비`
  4. **3단계 추천가 제공**:
     - 보수적 입찰가 (예상 낙찰확률 ~42%)
     - **⭐ 적정 추천 입찰가 (예상 낙찰확률 ~74%)**
     - 공격형 입찰가 (예상 낙찰확률 ~89%)

---

## 2. 디렉토리 및 파일 구조 (수집기 · 서비스 분리 아키텍처)

`AuctionRadar`는 **MySQL DB를 유일한 경계(계약 지점)**로 하여 **공유 계약(`shared/`) · 독립 수집기(`collector/`) · 서비스/봇 앱(`app/`)** 3개 패키지와 2개 독립 프로세스로 분리되어 있습니다.

```text
auction-radar/
├── shared/                        # 공통 계약 계층 (웹/봇/스크래퍼 의존성 없음)
│   ├── config.py                  # 환경변수(~/.env, .env), 정책 상수, 워커 설정
│   ├── db.py                      # MySQL 커넥션 및 스키마 초기화 (collector_jobs/runs/heartbeat 포함)
│   ├── models.py                  # 공유 Pydantic 스키마 (AuctionProperty, CountryHouseAuction, CollectorJob 등)
│   ├── auction_utils.py           # 순수 파싱/정규화 유틸 (사건번호·법원코드·법정동·지분매각 판별)
│   ├── subway_stations.py         # 수도권 648개 전철·GTX 역 오프라인 격자 인덱스
│   ├── location_intel.py          # 역세권·초품아·학군티어(S/A/B/C)·카카오 학원가(AC5) 통합 분석 & 30일 DB 캐시
│   ├── data/
│   │   ├── capital_subway_stations.json  # 수도권 전철·지하철·GTX 648개 역 좌표/노선
│   │   └── seoul_schools.json            # 서울 초·중·고 1,309개 학교 좌표
│   └── jobs_store.py              # DB 트리거 큐(collector_jobs) · 실행이력(collector_runs) · 워커 Heartbeat
├── collector/                     # 독립 수집기 프로세스 (스케줄러 + DB 트리거 워커 + CLI)
│   ├── sources/
│   │   ├── courtauction.py        # 대법원 공식 API(PGJ15A/PGJ15B) 세션·상태조회 클라이언트
│   │   ├── parsers.py             # 법원경매 및 6대 부동산 사이트 파서
│   │   └── pipeline.py            # 6대 사이트 교차분석·단건 정밀수집 파이프라인
│   ├── jobs/
│   │   ├── residential.py         # 서울·경기 주거용 경매 실시간 수집
│   │   ├── country_house.py       # 서울·경기 전원주택/단독주택 수집 & 상세/썸네일 보강
│   │   ├── status_sync.py         # 낙찰/유찰/종료 상태 동기화 · 재검증 · 전체 갱신
│   │   └── runner.py              # 통합 작업 실행기 (collector_runs 기록 + 진행률 갱신)
│   ├── worker.py                  # 상시 실행 데몬 (정기 스케줄러 + 2초 주기 DB 트리거 폴링)
│   └── cli.py                     # CLI 진입점 (`uv run python -m collector worker|run|enqueue|status`)
├── app/                           # 유저 친화적 서비스 & 텔레그램 봇 전담 프로세스 (직접 스크래핑 금지)
│   ├── services/
│   │   └── collector_trigger.py   # 앱 → DB 트리거 큐 브릿지 & 수집기 상태 조회
│   ├── analyzer.py                # 매력 매물 판정, 3단계 입찰가 추천, 자금전략 시뮬레이터, AI 토론 텍스트
│   ├── screener.py                # 안전 매물 스크리닝(SafePropertyScreener) 및 알림 포맷터
│   ├── database.py                # MySQL 조회 및 유저 데이터(관심풀·메모·검색기록) 저장
│   ├── telegram_notifier.py       # 텔레그램 봇 Long-Polling 인터랙션 및 알림 발송
│   ├── weekly_job.py              # DB 기반 정기 알림 잡 (일일 안전매물/500세대+, 주간 리포트)
│   ├── main.py                    # FastAPI 웹 서버, 대시보드 라우터, REST API, `/api/collector/status`, `/api/jobs`
│   └── templates/
│       └── index.html             # Tailwind CSS 기반 반응형 웹 대시보드 UI
├── scripts/
│   ├── keepalive.sh               # 웹 앱 + 텔레그램 봇 데몬 무중단 유지 (`uvicorn app.main:app :8080`)
│   └── keepalive_collector.sh     # 독립 수집기 워커 데몬 무중단 유지 (`python -m collector worker`)
└── tests/                         # pytest 스위트 (분리 아키텍처/트리거 큐 테스트 포함)
```

---

## 3. 향후 수정사항 발생 시 빠른 가이드 (How to Modify)

1. **필터링 기준·꿀매물 TOP 10 조건·전세보증보험 한도율(126%)·미납관리비 기준을 바꾸고 싶을 때**
   - `shared/config.py`: `JEONSE_INSURANCE_RATIO` (`1.26`), `COMMON_MGMT_FEE_ASSUMPTION_RATIO` (`0.75`), `MAX_ACCEPTABLE_UNPAID_MGMT_FEE` (`10_000_000`), `HONEY_TOP10_MAX_MIN_BID` (`1_200_000_000`), `HONEY_TOP10_MIN_AREA_M2` (`49.0`), `HONEY_TOP10_PREFERRED_CITY` (`서울`) 수정
   - `app/screener.py`: `select_honey_deals_top10()` 가중치(대단지 24 · 가격 24 · 권리 16 · 역세권 18 · 학군/초품아/학원가 18) 수정
   - `app/analyzer.py`: `evaluate_and_recommend()` 내 필터 조건 또는 가중치 수정
2. **입찰가 추천 공식이나 낙찰 확률 시뮬레이션 곡선을 조정하고 싶을 때**
   - `app/analyzer.py`의 `evaluate_and_recommend()` 및 `simulate_bid_for_property()` 수정
3. **스크래핑/파싱 로직 또는 대상 매물을 추가·변경하고 싶을 때**
   - 파서 정규식/태그 수정: `app/scrapers/parsers.py`
   - 수집 파이프라인 수정: `app/scrapers/pipeline.py`
4. **텔레그램 메시지 포맷이나 앱 버튼(인라인 버튼 / 하단 키보드) 구성을 바꾸고 싶을 때**
   - `~/.env` (또는 프로젝트 루트 `.env`) 파일의 `TELEGRAM_BOT_2` 및 `TELEGRAM_USER_ID` 환경변수를 사용합니다. (`.env.example` 참고)
   - 버튼 레이아웃 및 클릭 시 응답 로직은 `app/telegram_notifier.py`의 `build_main_menu_keyboard()`, `build_persistent_reply_keyboard()`, `TelegramBotPoller.route_callback()`, `TelegramBotPoller.route_message_text()`에서 수정합니다.
5. **웹 대시보드 화면(UI)을 수정하고 싶을 때**
   - `app/templates/index.html` 수정

---

## 4. 정기 스케줄(주기적 작업) 및 백그라운드 무중단 운영

이 프로젝트는 세션이 닫히거나 서버가 재부팅되어도 계속 동작하도록 **OS `crontab` 워치독(`setsid` 독립 데몬) + 프로세스 내 `APScheduler` 정기 스케줄** 2단계로 운영됩니다.

> [!NOTE]
> 현재 서버 시스템 타임존은 **`UTC` (`Etc/UTC`)** 기준이므로, 아래 `APScheduler` 시각은 서버 기준 **`UTC`**와 한국 시각(**`KST = UTC+9`**)을 함께 표기했습니다.

### A. OS `crontab` 무중단 워치독 (`crontab -e`)
| 주기 | 스크립트 | 역할 |
|---|---|---|
| `@reboot`, `*/5 * * * *` | `scripts/keepalive.sh` | FastAPI 웹 서버(`:8080`) · 텔레그램 봇 폴러 · 앱 알림 스케줄러 무중단 유지 |
| `@reboot`, `*/5 * * * *` | `scripts/keepalive_collector.sh` | 독립 수집기 워커(`python -m collector worker`) 무중단 유지 (2초 주기 DB 트리거 큐 폴링 · 15초 주기 Heartbeat) |

```cron
# 1. 웹 서비스 + 텔레그램 봇 + 앱 정기알림 스케줄러 무중단 유지 (포트 8080)
@reboot /path/to/auction-radar/scripts/keepalive.sh
*/5 * * * * /path/to/auction-radar/scripts/keepalive.sh

# 2. 독립 수집기 워커(정기 수집 스케줄러 + DB 트리거 큐 소비) 무중단 유지
@reboot /path/to/auction-radar/scripts/keepalive_collector.sh
*/5 * * * * /path/to/auction-radar/scripts/keepalive_collector.sh
```

### B. 독립 수집기 워커 정기 스케줄 (`collector/worker.py`)
| Job ID | 실행 주기 (UTC / KST) | 작업 유형 | 수행 내용 |
|---|---|---|---|
| `sched_daily_residential_sync` | 매일 `09:00 UTC` (KST `18:00`) | `residential_sync` | 서울·경기 주거용(아파트·오피스텔·빌라·연립) 1회 이상 유찰 물건 실시간 수집 (지분매각 원천제외) |
| `sched_daily_status_sync` | 매일 `17:30 UTC` (KST 익일 `02:30`) | `status_sync` | 대법원 당일 개찰 결과(낙찰·유찰·취하·종료) 상태 동기화 |
| `sched_weekly_country_house_sync` | 매주 일 `04:00 UTC` (KST `13:00`) | `country_house_sync` | 서울·경기 전원주택·단독주택 수집 & 상세/썸네일 보강 (DB 적재 전용 · 텔레그램 미발송) |
| `sched_weekly_full_refresh` | 매주 월 `08:45 UTC` (KST `17:45`) | `full_refresh` | 주간 텔레그램 리포트 직전 전체 매물 최신화 · 검색이력 동기화 · 안전관심풀 갱신 |

### C. 앱 텔레그램 정기 알림 스케줄 (`app/main.py` → `app/weekly_job.py`)
| Job ID | 실행 주기 (UTC / KST) | 실행 함수 | 발송 내용 (`TELEGRAM_BOT_2`) |
|---|---|---|---|
| `weekly_auction_scrape_notify` | 매주 월 `09:05 UTC` (KST `18:05`) | `run_weekly_report_notify()` | ① 매력매물 리포트 · 간편 요약표 · 과거 낙찰 시뮬레이션 → ② 신규 안전관심풀(`NEW`) 알림 → ③ 조회사건 추가 유찰 알림 → ④ 500세대+ 대단지 신규/추가유찰 알림 → ⑤ **맨 마지막: 🏆 꿀매물 TOP 10 (서울·대단지·역세권·학군/초품아/학원가·12억↓·20평대↑, 단일 메시지 + 사건번호 즉시분석 버튼)** |
| `daily_large_apt_auction_alert` | 매일 `09:15 UTC` (KST `18:15`) | `run_daily_alert_batch()` | 일일 수집 직후 안전관심풀(`watchlist_pool`) 동기화 + 신규 안전매물(`NEW`) 및 미발송 500세대+ 대단지 아파트 알림 발송 |

- **입지·학군 캐시 (`property_location_cache`, TTL 30일)**: `shared/location_intel.py`가 꿀매물 TOP 10 산출 시 오프라인 역세권(648역)·초품아(서울 1,309교) + `KAKAO_REST_API_KEY` 학원가 밀집도(`AC5`, 반경 800m)·누락 좌표 지오코딩 결과를 MySQL에 30일간 캐싱하여 중복 호출을 방지합니다.
- **수동 조회 / 즉시 발송**: 텔레그램에서 `/top10`, `/꿀매물`, `🏆 꿀매물 TOP 10` 버튼 또는 REST API `GET /api/honey-top10`, `POST /api/telegram/send-honey-top10`, `GET /api/cron/status`로 언제든 확인·발송할 수 있습니다.

### 수집기 CLI 및 서버 재시작 / 테스트 방법
```bash
# 수집기 워커 상태·스케줄·최근 실행 이력 확인
uv run python -m collector status

# 수동 1회 수집 실행 또는 트리거 큐 등록
uv run python -m collector run residential --min-failed 1
uv run python -m collector enqueue status-sync

# 웹 앱 / 수집기 워커 재기동
pkill -f "[u]vicorn app.main:app" || true
./scripts/keepalive.sh

pkill -f "[p]ython -m collector worker" || true
./scripts/keepalive_collector.sh

# 테스트 실행
uv run pytest -v
```

---

## 5. 카카오맵 SDK 설정 및 Tailscale 원격 접속 트러블슈팅

웹 대시보드에서 카카오맵/로드뷰를 사용할 때, 특히 **Tailscale 원격 접속 환경**에서 자주 겪는 오류와 해결 체크리스트입니다.

### A. 환경변수 설정
- `~/.env` (또는 프로젝트 루트 `.env`)에 `KAKAO_JS_KEY`(웹 대시보드 카카오맵·로드뷰용, 반드시 **JavaScript 키**)와 `KAKAO_REST_API_KEY`(서버 백엔드 학원가 밀집도 `AC5` 조회·누락 좌표 지오코딩용 **REST API 키**)를 설정합니다.
- `.env`의 키 값을 새로 넣거나 변경한 경우에만 서버를 재시작하면 되며, 카카오 디벨로퍼스 콘솔 설정만 바꾼 경우에는 **서버 재시작 없이 브라우저 새로고침**으로 즉시 반영됩니다.

### B. Tailscale IP(`100.x.x.x`) 등록 시 `시스템에 예약된 URL 호스트입니다` 오류
- **원인**: Tailscale이 할당하는 IP는 인터넷 표준(RFC 6598)상 **CGNAT 예약 대역(`100.64.0.0/10`)**에 속해 카카오 디벨로퍼스에서 등록이 차단됩니다.
- **해결**: IP 대신 **Tailscale MagicDNS 도메인**을 사용합니다.
  - 기본 HTTP 접속: `http://<호스트명>.<tailnet>.ts.net:8080`
  - HTTPS + 포트 생략 접속(권장): Tailscale 관리 콘솔에서 HTTPS Certificates를 켠 뒤 서버에서 아래 명령 실행
    ```bash
    tailscale serve --bg 8080
    # 이후 https://<호스트명>.<tailnet>.ts.net 으로 접속
    ```

### C. 카카오 디벨로퍼스 필수 설정 2가지 (개편 콘솔 기준)
1. **JavaScript SDK 도메인 등록** (`HTTP 401 domain mismatched` 해결)
   - 경로: **`[앱] → [플랫폼 키] → [JavaScript 키] → JavaScript SDK 도메인`**
   - **주의**: `[앱] → [제품 링크 관리] → [웹 도메인]`은 카카오톡 공유 링크용 설정이므로, 여기에만 등록하면 카카오맵 SDK 인증에 적용되지 않습니다.
   - 브라우저 주소창의 `프로토콜 + 호스트 + 포트`와 정확히 일치하게 등록합니다.
     - 예: `https://<호스트명>.<tailnet>.ts.net`, `http://<호스트명>.<tailnet>.ts.net:8080`, `http://localhost:8080`, `http://<내부LAN_IP>:8080`
2. **카카오맵 서비스 활성화** (`HTTP 403 disabled OPEN_MAP_AND_LOCAL service` 해결)
   - 경로: **`[제품 설정] → [카카오맵]`** → 사용 설정 **`ON`**

### D. 빠른 원인 진단 (`curl`)
카카오맵 SDK가 로드되지 않을 때 터미널에서 아래 명령으로 원인을 즉시 구분할 수 있습니다.
```bash
curl -sS -i -H "Referer: https://<접속도메인>/" \
  "https://dapi.kakao.com/v2/maps/sdk.js?appkey=<KAKAO_JS_KEY>&libraries=services,clusterer&autoload=false" | head -n 15
```
- `HTTP 200 OK`: 정상
- `HTTP 401` (`domain mismatched`): `JavaScript SDK 도메인` 미등록, 오타, 프로토콜/포트 불일치 또는 다른 앱의 키 사용
- `HTTP 403` (`disabled OPEN_MAP_AND_LOCAL service`): `[제품 설정] → [카카오맵]` 활성화가 `OFF` 상태
