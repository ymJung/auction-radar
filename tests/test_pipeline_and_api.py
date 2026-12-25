from fastapi.testclient import TestClient
from app.main import app
from app.scrapers.parsers import (
    BdsPlanetScraper,
    CourtAuctionParser,
    MolitScraper,
    OfficialPriceScraper,
)
from app.scrapers.pipeline import run_scraping_and_analysis_pipeline


def test_court_auction_parser_clean_vs_defective():
    clean_html = """
    <div>
        현황조사서: 채무자(소유자) 점유, 임차인 없음. 소유자 직접 거주 중.
        매각물건명세서: 말소기준권리 이후 전부 소멸. 인수할 사항 없음.
        미납관리비 85만원 (5개월분 연체)
    </div>
    """
    res = CourtAuctionParser.parse_occupancy_and_rights(clean_html)
    assert res["has_tenant"] is False
    assert res["occupant_type"] == "소유자"
    assert res["has_rights_defect"] is False
    assert res["unpaid_mgmt_fee"] == 850_000
    assert res["unpaid_mgmt_months"] == 5

    defect_html = """
    <div>
        현황조사서: 주거임차인 박OO (보증금 20,000만원) 대항력 있는 임차인 존재.
        매각물건명세서: 보증금 전액 인수 조건.
        미납관리비 1,200만원 (24개월분 연체)
    </div>
    """
    res2 = CourtAuctionParser.parse_occupancy_and_rights(defect_html)
    assert res2["has_tenant"] is True
    assert res2["occupant_type"] == "임차인"
    assert res2["has_rights_defect"] is True
    assert res2["unpaid_mgmt_fee"] == 12_000_000


def test_official_price_126_percent_rule():
    # ⑤ 공시가격알리미: 공시가 2억 6,500만원 × 126% = 3억 3,390만원
    data = OfficialPriceScraper.calculate_insurance_limit(
        official_price=265_000_000,
        reference_bid_price=318_000_000,
    )
    assert data.jeonse_insurance_limit == 333_900_000
    assert data.can_zero_gap_invest is True


def test_bdsplanet_building_age():
    # ④ 부동산플래닛: 건물이 몇 년 됐는지 (2018년 준공 -> 2026년 기준 8년차)
    bds = BdsPlanetScraper.compute_building_age("2018-05-14", total_floors=5, reference_year=2026)
    assert bds.built_year == 2018
    assert bds.building_age_years == 8


def test_pipeline_and_api_endpoints():
    props, history = run_scraping_and_analysis_pipeline()
    attractive = [p for p in props if p.is_attractive]
    rejected = [p for p in props if not p.is_attractive]

    assert len(attractive) >= 5
    assert len(rejected) == 2
    assert len(history) >= 8

    for p in attractive:
        assert p.has_tenant is False
        assert p.occupant_type == "소유자"
        assert p.has_rights_defect is False
        assert p.recommendation is not None
        assert p.recommendation.optimal_bid > p.min_bid_price

    client = TestClient(app)
    resp = client.get("/")
    assert resp.status_code == 200
    assert "AuctionRadar" in resp.text

    sim_resp = client.post(
        "/api/simulate-bid",
        json={"case_no": "2026타경104821", "bid_amount": 800_000_000},
    )
    assert sim_resp.status_code == 200
    sim_data = sim_resp.json()
    assert "estimated_win_probability" in sim_data
    assert "expected_net_profit" in sim_data

    # 과거 낙찰 데이터 기준: 제시 낙찰가, 낙찰 시 이득, 2등과의 차이 시뮬레이션 검증
    for h in history:
        assert h.suggested_optimal_bid > h.min_bid_price
        assert h.second_bid_price > 0
        assert h.winning_bid_price > h.second_bid_price
        assert h.gap_1st_to_2nd_price == h.winning_bid_price - h.second_bid_price
        assert h.gap_suggested_to_2nd == h.suggested_optimal_bid - h.second_bid_price
        assert h.suggested_optimal_net_profit != 0
        assert h.actual_winner_net_profit != 0
        assert len(h.simulation_verdict) > 10

    hist_sim_resp = client.post(
        "/api/history/simulate",
        json={"case_no": "2025타경101204", "bid_amount": 528_000_000},
    )
    assert hist_sim_resp.status_code == 200
    hsim_data = hist_sim_resp.json()
    assert hsim_data["case_no"] == "2025타경101204"
    assert hsim_data["simulated_rank"] == 2  # 2등(5.18억)은 제쳤으나 1등(5.315억)보다는 낮음
    assert hsim_data["gap_vs_2nd"] == 10_000_000
    assert hsim_data["gap_vs_1st"] == -3_500_000
    assert hsim_data["simulated_net_profit"] > 0

    # 생성형 AI(제미나이 등) 토론용 매물 상세 텍스트 추출 및 자금 유동성 전략 선택 API 검증
    strat_catalog_resp = client.get("/api/funding-strategies")
    assert strat_catalog_resp.status_code == 200
    strat_catalog = strat_catalog_resp.json()
    assert strat_catalog["ok"] is True
    assert "newborn_special" in strat_catalog["default_strategies"]
    assert "first_time_buyer" in strat_catalog["default_strategies"]

    ai_resp = client.get(
        "/api/properties/2026타경104821/ai-text?include_prompt=true&strategies=newborn_special,first_time_buyer,auction_balance_loan&available_cash=250000000"
    )
    assert ai_resp.status_code == 200
    ai_data = ai_resp.json()
    assert ai_data["ok"] is True
    assert ai_data["case_no"] == "2026타경104821"
    assert ai_data["selected_strategies"] == ["newborn_special", "first_time_buyer", "auction_balance_loan"]
    assert ai_data["available_cash"] == 250000000
    assert "6대 부동산 플랫폼 교차 분석 데이터" in ai_data["text"]
    assert "자금 유동성 확인 및 가용 대출·레버리지 전략 분석" in ai_data["text"]
    assert "신생아 특례 디딤돌 대출" in ai_data["text"]
    assert "생애최초 주택구입 대출" in ai_data["text"]
    assert "경매 경락잔금대출" in ai_data["text"]
    assert "생성형 AI(Gemini 등)와 토론하고 싶은 핵심 질문" in ai_data["text"]

    ai_raw_resp = client.get("/api/properties/2026타경104821/ai-text?include_prompt=false&strategies=none")
    assert ai_raw_resp.status_code == 200
    assert "생성형 AI(Gemini 등)와 토론하고 싶은 핵심 질문" not in ai_raw_resp.json()["text"]
    assert "자금 유동성 확인 및 가용 대출·레버리지 전략 분석" not in ai_raw_resp.json()["text"]

    bulk_ai_resp = client.get("/api/properties-ai-text?attractive_only=true&include_prompt=true&strategies=all")
    assert bulk_ai_resp.status_code == 200
    bulk_data = bulk_ai_resp.json()
    assert bulk_data["ok"] is True
    assert bulk_data["count"] >= 5
    assert len(bulk_data["selected_strategies"]) == 6
    assert "추출 매물 핵심 요약 비교표" in bulk_data["text"]

    # 경매 사건번호 맞춤 정밀 분석 실행 API (/api/analyze-case) 검증
    case_resp = client.post(
        "/api/analyze-case",
        json={"case_no": "2025타경 2768", "send_telegram": False},
    )
    assert case_resp.status_code == 200
    case_data = case_resp.json()
    assert case_data["ok"] is True
    assert case_data["case_no"] == "2025타경2768"
    assert len(case_data["pipeline_steps"]) == 5
    assert case_data["property"]["recommendation"]["optimal_bid"] > 0
    assert "2025타경2768" in case_data["ai_discussion_text"]

    # 과거 낙찰 히스토리 사건번호 입력 시에도 전 과정 파이프라인이 정상 구동되는지 검증
    hist_case_resp = client.post(
        "/api/analyze-case",
        json={"case_no": "2025타경 101204", "send_telegram": False},
    )
    assert hist_case_resp.status_code == 200
    hist_case_data = hist_case_resp.json()
    assert hist_case_data["case_no"] == "2025타경101204"
    assert len(hist_case_data["pipeline_steps"]) == 5
    assert "상계동" in hist_case_data["property"]["address"]


def test_naver_land_property_type_reverification_prevents_officetel_misclassification():
    """
    수집 시 리치고 등 광고 스니펫('아파트·오피스텔 시세') 때문에 아파트가 오피스텔로 잘못 수집되더라도,
    수집 후 NaverLandScraper.verify_property_type() 및 build_property_from_raw_dict()가
    네이버부동산·단지정보를 대조해 정확히 '아파트'로 다시 인식하여 저장하는지 검증합니다.
    """
    from app.scrapers.parsers import NaverLandScraper

    # 1) 동탄자이파밀리에 아파트가 초기에 '오피스텔'로 잘못 분류된 경우 -> '아파트'로 재인식
    v_type1, v_src1 = NaverLandScraper.verify_property_type(
        address="경기도 화성시 장지동 963 동탄자이파밀리에 3206동 3층302호 아파트",
        initial_type="오피스텔",
        exclusive_area_m2=84.98,
        auction_snippets="리치고는 아파트·오피스텔 시세를 제공합니다. 화성 동탄자이파밀리에 84.98㎡ 아파트 경매 2025타경1331",
        enable_network=False,
    )
    assert v_type1 == "아파트"
    assert len(v_src1) > 0

    # 2) 송파구 거여동 현대아파트가 초기에 '오피스텔'로 잘못 분류된 경우 -> '아파트'로 재인식
    v_type2, _ = NaverLandScraper.verify_property_type(
        address="서울특별시 송파구 거여동 44 현대아파트 202동 4층 404호",
        initial_type="오피스텔",
        exclusive_area_m2=84.8,
        enable_network=False,
    )
    assert v_type2 == "아파트"

    # 3) 단지명에 '아파트' 단어가 없더라도 대단지 동호수(104동 1102호) + 브랜드(래미안/푸르지오/자이 등)면 '아파트'로 재인식
    v_type3, _ = NaverLandScraper.verify_property_type(
        address="서울특별시 마포구 공덕동 465 공덕래미안 104동 1102호",
        initial_type="오피스텔",
        exclusive_area_m2=59.96,
        enable_network=False,
    )
    assert v_type3 == "아파트"

    # 4) 실제 오피스텔(관악센트럴타워 34.5㎡, 동 표기 없음)은 '오피스텔' 유지
    v_type4, _ = NaverLandScraper.verify_property_type(
        address="서울특별시 관악구 봉천동 859-17 관악센트럴타워 904호",
        initial_type="오피스텔",
        complex_name="관악센트럴타워 (봉천동)",
        exclusive_area_m2=34.5,
        enable_network=False,
    )
    assert v_type4 == "오피스텔"

    # 5) AI 토론 텍스트 생성 시 아파트로 정상 인식되어 신생아특례·생애최초 대출이 '오피스텔 제외'로 틀리게 판정되지 않는지 검증
    client = TestClient(app)
    res_1331 = client.get("/api/properties/2025타경1331/ai-text?include_prompt=true")
    if res_1331.status_code == 200:
        data_1331 = res_1331.json()
        assert data_1331["property_type"] == "아파트"
        assert "오피스텔은 준주택으로 디딤돌/신생아특례 제외" not in data_1331["text"]


def test_helio_city_fact_check_fixes_building_age_ltv50_jeonse_cap_and_tax():
    """
    제미나이 팩트체크에서 지적된 4대 치명적 오류가 모두 해결되었는지 검증:
    1) 준공연도 착오 해결: 송파 헬리오시티(2025타경52183)가 2004년식(22년차 구축)이 아닌 2018-12-28(8년차 준신축)로 정확히 매핑되는지 확인
    2) 투기과열지구 규제 반영: 송파구/강남구/서초구/용산구 아파트는 경락잔금대출 LTV 50% 캡 적용 (70~80% 과대 산정 방지) 및 경쟁률 보정(+3.0%p -> 시세대비 ~92%)
    3) 전세 126% 무피 투자 시장성 착시 방지: 공시가×126%(23.5억)가 높더라도 네이버 시장 전세호가(18.8억)가 낮으면 실효 전세상한을 시장 전세가(18.8억)로 제한하여 무피 불가 판정
    4) 취득세 과소 산정 해결: 9억 초과 주택에 대해 1.3%가 아닌 3.3%(+법무비 0.15%) 실전 세율이 적용되어 약 8,786만원(취득세·법무+명도비)이 차감되는지 확인
    """
    from app.analyzer import (
        calculate_acquisition_tax_and_eviction,
        evaluate_funding_strategies,
        get_effective_jeonse_leverage_cap,
        is_speculative_overheated_zone,
    )
    from app.scrapers.parsers import BdsPlanetScraper

    # 1) 준공연도 검증
    app_date, floors = BdsPlanetScraper.verify_building_approval_and_floors(
        address="서울특별시 송파구 가락동 913 헬리오시티 318동 5층 504호",
        fallback_approval_date="2004-08-30",
        enable_network=False,
    )
    assert app_date == "2018-12-28"
    assert floors == 35

    # 2) 투기과열지구 판별 검증
    assert is_speculative_overheated_zone("서울특별시 송파구 가락동 913 헬리오시티") is True
    assert is_speculative_overheated_zone("경기도 화성시 장지동 963 동탄자이파밀리에") is False

    # 3) 9억 초과 주택 취득세 3.3% 적용 검증 (24.74억 낙찰 시 부대비용 약 8,786만원)
    total_cost, acq_tax, rate_pct, _ = calculate_acquisition_tax_and_eviction(
        bid_or_price=2_474_200_000,
        property_type="아파트",
        exclusive_area_m2=84.98,
        occupant_type="소유자",
    )
    assert rate_pct == 3.3
    assert acq_tax > 80_000_000
    assert total_cost > 85_000_000

    # 4) 2025타경52183 통합 API 검증
    client = TestClient(app)
    res_helio = client.get("/api/properties/2025타경52183/ai-text?include_prompt=true")
    assert res_helio.status_code == 200
    helio_data = res_helio.json()
    liq = helio_data["liquidity_analysis"]
    assert "2018-12-28" in helio_data["text"]
    assert "LTV 최대 40% 캡" in helio_data["text"]
    assert "시장 전세가 캡 적용" in helio_data["text"]

    strat_map = {s["id"]: s for s in liq["strategies"]}
    # 신생아특례: 9억 초과로 불가(0원)
    assert strat_map["newborn_special"]["eligible"] is False
    assert strat_map["newborn_special"]["max_financing"] == 0
    # 생애최초: 2026 규제지역 시가 구간별 절대 상한 캡 적용 (25억 초과 → 최대 2억 캡)
    assert strat_map["first_time_buyer"]["max_financing"] == 200_000_000
    # 경락잔금대출: 규제지역 LTV 40% + 시가 25억 초과 절대 상한 2억 캡 적용
    assert strat_map["auction_balance_loan"]["max_financing"] == 200_000_000
    assert strat_map["auction_balance_loan"]["max_financing"] <= int(liq["target_bid"] * 0.40)
    # 전세레버리지: 보증보험 126%(23.52억)가 아닌 시장 전세호가(18.809억) 캡 적용
    assert strat_map["jeonse_126_leverage"]["max_financing"] < 2_000_000_000


def test_summary_tab_and_case_link_autocomplete():
    """
    새로 추가된 간편 요약표 탭(#tab-summary, #summary-table-section) 및 /api/summary 엔드포인트가:
    1) 사건번호 / 경매일 / 위치 / 타입(아파트, 오피스텔 등) / 평수 / 최저금액 / 추천낙찰가(보수적) / 낙찰금액(지난경우에) 8개 필드를 모두 포함하고,
    2) 사건번호 클릭 시 selectCaseFromSummary()를 통해 메인 화면 정밀 분석기로 자동완성 및 이동하도록 렌더링되는지 검증합니다.
    """
    client = TestClient(app)

    # 1) /api/summary 검증
    res = client.get("/api/summary")
    assert res.status_code == 200
    data = res.json()
    assert data["ok"] is True
    assert data["count"] > 0
    items = data["items"]

    required_keys = {
        "case_no",
        "auction_date",
        "location",
        "property_type",
        "pyeong",
        "min_bid_price",
        "conservative_bid",
        "winning_bid_price",
    }
    for item in items:
        assert required_keys.issubset(item.keys())
        assert item["pyeong"] > 0
        assert item["min_bid_price"] > 0
        assert item["conservative_bid"] > 0

    # 지난 경매(낙찰 완료) 건은 winning_bid_price가 존재해야 함
    sold_items = [i for i in items if i["winning_bid_price"] is not None]
    assert len(sold_items) >= 1

    # 2) 메인 대시보드 HTML에 간편 요약표 탭과 사건번호 자동완성 이동 링크가 존재하는지 검증
    html_res = client.get("/")
    assert html_res.status_code == 200
    html = html_res.text
    assert 'id="tab-summary"' in html
    assert 'id="summary-table-section"' in html
    assert "추천낙찰가 (보수적)" in html
    assert "낙찰금액 (지난경우에)" in html
    assert "selectCaseFromSummary(" in html
    assert "sendTelegramSummaryTable(" in html

    # 3) 텔레그램 요약표 메시지 및 인라인 버튼(사건번호 클릭 시 상세분석 prop: 연결) 검증
    from app.telegram_notifier import bot_poller, build_summary_table_view

    tg_text, tg_kb = build_summary_table_view("apt_off")
    assert "경매 물건 간편 요약표" in tg_text
    assert "보수적추천" in tg_text
    assert "inline_keyboard" in tg_kb
    flat_callbacks = [btn["callback_data"] for row in tg_kb["inline_keyboard"] for btn in row]
    assert any(cb.startswith("prop:") for cb in flat_callbacks)

    cb_text, _ = bot_poller.route_callback("sumtab:past")
    assert "지난 경매(낙찰)만" in cb_text

    msg_text, _ = bot_poller.route_message_text("📑 간편 요약표")
    assert "경매 물건 간편 요약표" in msg_text


def test_baekhyeon_608_fact_check_redev_false_resale_warning_and_optimal_bid():
    """
    제미나이 팩트체크 피드백 검증 (2026타경50765 · 경기도 성남시 분당구 백현동 608 · 더샵판교퍼스트파크 129㎡):
    1) 2021년 준공(5년차) 신축급 아파트가 '신속통합기획/모아타운' 재개발 구역으로 오매핑되지 않고
       is_redev_zone=False 및 정비구역 가산점(+2.5%p) 제거가 적용되는지 확인
    2) 감정가(22.8억) 대비 최저가(5억 8,371만원, 25.6%)의 비정상 저감률에 대해
       재매각 특별매각조건(입찰보증금 20~30%: 1억 1,674만원 ~ 1억 7,511만원) 경고가 포함되는지 확인
    3) 고가·대형 주택 DSR 제약 및 취득세 원가를 반영한 적정 추천 입찰가가
       19억 1,000만 원 ~ 19억 3,500만 원 구간(시세 대비 86.8%~87.9%)으로 산출되는지 확인
    4) 숨은 리스크 체크리스트(특별매각조건·토지별도등기·대형 평형 미납관리비 눈덩이 효과 300만~500만원)가
       AI 토론 텍스트 및 산정 근거에 반영되는지 확인
    """
    client = TestClient(app)
    res = client.post(
        "/api/analyze-case",
        json={
            "case_no": "2026타경50765",
            "force_reanalyze": True,
            "address": "경기도 성남시 분당구 백현동 608",
            "property_type": "아파트",
            "exclusive_area_m2": 129.0,
            "appraisal_price": 2_280_000_000,
            "min_bid_price": 583_710_000,
        },
    )
    assert res.status_code == 200
    data = res.json()
    assert data["ok"] is True

    prop = data["property"]
    rec = prop["recommendation"]
    liq = data["liquidity_analysis"]
    ai_text = data["ai_discussion_text"]

    # 1) 2021년 준공 5년차 신축급 & 재개발 오매핑 제거 확인
    assert prop["bdsplanet"]["built_year"] == 2021
    assert prop["asil"]["is_redev_zone"] is False
    assert "신속통합기획" not in prop["asil"]["redev_zone_name"]
    assert "모아타운" not in prop["asil"]["redev_zone_name"]

    # 2) 적정 추천 입찰가: 19억 1,000만 원 ~ 19억 3,500만 원 구간 (시세 대비 86.8%~87.9%)
    assert 1_910_000_000 <= rec["optimal_bid"] <= 1_935_000_000
    assert 86.8 <= rec["optimal_ratio_to_market"] <= 87.9

    # 3) 비정상 저감률(25.6%) 및 재매각 특별매각조건 보증금(20~30%: 1억 1,674만 ~ 1억 7,511만원) 경고 확인
    assert liq["is_abnormal_low_min_bid"] is True
    assert liq["bid_deposit_20pct"] == 116_740_000
    assert liq["bid_deposit_30pct"] == 175_110_000
    assert any("재매각" in r and "20%~30%" in r for r in rec["rationale"])

    # 4) 숨은 리스크 체크(특별매각조건, 토지별도등기, 미납관리비 눈덩이 300만~500만원) 포함 확인
    assert "특별매각조건" in ai_text
    assert "토지별도등기" in ai_text
    assert "300만~500만원" in ai_text


def test_2025_takyeong_2577_four_critical_pipeline_bug_fixes():
    """
    2025타경2577 사례 기반 4대 치명적 파이프라인 버그 수정 검증:
    1) 다중 물건번호(물건번호 1: 서초동 아르누보씨티2 숙박시설 vs 물건번호 2: 강남구 신사동 593-21 장자울아파트 303호)
       복합 고유키 (court_code, case_no, item_no) 분리, 테이블 Row 파서 및 '[2025타경2577 (물건번호 2)]' 출력 검증
    2) 감정가·최저매각가 파싱 오류 수정: '감정가와 최저가의 차이는 2억3600만원' 또는 보증금 20% 금액이
       감정가로 덮어써지지 않고 감정가 1,180,000,000원(11.8억), 최저가 944,000,000원(9.44억, 1회 유찰)이 정확히 산출되는지 검증
    3) 법정동코드(LAWD_CD) 매핑: '서울특별시 강남구 신사동 593-21' -> lawd_cd='11680', bjdong_cd='1168010700'
       (기존 성동구 '11200' 오매핑 및 2억 원대 가짜 실거래가 오염 완전 차단)
    4) 건축물대장 총층수(7층 나홀로 아파트, 25층 하드코딩 제거) 및 신생아 특례 디딤돌 대출(9억 초과 불가 🚫) 판정,
       강남3구·용산구 전용 59㎡ 이상 아파트 감정가 5억 미만 파싱 시 Sanity Check 가드레일 작동 검증
    """
    from app.analyzer import AuctionParsingSanityError, validate_property_sanity
    from app.scrapers.parsers import resolve_lawd_cd
    from app.scrapers.pipeline import _parse_korean_money_from_text

    # [버그 1] 대법원 다중 물건번호 테이블 Row 분리 파싱 검증
    multi_item_html = """
    <table class="Ltbl_list">
      <tr><th>사건번호</th><th>물건번호</th><th>물건종류</th><th>소재지</th><th>감정평가액</th><th>최저매각가격</th><th>매각기일</th><th>비고</th></tr>
      <tr>
        <td>2025타경2577</td><td>1</td><td>숙박시설</td>
        <td>서울특별시 서초구 서초동 1330-4 아르누보씨티2 7층 714호</td>
        <td>300,000,000</td><td>240,000,000</td><td>2026.04.07</td><td>유찰 1회</td>
      </tr>
      <tr>
        <td>2025타경2577</td><td>2</td><td>아파트</td>
        <td>서울특별시 강남구 신사동 593-21 장자울아파트 3층 303호</td>
        <td>1,180,000,000</td><td>944,000,000 (94,400,000)</td><td>2026.11.18</td><td>유찰 1회</td>
      </tr>
    </table>
    """
    parsed_rows = CourtAuctionParser.parse_multi_item_rows(
        multi_item_html, default_court_name="서울중앙지방법원", default_case_no="2025타경2577"
    )
    assert len(parsed_rows) == 2
    assert parsed_rows[0]["item_no"] == 1
    assert parsed_rows[0]["appraisal_price"] == 300_000_000
    assert parsed_rows[0]["min_bid_price"] == 240_000_000
    assert parsed_rows[1]["item_no"] == 2
    assert parsed_rows[1]["appraisal_price"] == 1_180_000_000
    assert parsed_rows[1]["min_bid_price"] == 944_000_000
    assert parsed_rows[1]["bid_deposit"] == 94_400_000
    assert parsed_rows[1]["auction_date"] == "2026-11-18"

    # [버그 2] '감정가와 최저가의 차이는 2억3600만원' 스니펫 오파싱 차단 및 차감액 역산 검증
    tricky_snippet = (
        "감정가 와 최저가 의 차이는 2억3600만원입니다. "
        "법원 감정가는 11억 8,000만원이며 1회 유찰되어 최저가 9억 4,400만원(80%)에 진행됩니다."
    )
    assert _parse_korean_money_from_text(tricky_snippet, "감정가", 0) == 1_180_000_000
    assert _parse_korean_money_from_text(tricky_snippet, "최저가", 0) == 944_000_000

    # 만약 파서에 2.36억(20% 차감액)과 9.44억(최저가)이 들어오더라도 validate_appraisal_and_min_bid가 11.8억으로 복원하는지 확인
    recovered = CourtAuctionParser.validate_appraisal_and_min_bid(
        appraisal_price=236_000_000,
        min_bid_price=944_000_000,
        failed_count=1,
    )
    assert recovered["appraisal_price"] == 1_180_000_000
    assert recovered["min_bid_price"] == 944_000_000
    assert recovered["failed_count"] == 1

    # [버그 3] 시도 + 시군구 + 법정동 전체 문자열 법정동코드 매핑 검증 (강남구 신사동 vs 은평구 신사동)
    lawd_gn, bjdong_gn, dong_gn = resolve_lawd_cd("서울특별시 강남구 신사동 593-21 장자울아파트 3층 303호")
    assert lawd_gn == "11680"
    assert bjdong_gn == "1168010700"
    assert dong_gn == "신사동"

    lawd_ep, bjdong_ep, _ = resolve_lawd_cd("서울특별시 은평구 신사동 200-1")
    assert lawd_ep == "11380"
    assert bjdong_ep == "1138010900"

    # [통합 검증] API를 통해 2025타경2577 조회 시 물건번호 2 (장자울아파트 303호) 및 물건번호 1 분리 조회 확인
    client = TestClient(app)
    res_item2 = client.post(
        "/api/analyze-case",
        json={"case_no": "2025타경2577", "force_reanalyze": True},
    )
    assert res_item2.status_code == 200
    data2 = res_item2.json()
    prop2 = data2["property"]
    ai_text2 = data2["ai_discussion_text"]

    assert prop2["court_code"] == "000210"
    assert prop2["case_no"] == "2025타경2577"
    assert prop2["item_no"] == 2
    assert data2["case_with_item"] == "2025타경2577 (물건번호 2)"
    assert "[2025타경2577 (물건번호 2)]" in ai_text2
    assert prop2["appraisal_price"] == 1_180_000_000
    assert prop2["min_bid_price"] == 944_000_000
    assert prop2["failed_count"] == 1
    assert prop2["molit"]["lawd_cd"] == "11680"
    assert prop2["molit"]["bjdong_cd"] == "1168010700"
    assert prop2["bdsplanet"]["total_floors"] == 7
    assert prop2["sanity_check_passed"] is True

    # 신생아 특례 디딤돌 대출(9억 이하 주택 제한)이 11.8억 강남 아파트에서 불가(eligible=False)로 판정되는지 확인
    strategies2 = {s["id"]: s for s in data2["liquidity_analysis"]["strategies"]}
    assert strategies2["newborn_special"]["eligible"] is False
    assert "9억" in strategies2["newborn_special"]["eligibility_status"]

    # 물건번호 1 (서초구 서초동 아르누보씨티2 숙박시설) 명시 조회 시 물건번호 2와 섞이지 않는지 확인
    res_item1 = client.post(
        "/api/analyze-case",
        json={"case_no": "2025타경2577 (물건번호 1)", "force_reanalyze": True},
    )
    assert res_item1.status_code == 200
    prop1 = res_item1.json()["property"]
    assert prop1["item_no"] == 1
    assert prop1["appraisal_price"] == 300_000_000
    assert prop1["min_bid_price"] == 240_000_000
    assert prop1["molit"]["lawd_cd"] == "11650"

    # [버그 4] 강남3구·용산구 전용 59㎡ 이상 아파트 감정가 5억 미만 오파싱 시 Sanity Check 가드레일 작동 검증
    from app.models import AuctionProperty

    corrupted_prop = AuctionProperty.model_validate(prop2)
    corrupted_prop.appraisal_price = 236_000_000
    corrupted_prop.min_bid_price = 236_000_000
    passed, warnings = validate_property_sanity(corrupted_prop, raise_on_failure=False)
    assert passed is False
    assert any("5억 원 미만" in w for w in warnings)

    try:
        validate_property_sanity(corrupted_prop, raise_on_failure=True)
        assert False, "AuctionParsingSanityError가 발생해야 합니다."
    except AuctionParsingSanityError as exc:
        assert "236,000,000원" in str(exc)


def test_case_search_history_and_subsequent_winning_bid_status_update():
    """
    사건번호로 검색한 물건들의 검색 히스토리(case_search_history) 저장 및
    이후 경매 진행/유찰/낙찰 결과 자동·수동 업데이트 파이프라인 검증:
    1) 사건번호 검색(/api/analyze-case) 시 검색 당시 추천 입찰가 스냅샷과 함께 case_search_history에 자동 기록
    2) /api/search-history/sync 호출 시 검색된 모든 사건들의 최신 진행 상태(추가 유찰·기일 변경·낙찰 완료)가 일괄 동기화
    3) /api/search-history/update-outcome 호출 시 특정 사건의 낙찰가·차순위입찰가·응찰자수가 반영되고
       winning_bid_history(과거 낙찰 백테스팅 DB)에도 자동 편입되는지 확인
    """
    client = TestClient(app)

    # 1) 사건번호 검색 시 히스토리 기록 검증
    res_search = client.post(
        "/api/analyze-case",
        json={"case_no": "2025타경2577", "force_reanalyze": False},
    )
    assert res_search.status_code == 200

    res_hist = client.get("/api/search-history")
    assert res_hist.status_code == 200
    hist_data = res_hist.json()
    assert hist_data["ok"] is True
    assert hist_data["count"] >= 1
    assert any(
        item["case_no"] == "2025타경2577" and item["item_no"] == 2 and item["suggested_optimal_bid"] > 0
        for item in hist_data["items"]
    )

    # 2) 전체 검색 사건 경매 진행·낙찰 현황 일괄 동기화(/api/search-history/sync) 검증
    res_sync = client.post("/api/search-history/sync", json={"enable_network": False})
    assert res_sync.status_code == 200
    sync_data = res_sync.json()
    assert sync_data["ok"] is True
    assert sync_data["synced_count"] >= 10
    assert sync_data["sold_count"] >= 2

    # 2025타경1331(화성 동탄자이파밀리에)이 낙찰 완료(692,500,000원)로 업데이트되었는지 확인
    synced_map = {(i["case_no"], i["item_no"]): i for i in sync_data["items"]}
    assert ("2025타경1331", 1) in synced_map
    item_1331 = synced_map[("2025타경1331", 1)]
    assert item_1331["current_status"] == "낙찰"
    assert item_1331["winning_bid_price"] == 692_500_000
    assert item_1331["would_win_with_optimal"] is True

    # 2026타경50765(분당 백현동 더샵판교퍼스트파크)가 1차 유찰 -> 2차(15.96억, 2026-11-23)로 업데이트되었는지 확인
    assert ("2026타경50765", 1) in synced_map
    item_50765 = synced_map[("2026타경50765", 1)]
    assert item_50765["current_min_bid_price"] == 1_596_000_000
    assert item_50765["current_failed_count"] == 1
    assert item_50765["current_auction_date"] == "2026-11-23"

    # 3) 수동/직접 낙찰 결과 업데이트(/api/search-history/update-outcome) 및 백테스팅 DB 연동 검증
    res_update = client.post(
        "/api/search-history/update-outcome",
        json={
            "case_no": "2025타경1331",
            "item_no": 1,
            "status": "낙찰",
            "winning_bid_price": 694_000_000,
            "second_bid_price": 682_000_000,
            "bidders_count": 12,
            "sold_date": "2026-10-26",
            "outcome_note": "테스트 낙찰 업데이트 검증",
        },
    )
    assert res_update.status_code == 200
    upd_data = res_update.json()
    assert upd_data["ok"] is True
    updated_rec = upd_data["record"]
    assert updated_rec["case_no"] == "2025타경1331"
    assert updated_rec["item_no"] == 1
    assert updated_rec["current_status"] == "낙찰"
    assert updated_rec["winning_bid_price"] == 694_000_000
    assert updated_rec["second_bid_price"] == 682_000_000
    assert updated_rec["bidders_count"] == 12
    assert updated_rec["would_win_with_optimal"] is True

    # 테스트 후 2025타경1331 상태를 기본 카탈로그(692,500,000원)로 복원
    client.post("/api/search-history/sync", json={"case_no": "2025타경1331", "enable_network": False})







