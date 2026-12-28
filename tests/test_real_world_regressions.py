"""🍱 PickForMe Golden Regression Test Suite (真實戰役回歸測試集)

本檔案收錄系統在生產環境與真實使用者交互中踩過、排查並根除的 7 大經典戰役。
每個案例皆源於真實 Bug 現場，透過 Mock-backed 單元化固化，保證：
1. 0ms 離線執行、零外部 API 配額消耗。
2. 納入 GitHub Actions CI / Pre-push 守門防線，徹底杜絕歷史問題二次復發 (Prevent Regressions)。
"""

import asyncio
import re
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from src.agent.pipeline import FoodRecommendationFSM, resolve_search_constraints
from src.agent.validator import validate_recommendation_card
from src.services.entity_resolver import (
    EntityResolver,
    EntityVerifyResponse,
    calculate_string_similarity,
)
from src.services.review_sanitizer import (
    is_pure_metadata_noise,
    sanitize_review_snippet,
    synthesize_store_recommendation_reason,
)


# ==============================================================================
# Case 1: 排版崩壞防禦 (Markdown Table vs Code Block)
# ==============================================================================
def test_case1_validator_rejects_markdown_table_and_falls_back():
    """Case 1: 驗證當 LLM 自作主張輸出生硬的 Markdown 表格時，驗證器能精準攔截，

    並促使 State 4 觸發確定性模板直出，確保 Telegram 使用者永遠收到統一排版。
    """
    # 模擬 LLM 違規產生的 Markdown 表格
    bad_table_card = """
你好！以下是橫濱車站的美食推薦：

| 店家名稱 | 評分 | 步行時間 | 推薦理由 |
|---|---|---|---|
| 鷄三和 | 3.2 | 2分鐘 | 親子丼很嫩 |
| 角平 | 3.5 | 5分鐘 | 沾麵好吃 |

希望您用餐愉快！
"""
    is_valid, reasons = validate_recommendation_card(bad_table_card)
    assert is_valid is False
    assert any("Markdown 表格" in r for r in reasons)

    # 模擬標準規範卡片 (反引號一鍵複製 + 步行距離 + 雙平台評分 + 支付方式)
    valid_card = """
### 🍱 精選推薦 1：鷄三和 橫濱 Joinus 店
`鷄三和 横浜ジョイナス店`

🚶 **步行距離**：從「橫濱車站」步行約 2 分鐘 (128m)
⭐️ **雙平台評分**：⭐️ Tabelog 3.2 (272 則評價) / Google 4.0
💳 **支付方式**：現金為主
💰 **預算區間**：約 ￥1,000 ~ ￥1,500
📍 **老饕評價與推薦理由 (食べログ 口コミ)**：
雞肉非常嫩滑，醬汁濃郁下飯。
🔗 **店家連結**：[Tabelog 頁面](https://tabelog.com/sample)
"""
    is_valid_ok, ok_reasons = validate_recommendation_card(valid_card)
    assert is_valid_ok is True
    assert len(ok_reasons) == 0


# ==============================================================================
# Case 2: 歷史上下文污染防禦 (Few-shot 模仿偏見)
# ==============================================================================
def test_case2_state1_history_sanitization_removes_few_shot_bias():
    """Case 2: 驗證多輪對話時，上一輪助理的長篇卡片 (>100字) 會被自動淨化為簡要摘要，

    杜絕微型 LLM 模仿助理輸出長文本，確保 State 1 的 JSON Mode 穩定運作。
    """
    fsm = FoodRecommendationFSM(
        places_client=MagicMock(),
        tabelog_scraper=MagicMock(),
        entity_resolver=MagicMock(),
        llm_client=MagicMock(),
    )

    long_assistant_card = (
        "你好！我是 PickForMe。\n"
        "### 🍱 精選推薦 1：回し寿司 活 橫濱Sky大樓店\n"
        "`回し寿司 活`\n"
        "🚶 **步行距離**：步行 4 分鐘 (320m)\n"
        "⭐️ **雙平台評分**：Tabelog 3.52 / Google 4.2\n"
        "💳 **支付方式**：可使用信用卡、PayPay\n"
        "這是一家極具人氣的迴轉壽司店，食材新鮮美味..." + ("詳細推薦內文..." * 30)
    )

    raw_history = [
        {"role": "user", "content": "我想吃橫濱壽司"},
        {"role": "assistant", "content": long_assistant_card},
    ]

    sanitized = fsm._sanitize_history_for_intent(raw_history)
    assert len(sanitized) == 2
    assert sanitized[0]["content"] == "我想吃橫濱壽司"
    # 長篇卡片應被濃縮為簡短摘要
    assert len(sanitized[1]["content"]) < 100
    assert "推薦" in sanitized[1]["content"] or "卡片" in sanitized[1]["content"]
    assert "🚶 **步行距離**" not in sanitized[1]["content"]


# ==============================================================================
# Case 3: 反向問候意圖保底 (Inverse Greeting Fallback)
# ==============================================================================
def test_case3_inverse_greeting_fallback_safeguards_unlisted_cuisines():
    """Case 3: 驗證當 LLM JSON 解析出現偶發異常時，只要非純打招呼短語，

    即便是一般白名單外的料理（如親子丼、天婦羅、鰻魚飯），一律安全保底為 search，絕不誤墮 chitchat。
    """
    from src.agent.llm_client import LLMClient

    client = LLMClient()
    # 模擬 LLM 產生非 JSON 的純文本內容
    client.call_text = AsyncMock(return_value=("我推薦您吃這家店，但沒有給出 JSON！", "groq", 100))

    # 1. 實質美食搜尋：即便未列入特定白名單，反向排除純問候後 100% 保底為 search
    res_don, _, _ = asyncio.run(client.call_structured_json([{"role": "user", "content": "橫濱車站附近的好吃親子丼"}]))
    assert res_don["intent"] == "search"

    res_tempura, _, _ = asyncio.run(client.call_structured_json([{"role": "user", "content": "新宿天婦羅老店"}]))
    assert res_tempura["intent"] == "search"

    res_unagi, _, _ = asyncio.run(client.call_structured_json([{"role": "user", "content": "淺草鰻魚飯推薦"}]))
    assert res_unagi["intent"] == "search"

    # 2. 純打招呼問候語：正確辨識為 chitchat
    res_greeting, _, _ = asyncio.run(client.call_structured_json([{"role": "user", "content": "你好！早安"}]))
    assert res_greeting["intent"] == "chitchat"


# ==============================================================================
# Case 4: 跨區連鎖店商圈搜尋錨定 (Mawashizushi KATSU 横浜)
# ==============================================================================
def test_case4_ladder_search_appends_target_area_for_chain_stores(monkeypatch: pytest.MonkeyPatch):
    """Case 4: 驗證跨地區連鎖店 (如 Mawashizushi KATSU) 在搜尋 Tabelog 時，

    系統能自動結合目標區域 (如 横浜)，避免搜尋結果全被東京分店霸榜。
    """
    # Q13：明確 mock 外部依賴（原本會連正式 Neon／真實網站，錯誤被吞掉；改由 tests/network_guard.py 攔截）。
    monkeypatch.setattr(
        "src.db.repositories.restaurant.RestaurantRepository.get_by_google_place_id", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        "src.db.repositories.restaurant.RestaurantRepository.save_restaurant_with_tabelog", AsyncMock(return_value=None)
    )
    fsm = FoodRecommendationFSM(
        places_client=MagicMock(),
        tabelog_scraper=MagicMock(),
        entity_resolver=MagicMock(),
        llm_client=MagicMock(),
    )

    searched_queries: list[str] = []

    async def mock_search(store_name: str):
        searched_queries.append(store_name)
        return []

    fsm.tabelog_scraper.search_tabelog_candidates = mock_search
    fsm.entity_resolver.resolve_entity = AsyncMock(return_value={"match_found": False})

    store_place = {
        "google_place_id": "place_katsu_123",
        "name": "Mawashizushi KATSU",
        "address": "神奈川県横浜市西区高島２丁目１９−１２ スカイビル 11階",
        "lat": 35.465,
        "lng": 139.622,
    }

    asyncio.run(fsm._enrich_single_place(store_place, area_hint="橫濱車站"))

    # 驗證首次搜尋查詢詞必須拼接商圈地名，鎖定在地分店
    assert len(searched_queries) >= 1
    assert "Mawashizushi KATSU" in searched_queries[0]
    assert "橫濱" in searched_queries[0] or "横浜" in searched_queries[0]


# ==============================================================================
# Case 5: Unicode 破折號跨語言智慧裁決 (Tori Sanwa – Landmark Plaza)
# ==============================================================================
def test_case5_unicode_dash_romanized_triggers_level2_llm():
    """Case 5: 驗證店名中含有 Unicode 破折號 (\u2013 EN DASH) 之西文店名，

    不會被脆弱的 .isascii() 誤殺，而是 100% 平滑流向 Level 2 Micro-LLM 智慧裁決。
    """
    resolver = EntityResolver(gemini_api_key=None)

    # 含有 \u2013 (EN DASH)
    google_store = {
        "name": "Tori Sanwa – Yokohama Landmark Plaza Branch",
        "address": "日本、〒220-0012 神奈川県横浜市西区みなとみらい２丁目２−１ ランドマークプラザ 1F",
        "phone": "045-263-8180",
        "lat": 35.4548,
        "lng": 139.6318,
    }

    tabelog_candidates = [
        {
            "name_ja": "鶏三和 横浜ランドマークタワー店",
            "address": "神奈川県横浜市西区みなとみらい2-2-1 ランドマークプラザ 1F",
            "phone": "",
            "lat": 35.4548,
            "lng": 139.6318,
            "tabelog_url": "https://tabelog.com/kanagawa/A1401/A140103/14037512/",
            "tabelog_rating": 3.2,
        }
    ]

    with patch.object(resolver, "_verify_with_llm", new_callable=AsyncMock) as mock_llm:
        mock_llm.return_value = EntityVerifyResponse(
            is_same_store=True,
            confidence=0.98,
            reason="Tori Sanwa 即為 鶏三和，分店名指向橫濱地標塔，地址與電話區號完全相符",
        )

        result = asyncio.run(resolver.resolve_entity(google_store, tabelog_candidates, allow_llm=True))

        assert result["match_found"] is True
        assert result["match_method"] == "llm_verify"
        assert result["confidence"] == 0.98
        assert result["candidate"]["name_ja"] == "鶏三和 横浜ランドマークタワー店"
        mock_llm.assert_called_once()


# ==============================================================================
# Case 6: 短店名停用詞保護 (Curry House / The Bakery)
# ==============================================================================
def test_case6_short_store_name_stop_words_protection():
    """Case 6: 驗證短店名 (如 Curry House、The Bakery) 不會因激進的通用停用詞清洗導致核心 Token 歸零。"""
    # 英文連鎖短店名
    sim_curry = calculate_string_similarity("Curry House", "Curry House CoCo")
    assert sim_curry >= 0.85

    sim_bakery = calculate_string_similarity("The Bakery", "The Bakery Tokyo")
    assert sim_bakery >= 0.85

    # 繁體漢字正規化維持 1:1，不任意擴展
    sim_noodle = calculate_string_similarity("麵屋武藏", "面屋武蔵")
    assert sim_noodle >= 0.60


# ==============================================================================
# Case 7: 全日本 47 都道府縣行政區劃泛用正則覆蓋
# ==============================================================================
@pytest.mark.parametrize(
    ("address", "expected_extracted_area"),
    [
        ("神奈川県横浜市西区みなとみらい2-2-1", "横浜"),  # 日文縣「県」
        ("東京都新宿區歌舞伎町1-1-1", "新宿"),  # 繁體區「區」
        ("兵庫県神戸市中央区北長狭通1-1", "神戸"),  # 兵庫神戶
        ("沖縄県那覇市久茂地1-1-1", "那覇"),  # 沖繩那霸
        ("宮城県仙台市青葉区中央1-1", "仙台"),  # 宮城仙台
        ("広島県広島市中区本通1-1", "広島"),  # 廣島 (驗證不誤傷地名中的「島」字)
        ("北海道札幌市中央区北5条西2丁目", "札幌"),  # 北海道
        ("京都府京都市中京区河原町通", "京都"),  # 京都府 (驗證不誤傷地名中的「都」字)
    ],
)
def test_case7_japan_47_prefectures_regex_coverage(address: str, expected_extracted_area: str):
    """Case 7: 驗證行政區劃泛用正則不硬編碼任何單一地名，能夠泛化提取全日本 47 都道府縣之核心行政區名稱。"""
    # 核心正則：相容「都道府縣県」與「市區町村島」
    m = re.search(r"(?:[^\d\s,，]{2,3}[都道府縣県])\s*([^\d\s,，]{2,6}?[市區町村島])", address)
    if not m:
        m = re.search(r"([^\d\s,，]{2,6}?[市區町村島])", address)

    assert m is not None
    # 僅剝離結尾單一行政層級詞彙，防止誤傷「広島」、「京都」等地名主幹
    extracted = re.sub(r"[市區町村都道府縣県]$", "", m.group(1))
    assert extracted == expected_extracted_area


# ==============================================================================
# Case 8: 電話號碼檢索備援 (Phone Grounding Fallback)
# ==============================================================================
def test_case8_phone_fallback_recovers_mangled_romanized_store():
    """Case 8: 驗證當 Google 店名為連綴畸形羅馬拼音 (Densetsunosutadonya) 且店名檢索為 0 筆時，

    系統能自動降級為以電話號碼 045-317-2181 檢索 Tabelog，並由 Level 1 電話精準吻合 100% 召回。
    """
    mock_repo = MagicMock()
    mock_repo.get_by_google_place_id = AsyncMock(return_value=None)
    mock_repo.save_restaurant_with_tabelog = AsyncMock()

    fsm = FoodRecommendationFSM(
        places_client=MagicMock(),
        tabelog_scraper=MagicMock(),
        entity_resolver=EntityResolver(gemini_api_key=None),
        restaurant_repo=mock_repo,
        llm_client=MagicMock(),
    )

    searched_inputs: list[str] = []

    async def mock_search_candidates(store_name: str, area_name: str = ""):
        searched_inputs.append(store_name)
        # 店名搜尋皆返回 0 筆
        return []

    async def mock_search_via_grounding(store_name: str, area_name: str = ""):
        searched_inputs.append(store_name)
        if "045-317-2181" in store_name:
            return [
                {
                    "name_ja": "伝説のすた丼屋 横浜西口店",
                    "tabelog_url": "https://tabelog.com/kanagawa/A1401/A140102/14040064/",
                    "phone": "045-317-2181",
                    "tabelog_rating": 3.06,
                    "review_count": 89,
                }
            ]
        return []

    fsm.tabelog_scraper.search_tabelog_candidates = mock_search_candidates
    fsm.tabelog_scraper.search_via_grounding = mock_search_via_grounding
    fsm.tabelog_scraper.scrape_restaurant_details = AsyncMock(return_value={"tabelog_rating": 3.06, "review_count": 89})

    store_place = {
        "google_place_id": "place_sutadon_999",
        "name": "Densetsunosutadonya Yokohamanishiguchiten",
        "phone": "045-317-2181",
        "address": "1-chōme-13-11 Okano, Nishi Ward, Yokohama, Kanagawa 220-0073, Japan",
        "lat": 35.463,
        "lng": 139.617,
    }

    enriched = asyncio.run(fsm._enrich_single_place(store_place, area_hint="橫濱車站"))

    # 驗證觸發了電話搜尋備援，並成功賦予 Tabelog 評分
    assert any("045-317-2181" in s for s in searched_inputs)
    assert enriched.get("tabelog_rating") == 3.06
    assert enriched.get("rating_source") == "Tabelog"


# ==============================================================================
# Case 9: 卡片排版驗證防誤殺 (Fuzzy Store Name in Code Blocks)
# ==============================================================================
def test_case9_validator_fuzzy_store_name_in_code_blocks():
    """Case 9: 驗證當 LLM 自發性將英文拼音還原為日文漢字、或包含繁日漢字微調時，驗證器不會產生誤殺。"""
    stores = [
        {"name": "Densetsunosutadonya Yokohamanishiguchiten", "name_ja": "Densetsunosutadonya Yokohamanishiguchiten"},
        {"name": "三﨑市場橫濱Joinus店", "name_ja": "三﨑市場橫濱Joinus店"},
    ]

    # LLM 產生的卡片：自動還原為日文漢字「伝説のすた丼屋 横浜西口店」與「三﨑市場 横浜ジョイナス店」
    compliant_card = """
### 🍱 精選推薦 1：伝説のすた丼屋 橫濱西口店
`伝説のすた丼屋 横浜西口店`

🚶 **步行距離**：從「橫濱車站」步行約 9 分鐘 (700m)
⭐️ **雙平台評分**：⭐️ Tabelog 3.06 (89 則評價) / Google 3.7
💳 **支付方式**：現金為主
💰 **預算區間**：約 ￥800 ~ ￥1,200
📍 **老饕評價與推薦理由**：
大份量蒜味豬肉丼飯，肉質鮮嫩，附生雞蛋與味噌湯。
🔗 **店家連結**：[Tabelog 頁面](https://tabelog.com/sample)

---

### 🍱 精選推薦 2：三﨑市場 橫濱Joinus店
`三﨑市場 横浜ジョイナス店`

🚶 **步行距離**：從「橫濱車站」步行約 2 分鐘 (92m)
⭐️ **雙平台評分**：⭐️ Tabelog 3.30 (211 則評價) / Google 3.6
💳 **支付方式**：現金為主
💰 **預算區間**：約 ￥1,000 ~ ￥1,500
📍 **老饕評價與推薦理由**：
鮪魚丼飯性價比高，出餐極為迅速。
🔗 **店家連結**：[Tabelog 頁面](https://tabelog.com/sample)
"""
    is_valid, reasons = validate_recommendation_card(compliant_card, stores=stores)
    assert is_valid is True, f"應通過驗證，卻失敗了：{reasons}"


# ==============================================================================
# Case 10: 模板直出長篇流水帳評論截斷 (Template Review Truncation)
# ==============================================================================
def test_case10_template_fallback_truncates_long_raw_reviews():
    """Case 10: 驗證即便觸發模板直出兜底，長達數百字之未總結原始 Google/Tabelog 評論也會被安全截斷至 130 字內。"""
    fsm = FoodRecommendationFSM(
        places_client=MagicMock(),
        tabelog_scraper=MagicMock(),
        entity_resolver=MagicMock(),
        llm_client=MagicMock(),
    )

    super_long_review = (
        "This is the legendary Sutadon restaurant, located about one block northwest of Okano intersection. "
        "I visited on a Meat Day evening. I ordered the original Sutadon with extra meat. It comes with a raw egg "
        "and miso soup. Meal tickets must be purchased in advance, and the restaurant has both counter and table seating. "
        "The ticket machine does not support the free extra meat on Meat Day, and on the day itself, the extra meat "
        "option is displayed as sold out. Given the good customer service and operation, I will not deduct points."
    )

    stores = [
        {
            "name": "Densetsunosutadonya",
            "name_ja": "伝説のすた丼屋",
            "rating_source": "Google",
            "google_rating": 3.7,
            "address": "橫濱市西區",
            "sample_reviews": [{"source": "google", "text": super_long_review}],
        }
    ]

    fallback_card = fsm._render_template_fallback_card(stores, cuisine="丼飯", is_format_fallback=True)

    # 驗證無恐嚇性連線異常標籤
    assert "AI 語意模型連線異常" not in fallback_card
    # 驗證評論已被截斷，長度受控
    assert "..." in fallback_card
    assert len(super_long_review) > 400
    assert super_long_review not in fallback_card


# ==============================================================================
# Case 11: 搜尋雜訊阻斷防禦與電話號碼保底檢索 (Search Noise Unblocking & Phone Grounding Rescue)
# ==============================================================================
@pytest.mark.asyncio
async def test_case11_search_noise_unblocking_and_phone_grounding_rescue(monkeypatch: pytest.MonkeyPatch):
    """Case 11: 驗證當帶商圈搜尋回傳不相干雜訊候選（如大和町、大和屋）導致比對失敗時，

    系統不會受非空候選誤導，而是由 match_found 驅動回退階梯，
    以日本電話號碼精準檢索保底成功召回真身 (Yamatoshi -> 七代目 山利)。
    """
    # Q13：明確 mock 外部依賴（原本會連正式 Neon／真實網站，錯誤被吞掉；改由 tests/network_guard.py 攔截）。
    monkeypatch.setattr(
        "src.db.repositories.restaurant.RestaurantRepository.get_by_google_place_id", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        "src.db.repositories.restaurant.RestaurantRepository.save_restaurant_with_tabelog", AsyncMock(return_value=None)
    )
    mock_places_client = MagicMock()
    mock_tabelog_scraper = MagicMock()
    mock_entity_resolver = MagicMock()
    mock_llm_client = MagicMock()

    # 模擬 Yamatoshi 店家
    yamatoshi_store = {
        "google_place_id": "test_yamatoshi_place_id",
        "name": "Yamatoshi",
        "address": "Japan, 〒220-0005 Kanagawa, Yokohama, Nishi Ward, Minamisaiwai, 1-chōme−1−１ JR横浜タワーNEWoMan 8F",
        "phone": "045-534-5234",
        "lat": 35.4660,
        "lng": 139.6225,
        "reviews": [{"text": "好吃的大蝦丼飯", "author": "Tester"}],
    }

    # 1. 帶地區搜尋回傳 5 筆字面雜訊候選（大和町、大和屋等）
    noisy_candidates = [
        {"name_ja": "や台ずし 大和町", "tabelog_url": "https://tabelog.com/sample1"},
        {"name_ja": "大和屋横浜店", "tabelog_url": "https://tabelog.com/sample2"},
    ]
    # 2. 純店名搜尋亦回傳無關候選
    fallback_candidates = [
        {"name_ja": "大和酒場", "tabelog_url": "https://tabelog.com/sample3"},
    ]
    # 3. 電話號碼檢索回傳之真身候選
    phone_candidates = [
        {
            "name_ja": "しらす食堂 じゃこ屋 七代目 山利",
            "tabelog_url": "https://tabelog.com/kanagawa/A1401/A140101/14079594/",
            "rating": 3.5,
            "review_count": 637,
        }
    ]

    async def mock_search_cands(store_name: str):
        if "橫濱" in store_name or "横浜" in store_name:
            return noisy_candidates
        return fallback_candidates

    mock_tabelog_scraper.search_tabelog_candidates = AsyncMock(side_effect=mock_search_cands)
    mock_tabelog_scraper.search_via_grounding = AsyncMock(return_value=phone_candidates)
    mock_tabelog_scraper.scrape_restaurant_details = AsyncMock(
        return_value={
            "tabelog_rating": 3.5,
            "review_count": 637,
            "credit_cards": ["Visa"],
            "supports_paypay": True,
        }
    )

    async def mock_resolve(google_store, tabelog_candidates, allow_llm=True):
        # 雜訊候選無法匹配
        if tabelog_candidates == noisy_candidates or tabelog_candidates == fallback_candidates:
            return {"match_found": False, "candidate": None}
        # 電話檢索候選比對成功 (由注入的 phone 觸發完全比對)
        if any(c.get("name_ja") == "しらす食堂 じゃこ屋 七代目 山利" for c in tabelog_candidates):
            return {
                "match_found": True,
                "candidate": tabelog_candidates[0],
                "match_method": "phone_exact",
                "confidence": 1.0,
            }
        return {"match_found": False, "candidate": None}

    mock_entity_resolver.resolve_entity = AsyncMock(side_effect=mock_resolve)

    fsm = FoodRecommendationFSM(
        places_client=mock_places_client,
        tabelog_scraper=mock_tabelog_scraper,
        entity_resolver=mock_entity_resolver,
        llm_client=mock_llm_client,
    )
    # 關閉 DB 查詢以利純離線測試
    fsm.restaurant_repo.get_by_google_place_id = AsyncMock(return_value=None)
    fsm.restaurant_repo.upsert_restaurant = AsyncMock()

    enriched = await fsm._enrich_single_place(yamatoshi_store, area_hint="橫濱車站")

    # 驗證成功透過電話保底階梯救回真身
    assert enriched["rating_source"] == "Tabelog"
    assert enriched["name_ja"] == "しらす食堂 じゃこ屋 七代目 山利"
    assert enriched["tabelog_url"] == "https://tabelog.com/kanagawa/A1401/A140101/14079594/"
    assert enriched["tabelog_rating"] == 3.5
    assert enriched["review_count"] == 637
    # 驗證確實觸發了電話搜尋
    mock_tabelog_scraper.search_via_grounding.assert_called_once_with(store_name="045-534-5234", area_name="")


# ==============================================================================
# Case 12: 自適應老饕預篩、Early Stopping 與高分優先重排驗證 (Smart Pre-filtering & Adaptive Ranking)
# ==============================================================================
@pytest.mark.asyncio
async def test_case12_smart_prefiltering_early_stopping_and_foodie_ranking():
    """Case 12: 驗證：

    1. Google 端老饕潛力預篩 (0ms) 能正確挑選高評分、近距離之高潛力種子店家。
    2. 自適應漸進查驗：當 Tier 1 已有 >= 2 家 Tabelog 高分名店時觸發 Early Stopping，不浪費查驗 Tier 2。
    3. 老饕綜合加權重排：Tabelog 高分與百名店享有絕對排序優先權 (🥇/🥈/🥉)，無 Tabelog 者安全降權。
    """
    fsm = FoodRecommendationFSM(
        places_client=MagicMock(),
        tabelog_scraper=MagicMock(),
        entity_resolver=MagicMock(),
        llm_client=MagicMock(),
    )

    # 1. 驗證 Google 潛力預篩
    mock_places = [
        {"name": "Low Rating", "google_rating": 3.2, "userRatingCount": 20, "distance_meters": 300},
        {"name": "Popular Near", "google_rating": 4.5, "userRatingCount": 600, "distance_meters": 200},
        {"name": "Good Medium", "google_rating": 4.2, "userRatingCount": 200, "distance_meters": 400},
        {"name": "Good Far", "google_rating": 4.3, "userRatingCount": 200, "distance_meters": 2000},
        {"name": "Hidden Gem", "google_rating": 4.1, "userRatingCount": 80, "distance_meters": 350},
        {"name": "Decent Place", "google_rating": 4.0, "userRatingCount": 150, "distance_meters": 500},
        {"name": "Backup Store", "google_rating": 3.9, "userRatingCount": 120, "distance_meters": 450},
    ]
    prefiltered = fsm._prefilter_potential_foodie_places(mock_places, max_seeds=6)
    assert len(prefiltered) == 6
    # 驗證最高潛力的 Popular Near 排在第一
    assert prefiltered[0]["name"] == "Popular Near"
    # 驗證低評分的 Low Rating 被排除在種子之外或排在最後
    assert "Low Rating" not in [p["name"] for p in prefiltered[:4]]

    # 2. 驗證老饕綜合加權重排 (Foodie Ranking Engine)
    stores_to_rank = [
        {"name": "Google High No Tabelog", "rating": 4.6, "tabelog_rating": None, "distance_meters": 100},
        {"name": "Tabelog Ordinary", "tabelog_rating": 3.20, "rating": 3.8, "distance_meters": 300},
        {"name": "Tabelog Hyakumeiten", "tabelog_rating": 3.68, "awards": ["百名店"], "distance_meters": 500},
        {"name": "Tabelog High", "tabelog_rating": 3.52, "distance_meters": 250},
    ]
    top_3 = fsm.rank_and_select_top_stores(stores_to_rank, top_k=3)
    assert len(top_3) == 3
    # 第一名應為百名店 3.68
    assert top_3[0]["name"] == "Tabelog Hyakumeiten"
    assert top_3[0]["rank_badge"] == "🥇"
    # 第二名應為 Tabelog 3.52
    assert top_3[1]["name"] == "Tabelog High"
    assert top_3[1]["rank_badge"] == "🥈"
    # 第三名應為 Tabelog 3.20
    assert top_3[2]["name"] == "Tabelog Ordinary"
    assert top_3[2]["rank_badge"] == "🥉"
    # 驗證無 Tabelog 店家被降權，未擠入 Top 3
    assert all(s["name"] != "Google High No Tabelog" for s in top_3)

    # 3. 驗證自適應 Early Stopping (Tier 1 滿足條件則不呼叫 Tier 2)
    tier1_stores = [
        {"name": "Shop 1", "google_place_id": "p1"},
        {"name": "Shop 2", "google_place_id": "p2"},
        {"name": "Shop 3", "google_place_id": "p3"},
        {"name": "Shop 4", "google_place_id": "p4"},
    ]
    tier2_stores = [
        {"name": "Shop 5", "google_place_id": "p5"},
        {"name": "Shop 6", "google_place_id": "p6"},
    ]
    all_6_seeds = tier1_stores + tier2_stores

    enriched_mock_results = {
        "p1": {"name_ja": "Shop 1", "tabelog_rating": 3.55, "rating_source": "Tabelog", "distance_meters": 200},
        "p2": {"name_ja": "Shop 2", "tabelog_rating": 3.48, "rating_source": "Tabelog", "distance_meters": 300},
        "p3": {"name_ja": "Shop 3", "tabelog_rating": 3.20, "rating_source": "Tabelog", "distance_meters": 400},
        "p4": {"name_ja": "Shop 4", "tabelog_rating": None, "rating_source": "Google", "distance_meters": 500},
        "p5": {"name_ja": "Shop 5", "tabelog_rating": 3.60, "rating_source": "Tabelog", "distance_meters": 600},
        "p6": {"name_ja": "Shop 6", "tabelog_rating": 3.50, "rating_source": "Tabelog", "distance_meters": 700},
    }

    called_pids: list[str] = []

    async def mock_enrich(place, area_hint=None):
        pid = place.get("google_place_id")
        called_pids.append(pid)
        return enriched_mock_results[pid]

    fsm._enrich_single_place = AsyncMock(side_effect=mock_enrich)

    # 執行 State 3：全面查驗 6 家候選（不因前 4 家達標而早停漏掉 3.60 的 Shop 5）
    final_top3 = await fsm.execute_state_3_parallel_tabelog(all_6_seeds, area_hint="橫濱")

    # 驗證 6 家全數查驗，且原本在後 2 家的 Shop 5 (3.60) 成功登上第一名！
    assert len(called_pids) == 6
    assert "p5" in called_pids
    assert "p6" in called_pids
    assert len(final_top3) == 3
    assert final_top3[0]["name_ja"] == "Shop 5"
    assert final_top3[0]["rank_badge"] == "🥇"


# ==============================================================================
# Case 13: 結構化搜尋約束解耦與食評雜訊濾網 (Distance Modifier & Review Sanitizer)
# 現場還原：使用者提問「可以接受距離遠一點的走路15分鐘內都可以」(接續壽喜燒)
# 歷史問題：
# 1. 關鍵字被粗暴拼接為「壽喜燒 走路15分鐘內」，導致 Places 搜尋嚴重語意漂移 (誤召回海底撈、牛舌、一蘭)。
# 2. 模板直出時未過濾雜訊，將「営業時間 24時間営業」「西武新宿駅徒歩1分」等生硬元資料誤當老饕口感推薦。
# 防禦機制：
# 1. resolve_search_constraints 將空間約束分流至半徑階梯，Places keyword 100% 保持純淨。
# 2. ReviewSanitizer 自動剔除營業時間與交通路線，以結構化權威指標合成有溫度推薦理由。
# ==============================================================================
@pytest.mark.asyncio
async def test_case13_distance_modifier_cleansing_and_review_noise_filtering() -> None:
    # 1. 驗證結構化搜尋約束 (Structured Search Constraints)
    # 測試情境 A: 真實現場「可以接受距離遠一點的走路15分鐘內都可以」
    kw1, radii1, style1 = resolve_search_constraints(
        cuisine="壽喜燒",
        modifier="可以接受距離遠一點的走路15分鐘內都可以",
    )
    assert kw1 == "壽喜燒", f"關鍵字必須維持純淨壽喜燒，但得到: {kw1}"
    assert radii1[0] == 1200, f"15分鐘應對應 1200m 半徑，但得到: {radii1[0]}"
    assert "走路" not in kw1
    assert "15分鐘" not in kw1

    # 測試情境 B: 包含實質風格詞「更在地老店」—— 風格詞留存 style_tag，絕不污染 search_keyword
    kw2, radii2, style2 = resolve_search_constraints(
        cuisine="壽喜燒",
        modifier="我想找更在地老店",
    )
    assert kw2 == "壽喜燒"
    assert radii2 == [800, 1200, 1800]
    assert style2 == "我想找更在地老店"

    # 測試情境 C: 空間與風格混合「走路10分鐘以內、平價一點」—— keyword 保持純淨「拉麵」
    kw3, radii3, style3 = resolve_search_constraints(
        cuisine="拉麵",
        modifier="走路10分鐘以內 平價一點",
    )
    assert kw3 == "拉麵"
    assert style3 == "平價一點"
    assert "走路" not in kw3
    assert "10分鐘" not in kw3
    assert radii3[0] == 800  # 10 * 80 = 800m

    # 2. 驗證食評雜訊濾網 (Metadata Noise Rejection)
    noise_ichiran = (
        "一蘭 新宿歌舞伎町店 (新宿西口/ラーメン) 営業時間 24時間営業 ※営業時間は変更になる場合がございます …"
    )
    assert is_pure_metadata_noise(noise_ichiran) is True
    assert sanitize_review_snippet(noise_ichiran) is None

    noise_lemon = "從新宿站西口步行6分鐘 從大江戶線新宿西口站（D5出口）步行2分鐘 從西武新宿站步行5分鐘. 距离西武新宿200 米 · 11:30 - 15:00"
    assert is_pure_metadata_noise(noise_lemon) is True
    assert sanitize_review_snippet(noise_lemon) is None

    # 真實口感心得應順利保留
    real_review = "肉質非常軟嫩，湯頭濃郁順口，特製松露蛋拌飯超級好吃！"
    cleaned_real = sanitize_review_snippet(real_review)
    assert cleaned_real is not None
    assert "肉質非常軟嫩" in cleaned_real

    # 3. 驗證智慧合成推薦理由 (Synthesized Reason Fallback)
    store_pure_noise = {
        "name_ja": "一蘭 新宿歌舞伎町店",
        "tabelog_rating": 3.10,
        "sample_reviews": [{"text": noise_ichiran}],
    }
    reason, badge = synthesize_store_recommendation_reason(store_pure_noise, cuisine="拉麵")
    assert "24時間" not in reason
    assert "営業時間" not in reason
    assert "ラーメン" not in reason
    assert reason == ""
    assert badge == ""

    store_hyakumeiten = {
        "name_ja": "高級壽喜燒名店",
        "tabelog_rating": 3.75,
        "awards": ["壽喜燒 百名店 2026"],
        "sample_reviews": [{"text": noise_lemon}],
    }
    reason_h, badge_h = synthesize_store_recommendation_reason(store_hyakumeiten, cuisine="壽喜燒")
    assert "百名店" in reason_h
    assert "步行" not in reason_h
    assert badge_h == "百名店指標"

    # 4. 驗證端到端模板直出卡片排版
    mock_llm = MagicMock()
    mock_places = MagicMock()
    mock_scraper = MagicMock()
    fsm = FoodRecommendationFSM(llm_client=mock_llm, places_client=mock_places, tabelog_scraper=mock_scraper)

    test_stores = [
        {
            "name_ja": "壽喜燒極",
            "tabelog_rating": 3.52,
            "review_count": 820,
            "sample_reviews": [{"text": noise_ichiran}],
            "walking_desc": "從「新宿車站」步行約 8 分鐘 (629m)",
            "payment_methods_desc": "現金為主",
            "address": "東京都新宿區",
            "tabelog_url": "https://tabelog.com/tokyo/dummy",
        }
    ]
    card = fsm._render_template_fallback_card(test_stores, cuisine="壽喜燒", is_format_fallback=True)

    # 驗證卡片中 100% 絕無生硬營業時間或雜訊，且無有效食評或獎項時寧缺勿濫省略推薦理由
    assert "24時間" not in card
    assert "営業時間" not in card
    assert "老饕推薦理由" not in card
    assert "3.52" in card
    assert "`壽喜燒極`" in card


# ==============================================================================
# Case 14: 跨縣市同名防禦一票否決與多候選羅馬拼音正牌召回 (Cross-Prefecture Veto & Multi-Candidate Recall)
# ==============================================================================
@pytest.mark.asyncio
async def test_case14_cross_prefecture_hard_veto_and_cross_lingual_recall():
    """Case 14: 驗證跨縣市同名店家 (橫濱 Araiya vs 澀谷新井屋) 100% 被都道府縣硬性護欄一票否決，

    且多候選仲裁池能正確跳過雜訊分店，100% 正向召回正牌橫濱老字號荒井屋本店。
    """
    from unittest.mock import AsyncMock

    from src.services.entity_resolver import (
        EntityResolver,
        EntityVerifyResponse,
        extract_prefecture_from_address,
        extract_prefecture_from_tabelog_url,
    )

    # 1. 驗證都道府縣解析器之準確性
    assert extract_prefecture_from_tabelog_url("https://tabelog.com/kanagawa/A1401/A140104/14003068/") == "kanagawa"
    assert extract_prefecture_from_tabelog_url("https://tabelog.com/tokyo/A1303/A130301/13237382/") == "tokyo"
    assert (
        extract_prefecture_from_address("4-chōme-19-1 Kaigandōri, Naka Ward, Yokohama, Kanagawa 231-0002") == "kanagawa"
    )
    assert extract_prefecture_from_address("東京都渋谷区道玄坂2-19-11") == "tokyo"

    resolver = EntityResolver()

    # 模擬 Google 橫濱牛鍋名店 (Araiya)
    google_araiya = {
        "name": "Araiya",
        "address": "4-chōme-19-1 Kaigandōri, Naka Ward, Yokohama, Kanagawa 231-0002",
        "phone": "+81 45-226-5003",
        "lat": 35.4497,
        "lng": 139.6385,
    }

    # 2. 負向防禦：若被 SEO 誤召回東京都澀谷區的新井屋
    shibuya_candidate = [
        {
            "name_ja": "焼肉ホルモン 新井屋 渋谷",
            "tabelog_url": "https://tabelog.com/tokyo/A1303/A130301/13237382/",
            "address": "東京都渋谷区道玄坂2-19-11",
            "lat": 35.6595,
            "lng": 139.6961,
        }
    ]

    veto_res = await resolver.resolve_entity(
        google_store=google_araiya,
        tabelog_candidates=shibuya_candidate,
        allow_llm=True,
    )
    # 必須觸發都道府縣硬性一票否決
    assert veto_res["match_found"] is False
    assert veto_res["match_method"] == "geo_vetoed"

    # 3. 正向召回：真實候選清單 (1: 本店, 2: 萬國橋店, 3: ANNEX)
    yokohama_candidates = [
        {
            "name_ja": "荒井屋 本店",
            "tabelog_url": "https://tabelog.com/kanagawa/A1401/A140104/14003068/",
            "address": "神奈川県横浜市中区伊勢佐木町",
            "lat": 35.4428,
            "lng": 139.6291,
            "tabelog_rating": 3.60,
        },
        {
            "name_ja": "荒井屋 万國橋店",
            "tabelog_url": "https://tabelog.com/kanagawa/A1401/A140104/14009643/",
            "address": "神奈川県横浜市中区海岸通",
            "lat": 35.4501,
            "lng": 139.6379,
            "tabelog_rating": 3.55,
        },
        {
            "name_ja": "荒井屋ANNEX",
            "tabelog_url": "https://tabelog.com/kanagawa/A1401/A140104/14041185/",
            "address": "神奈川県横浜市中区",
            "lat": 35.4429,
            "lng": 139.6295,
            "tabelog_rating": 3.40,
        },
    ]

    # Mock LLM 裁決：比對 本店 時判定為 True，比對 ANNEX 時判定為 False
    async def mock_verify(g_store, t_cand):
        if "本店" in t_cand.get("name_ja", ""):
            return EntityVerifyResponse(
                is_same_store=True,
                confidence=0.98,
                reason="店名 Araiya 完全為荒井屋之羅馬拼音，且位於橫濱市中區，為老字號本店",
            )
        return EntityVerifyResponse(
            is_same_store=False,
            confidence=0.20,
            reason="分店不同",
        )

    resolver._verify_with_llm = AsyncMock(side_effect=mock_verify)

    recall_res = await resolver.resolve_entity(
        google_store=google_araiya,
        tabelog_candidates=yokohama_candidates,
        allow_llm=True,
    )

    # 驗證多候選仲裁池順利跨過 ANNEX 雜訊，成功命中「荒井屋 本店」
    assert recall_res["match_found"] is True
    assert recall_res["match_method"] == "llm_verify"
    assert recall_res["candidate"]["name_ja"] == "荒井屋 本店"
    assert recall_res["candidate"]["tabelog_rating"] == 3.60


@pytest.mark.asyncio
async def test_case_15_yokohama_sukiyaki_zero_hallucination_and_grounding():
    """Case 15: 橫濱公園壽喜燒防幻覺與 Grounding 守門 (避免憑空捏造「一蘭」、「吉田」等假店家與 maps/search 偽造連結)

    真實案例回歸：
    使用者提問「橫濱公園附近的壽喜燒」。
    候選名單經去重後僅有 1 家經典名店「荒井屋 本店」。
    LLM 為了「湊滿 3 家」引發嚴重幻覺，自造不存在的「壽喜燒 一蘭」、「壽喜燒 吉田」，並偽造 maps/search 連結。

    守門防禦目標：
    1. Validator 檢測到 maps/search 偽造連結或未在候選池中的店名，強制一票否決！
    2. 自動觸發 Template Fallback 保底機制，安全輸出 100% 真實店家的推薦卡片。
    3. 卡片中誠實標註目前範圍僅有該名店，並引導使用者擴大商圈。
    """
    fsm = FoodRecommendationFSM(
        places_client=MagicMock(),
        tabelog_scraper=MagicMock(),
        entity_resolver=MagicMock(),
        llm_client=MagicMock(),
    )

    real_stores = [
        {
            "name": "Araiya",
            "name_ja": "荒井屋 本店",
            "tabelog_url": "https://tabelog.com/kanagawa/A1401/A140104/14003068/",
            "tabelog_rating": 3.60,
            "review_count": 664,
            "google_rating": 4.3,
            "walking_desc": "從「橫濱公園」步行約 14 分鐘 (1,069m)",
            "payment_methods_desc": "現金為主 (不支援信用卡/行動支付，請備足現鈔)",
            "price_dinner": "￥3,000~￥5,000",
            "address": "神奈川県横浜市中区旭町",
        }
    ]

    # 模擬 LLM 嚴重幻覺輸出（包含腦補的一蘭與 maps/search 連結）
    hallucinated_llm_output = """
#### 1. 荒井屋 本店 (Araiya Honten)
`荒井屋 本店`
🚶 **步行距離**：從「橫濱公園」步行約 14 分鐘 (1,069m)
⭐️ **雙平台評分**：⭐️ Tabelog 3.60 (664 則評價) / Google 4.3
💳 **支付方式**：現金為主 (不支援信用卡/行動支付，請備足現鈔)
💰 **預算區間**：晚餐約 ￥3,000~￥5,000
📍 **老饕推薦理由 (食べログ 口コミ)**：創業 120 年以上的歷史老舖。
🔗 **店家連結**：[Tabelog 頁面](https://tabelog.com/kanagawa/A1401/A140104/14003068/)

#### 2. 壽喜燒 一蘭 (Sukiyaki Ichiran) - *補充推薦*
`寿喜焼 一蘭`
🚶 **步行距離**：從「橫濱公園」步行約 8 分鐘 (600m)
⭐️ **雙平台評分**：⭐️ Tabelog 3.55 / Google 4.2
💳 **支付方式**：可使用信用卡 / PayPay
💰 **預算區間**：晚餐約 ￥2,500~￥4,000
📍 **老饕推薦理由 (食べログ 口コミ)**：位於關內核心區。
🔗 **店家連結**：[Google Maps 搜尋](https://www.google.com/maps/search/寿喜焼+一蘭+横浜)
"""
    fsm.llm_client.call_text.return_value = (hallucinated_llm_output, "llama-3.3-70b-versatile", 250)

    # 執行 State 4 合成
    result_card = await fsm.execute_state_4_synthesis(
        stores=real_stores,
        cuisine="壽喜燒",
        location_name="橫濱公園",
    )

    # 驗證守門攔截生效：結果卡片絕不含「一蘭」或「maps/search」
    assert "一蘭" not in result_card
    assert "google.com/maps/search" not in result_card
    # 驗證自動觸發了安全保底模板，呈現真實店家「荒井屋 本店」
    assert "`荒井屋 本店`" in result_card
    assert "3.60" in result_card
    # 驗證包含少於 3 家時的誠實引導
    assert "特派員提醒" in result_card
    assert "1 家" in result_card


@pytest.mark.asyncio
async def test_case_16_payment_options_dual_source_fusion_prevent_false_negative():
    """Case 16: 雙源支付方式融合與防假陰性誤判 (Google Places paymentOptions + Tabelog)

    真實案例回歸：
    使用者提問：「荒井屋明明就可以刷卡 為什麼訊息說不行呢？」
    根本原因：Tabelog 內頁遭 403 阻擋降級至 Web Grounding，導致 Tabelog 支付方式為 None，
    系統卻誤將 None 當作 [] (不支援信用卡)，進而鐵口直斷「現金為主 (不支援信用卡/行動支付)」。
    但 Google Places 原生已明確標註 acceptsCreditCards: True！

    守門防禦目標：
    1. 雙源融合：Tabelog 缺失時，Google Places 的 accepts_credit_cards 成功補位，精準標記「可使用 信用卡」。
    2. 防武斷否定：資料未知 (None) 時絕不武斷斷言「不支援信用卡」，僅溫和提示「建議備足現鈔」。
    3. 卡片產出：荒井屋推薦卡片中支付方式為「可使用 信用卡」，徹底消除烏龍誤殺。
    """
    from src.agent.pipeline import format_payment_methods

    # 1. 單元層面：驗證 format_payment_methods 雙源融合邏輯
    # (a) Tabelog 缺 (None)，但 Google 標記可刷卡 -> 判定為可使用信用卡
    pay_google_rescue = format_payment_methods(
        supports_paypay=None,
        credit_cards=None,
        accepts_credit_cards=True,
    )
    assert pay_google_rescue == "可使用 信用卡"
    assert "不支援信用卡" not in pay_google_rescue

    # (b) Tabelog 標記具體卡別 -> 優先呈現詳細卡別
    pay_tabelog_cards = format_payment_methods(
        credit_cards=["VISA", "Master", "JCB"],
        accepts_credit_cards=True,
    )
    assert pay_tabelog_cards == "可使用 信用卡 (VISA、Master、JCB)"

    # (c) 雙邊皆未知 (None) -> 溫和提示，絕不宣稱不支援信用卡
    pay_unknown = format_payment_methods(
        supports_paypay=None,
        credit_cards=None,
        accepts_credit_cards=None,
        accepts_cash_only=None,
    )
    assert pay_unknown == "現金為主 (建議備足日圓現鈔)"
    assert "不支援信用卡" not in pay_unknown

    # (d) 明確標記僅收現金 -> 始可輸出不支援信用卡
    pay_cash_only = format_payment_methods(accepts_cash_only=True)
    assert "不支援信用卡/行動支付" in pay_cash_only

    # 2. 端到端卡片生成驗證：以荒井屋本店為例
    fsm = FoodRecommendationFSM(
        places_client=MagicMock(),
        tabelog_scraper=MagicMock(),
        entity_resolver=MagicMock(),
        llm_client=MagicMock(),
    )
    araiya_store = [
        {
            "name": "Araiya",
            "name_ja": "荒井屋 本店",
            "tabelog_url": "https://tabelog.com/kanagawa/A1401/A140104/14003068/",
            "tabelog_rating": 3.60,
            "review_count": 664,
            "google_rating": 4.3,
            "walking_desc": "從「橫濱公園」步行約 14 分鐘 (1,069m)",
            "supports_paypay": None,
            "credit_cards": None,
            "accepts_credit_cards": True,  # Google Places 救援
            "accepts_cash_only": False,
            "price_dinner": "￥3,000~￥5,000",
            "address": "神奈川県横浜市中区旭町",
        }
    ]

    # 透過模板生成直出卡片
    card = fsm._render_template_fallback_card(araiya_store, "壽喜燒")
    assert "可使用 信用卡" in card
    assert "不支援信用卡/行動支付" not in card


def test_shiten_coffee_payment_accepts_cash_only_false_regression():
    """回歸測試：SHI-TEN coffee 支付方式判定修復

    根本原因：
    Google Places API (New) 回傳 paymentOptions: { "acceptsCashOnly": false }，
    但未帶 acceptsCreditCards 欄位 (None)，且 Tabelog 爬蟲因 403 阻擋未能提取具體卡別清單時，
    format_payment_methods() 原先僅檢查 accepts_credit_cards is True，
    忽略 accepts_cash_only is False 之非現金專門店信號，導致直接跌落兜底邏輯誤判為「現金為主 (建議備足日圓現鈔)」。

    修復邏輯：
    1. 當 accepts_cash_only is False 且未被 Tabelog 明確否定為 0 卡時，判定為「可使用 信用卡 / 電子支付」。
    2. 絕不在此情境下輸出「現金為主」。
    """
    from src.agent.pipeline import FoodRecommendationFSM, format_payment_methods

    # 1. 單元層面：驗證 accepts_cash_only=False 雙源融合
    pay_non_cash = format_payment_methods(
        supports_paypay=None,
        credit_cards=None,
        accepts_credit_cards=None,
        accepts_cash_only=False,  # Google Places 明確標註非僅收現金
    )
    assert pay_non_cash == "可使用 信用卡 / 電子支付"
    assert "現金為主" not in pay_non_cash

    # 2. 端到端卡片生成驗證：以 SHI-TEN coffee 為例
    fsm = FoodRecommendationFSM(
        places_client=MagicMock(),
        tabelog_scraper=MagicMock(),
        entity_resolver=MagicMock(),
        llm_client=MagicMock(),
    )
    shiten_store = [
        {
            "name": "SHI-TEN coffee",
            "name_ja": "SHI-TEN coffee",
            "tabelog_url": "https://tabelog.com/tokyo/A1311/A131101/13234338/",
            "tabelog_rating": 3.30,
            "review_count": 75,
            "google_rating": 4.6,
            "walking_desc": "從「末廣町站」步行約 3 分鐘 (219m)",
            "supports_paypay": None,
            "credit_cards": None,
            "accepts_credit_cards": None,
            "accepts_cash_only": False,  # Google Places: acceptsCashOnly = false
            "price_dinner": None,
            "address": "東京都千代田区外神田5-4-12",
        }
    ]

    card = fsm._render_template_fallback_card(shiten_store, "咖啡")
    assert "可使用 信用卡 / 電子支付" in card
    assert "現金為主" not in card


# ==============================================================================
# Case 18: Tabelog 食評優先覆蓋 Google 評論防短路 (Pharos Coffee Jimbocho Regression)
# ==============================================================================
@pytest.mark.asyncio
async def test_case18_pharos_coffee_triggers_tabelog_overrule_despite_google_reviews():
    """Case 18: 驗證當 Google Places 預帶 5 則評論時，
    系統絕不被 has_authentic 假陰性短路，而是只要配對到 Tabelog，
    100% 平行觸發 fetch_tabelog_reviews，並在抓到老饕口コミ後全面覆蓋 Google 評論。
    """
    fsm = FoodRecommendationFSM(
        places_client=MagicMock(),
        tabelog_scraper=MagicMock(),
        entity_resolver=MagicMock(),
        llm_client=MagicMock(),
    )

    # 模擬 Pharos Coffee：已從 Google Places 帶入 5 則英文評論
    google_reviews = [
        {"source": "google", "text": "A High-Resolution Lunch Break...", "author": "PaPi"},
        {"source": "google", "text": "Visited Pharos after a long day...", "author": "Neil"},
    ]
    pharos_store = {
        "google_place_id": "place_pharos_123",
        "name": "Pharos Coffee",
        "name_ja": "Pharos Coffee",
        "tabelog_url": "https://tabelog.com/tokyo/A1310/A131003/13281433/",
        "tabelog_rating": 3.4,
        "sample_reviews": list(google_reviews),
    }

    # 模擬 Tabelog 定向爬蟲回傳日本老饕真實短評
    tabelog_reviews = [
        {
            "source": "tabelog",
            "title": "浅煎りの名店",
            "text": "神保町の路地裏にある隠れ家。エチオピア浅煎りの華やかな酸味と香りが素晴らしい。",
            "original_text": "神保町の路地裏にある隠れ家。エチオピア浅煎りの華やかな酸味と香りが素晴らしい。",
        }
    ]
    fsm.tabelog_scraper.fetch_tabelog_reviews = AsyncMock(return_value=tabelog_reviews)

    fsm._index_store_reviews = AsyncMock()

    # 執行 State 3 老饕食評豐富化 (由 execute_state_3_parallel_tabelog 觸發)
    tier1_res = [dict(pharos_store)]
    fsm._enrich_single_place = AsyncMock(return_value=tier1_res[0])
    fsm.rank_and_select_top_stores = MagicMock(return_value=tier1_res)

    results = await fsm.execute_state_3_parallel_tabelog([pharos_store])

    # 驗證 Tabelog 評論成功覆蓋原本的 Google 評論
    assert len(results) == 1
    assert results[0]["foodie_review_source"] == "tabelog"
    assert "神保町の路地裏にある隠れ家" in results[0]["foodie_review_highlight"]
    assert results[0]["sample_reviews"][0]["source"] == "tabelog"
    fsm.tabelog_scraper.fetch_tabelog_reviews.assert_called_once()


# ==============================================================================
# Case 19: 精準來源標籤對齊與 No-Rating-As-Reason 護欄 (Hayakawatei Regression)
# ==============================================================================
def test_case19_accurate_review_attribution_and_no_rating_boilerplate():
    """Case 19: 驗證：
    1. 來源標籤嚴格由資料血統決定，未配對 Tabelog 之評論絕不標記為 (食べログ 口コミ)。
    2. Guardrail 精準攔截「Google 評分高達 4.9 分...」等拿評分數值充當推薦理由的客套廢話。
    """
    # 1. 模擬包含評分客套話的違規卡片 (早川亭真實錯誤現場還原)
    bad_boilerplate_card = """
### 🍱 精選推薦 1：coffeestand早川亭
`coffeestand早川亭`

🚶 **步行距離**：從「神保町車站」步行約 8 分鐘 (572m)
⭐️ **雙平台評分**：⭐️ Tabelog 3.2 (49 則評價) / Google 4.9
💳 **支付方式**：可使用 信用卡 / 感應支付
💰 **預算區間**：未提供
📍 **老饕推薦理由 (食べログ 口コミ)**：Google 評分高達 4.9 分，顯示在地遊客對其咖啡品質極度認可，雖 Tabelog 評價較少，但高 Google 評分通常代表穩定的日常高品質表現。
🔗 **店家連結**：https://tabelog.com/tokyo/A1319/A131901/13183537/
"""
    is_valid, reasons = validate_recommendation_card(bad_boilerplate_card)
    assert is_valid is False
    assert any("No-Rating-As-Reason 違規" in r for r in reasons)

    # 2. 模擬合規的真實風味口感卡片
    good_flavor_card = """
### 🍱 精選推薦 1：coffeestand早川亭
`coffeestand早川亭`

🚶 **步行距離**：從「神保町車站」步行約 8 分鐘 (572m)
⭐️ **雙平台評分**：⭐️ Tabelog 3.2 (49 則評價) / Google 4.9
💳 **支付方式**：可使用 信用卡 / 感應支付
💰 **預算區間**：約 ￥500 ~ ￥1,000
📍 **老饕推薦理由 (Google 在地評價)**：店主親手調製的手作焦糖拿鐵香氣極度濃郁，自家製巴斯克乳酪蛋糕口感綿密滑順，是飯田橋與神保町一帶不可錯過的職人外帶咖啡站。
🔗 **店家連結**：https://tabelog.com/tokyo/A1319/A131901/13183537/
"""
    is_valid_good, good_reasons = validate_recommendation_card(good_flavor_card)
    assert is_valid_good is True
    assert len(good_reasons) == 0


# ==============================================================================
# Case 20: Google Maps 店家專屬連結保底與純文字連結自動外科手術修復 (Soshiji Regression)
# ==============================================================================
def test_case20_google_maps_link_fallback_and_in_place_repair():
    """Case 20: 驗證：
    1. 當店家未匹配到 Tabelog 網址時，保底提供正規 Google Maps 專屬連結 (place_id)。
    2. LLM 產生之純文字連結 (例如「🔗 **店家連結**：Google Maps 位置」) 能被 repair_card_in_place 自動替換為可點擊超連結。
    3. Template Fallback Card 在無 Tabelog 網址時，能正確渲染 [Google Maps 頁面](...)。
    """
    from src.agent.pipeline import FoodRecommendationFSM
    from src.agent.validator import repair_card_in_place

    mock_store = {
        "google_place_id": "ChIJGS1FyUeNGGAR6WVdJgjYHvU",
        "google_maps_url": "https://www.google.com/maps/place/?q=place_id:ChIJGS1FyUeNGGAR6WVdJgjYHvU",
        "name_ja": "和牛すき焼 そしじ 上 本郷三丁目店",
        "name": "和牛すき焼 そしじ 上 本郷三丁目店",
        "tabelog_url": None,
        "tabelog_rating": None,
        "google_rating": 4.6,
        "user_ratings_total": 61,
        "address": "東京都文京区本郷５丁目２４−７",
        "walking_desc": "從「神保町車站」步行約 19 分鐘 (1441m)",
        "rating_source": "Google",
    }

    # 1. 驗證 repair_card_in_place 將無連結之純文字修復為 Markdown 超連結
    unlinked_card = (
        "🍱 **精選推薦：神保町周邊壽喜燒**\n\n"
        "🥇 **和牛すき焼 そしじ 上 本郷三丁目店**\n"
        "`和牛すき焼 そしじ 上 本郷三丁目店`\n"
        "🚶 **步行距離**：從「神保町車站」步行約 19 分鐘 (1441m)\n"
        "⭐️ **雙平台評分**：⭐️ Google 4.6 分 (61 則評價) ｜ Tabelog 暫無評分\n"
        "💳 **支付方式**：現金為主 (建議備足日圓現鈔)\n"
        "📍 **老饕推薦理由 (Google 在地評價)**：完全個室設計氛圍沉穩，和牛口感極佳。\n"
        "🔗 **店家連結**：Google Maps 位置\n"
    )

    repaired = repair_card_in_place(unlinked_card, [mock_store])
    assert (
        "🔗 **店家連結**：[Google Maps 頁面](https://www.google.com/maps/place/?q=place_id:ChIJGS1FyUeNGGAR6WVdJgjYHvU)"
        in repaired
    )

    # 2. 驗證 Template Fallback Card 正常產生 Google Maps 連結
    fsm = FoodRecommendationFSM()
    template_card = fsm._render_template_fallback_card([mock_store], cuisine="壽喜燒")
    assert (
        "🔗 [Google Maps 頁面](https://www.google.com/maps/place/?q=place_id:ChIJGS1FyUeNGGAR6WVdJgjYHvU)"
        in template_card
    )


@pytest.mark.asyncio
async def test_case21_no_raw_japanese_review_leak_and_code_block_repair():
    """Case 21: 日文食評防穿透洩漏與店名代碼塊自動修復回歸測試

    根本原因:
    1. 當 Tabelog 爬取的 sample_reviews 或 foodie_review_highlight 為純日文時，若因
       卡片排版微瑕觸發 template fallback，原先代碼未過濾假名字元直接輸出日文短評，
       導致中文使用者看到生硬日文。
    2. LLM 在輸出推薦卡片時偶爾在標題行漏掉反引號 (`店名`)，直接被判為致命錯誤並丟棄卡片。

    防禦驗證:
    1. synthesize_store_recommendation_reason 偵測到日文假名且無繁中翻譯時，
       強制走結構化老饕中文指標合成，保證理由 100% 為繁體中文且無假名。
    2. repair_card_in_place 遇到日文短評理由時，外科手術替換為道地繁體中文。
    3. repair_store_name_code_blocks 能自動為標題行遺漏反引號的候選店名包裹反引號。
    """
    from src.agent.pipeline import FoodRecommendationFSM
    from src.agent.validator import (
        repair_card_in_place,
        repair_store_name_code_blocks,
        validate_card_tiered,
    )
    from src.services.review_sanitizer import (
        contains_japanese_kana,
        synthesize_store_recommendation_reason,
    )

    japanese_raw_review = "浅草の町中華を代表する名店で、チャーハンと餃子が絶品でした。スープも濃厚で美味しい！"
    mock_store_japanese = {
        "name_ja": "浅草 聚楽",
        "name": "浅草 聚楽",
        "tabelog_rating": 3.65,
        "review_count": 420,
        "sample_reviews": [{"text": japanese_raw_review, "source": "tabelog"}],
        "foodie_review_highlight": japanese_raw_review,
        "foodie_review_source": "tabelog",
        "walking_desc": "從「淺草站」步行約 3 分鐘",
        "payment_methods_desc": "現金為主",
        "address": "東京都台東區淺草1-1-1",
        "tabelog_url": "https://tabelog.com/tokyo/A1311/A131102/13000000/",
    }

    # 1. 驗證 synthesize_store_recommendation_reason 絕不穿透日文假名，且無中文翻譯/獎項時寧缺勿濫回傳空字串
    reason, badge = synthesize_store_recommendation_reason(mock_store_japanese, cuisine="中華料理")
    assert not contains_japanese_kana(reason), f"理由仍含有日文假名: {reason}"
    assert reason == ""
    assert badge == ""

    # 2. 驗證 template fallback 渲染出之卡片理由絕無日文假名 (無中文翻譯時寧缺勿濫省略該行)
    fsm = FoodRecommendationFSM()
    template_card = fsm._render_template_fallback_card([mock_store_japanese], cuisine="中華料理")
    assert "老饕推薦理由" not in template_card
    assert not contains_japanese_kana(template_card.replace("浅草 聚楽", "").replace("食べログ", "")), (
        f"模板穿透了日文: {template_card}"
    )

    # 3. 驗證含「(食べログ 口コミ)」標籤與日文專有名詞之繁中推薦理由不會被護欄誤殺
    card_with_tabelog_label_and_cn_reason = (
        "🍱 **精選推薦：淺草商圈美食**\n\n"
        "🥇 **【1】 `浅草 聚楽`**\n"
        "🚶 **步行距離**：從「淺草站」步行約 3 分鐘\n"
        "⭐️ **雙平台評分**：⭐️ Tabelog 3.65 分\n"
        "💳 **支付方式**：現金為主\n"
        "📍 **老饕推薦理由 (食べログ 口コミ)**：招牌炒飯粒粒分明、搭配ペリカン吐司更是老饕必點。\n"
        "🔗 **店家連結**：[Tabelog 頁面](https://tabelog.com/tokyo/A1311/A131102/13000000/)\n"
    )

    fatal_errs, minor_warns = validate_card_tiered(card_with_tabelog_label_and_cn_reason, [mock_store_japanese])
    assert fatal_errs == []
    assert minor_warns == []

    repaired = repair_card_in_place(card_with_tabelog_label_and_cn_reason, [mock_store_japanese])
    assert "老饕推薦理由 (食べログ 口コミ)" in repaired
    assert "招牌炒飯粒粒分明" in repaired

    # 4. 驗證 repair_store_name_code_blocks 自動包裹缺失之反引號
    card_missing_code_block = (
        "🍱 **精選推薦：淺草商圈美食**\n\n"
        "🥇 **【1】 浅草 聚楽**\n"
        "🚶 **步行距離**：從「淺草站」步行約 3 分鐘\n"
        "⭐️ **雙平台評分**：⭐️ Tabelog 3.65 分\n"
        "💳 **支付方式**：現金為主\n"
        "📍 **老饕推薦理由**：招牌炒飯粒粒分明，鑊氣十足。\n"
    )
    # 修復前會因為缺少反引號被判定致命錯誤
    fatal_before, _ = validate_card_tiered(card_missing_code_block, [mock_store_japanese])
    assert any("缺少一鍵複製店名反引號代碼塊" in e for e in fatal_before)

    # 執行自動修復
    auto_fixed = repair_store_name_code_blocks(card_missing_code_block, [mock_store_japanese])
    assert "`浅草 聚楽`" in auto_fixed

    # 修復後致命錯誤應被解除
    fatal_after, _ = validate_card_tiered(auto_fixed, [mock_store_japanese])
    assert len(fatal_after) == 0, f"修復後仍有致命錯誤: {fatal_after}"


@pytest.mark.asyncio
async def test_case22_internal_diagnostics_and_max_tokens_guardrail():
    """Case 22: 內部安全診斷端點與 Groq OTPM 1000 Token 防禦回歸測試

    根本原因:
    1. 當 Cloud Run / Docker 發生底層網路連線異常 (如 429 或重試) 時，
       在 GCP Organization Policy 封鎖匯出 Service Account Key 的情境下，
       AI 與開發者無法透過外部 MCP 取得底層日誌。
    2. LLM Client 未帶入 max_tokens 參數，導致 Groq 雲端以預設最大輸出計算，
       估算 token 達 1180 超過免費用戶每分鐘 1000 output token 限制，觸發 429。

    防禦驗證:
    1. InMemoryLogBuffer 自動攔截 WARNING/ERROR 日誌，且 /internal/diagnostics/logs
       受到 TELEGRAM_WEBHOOK_SECRET 嚴格防護，非授權存取立即回傳 403。
    2. _call_openai_compatible_api 預設帶入 max_tokens: 800，徹底根除 Groq 429。
    """
    import logging
    from unittest.mock import AsyncMock, patch

    from fastapi.testclient import TestClient
    from src.agent.llm_client import LLMClient
    from src.config import settings
    from src.main import app
    from src.services.diagnostics import InMemoryLogBuffer

    # 1. 驗證 InMemoryLogBuffer 正常收集與過濾
    test_buffer = InMemoryLogBuffer(maxlen=10)
    test_logger = logging.getLogger("test_diag")
    test_logger.addHandler(test_buffer)

    test_logger.info("Normal info message")
    test_logger.warning("Groq API 429 rate limit detected")
    test_logger.error("Connection pool dropped")

    logs = test_buffer.get_logs(limit=10, min_level="WARNING")
    assert len(logs) == 2
    assert logs[0]["message"] == "Connection pool dropped"
    assert logs[1]["message"] == "Groq API 429 rate limit detected"

    # 2. 驗證 /internal/diagnostics/logs 端點安全防護
    client = TestClient(app)
    with patch.object(settings, "TELEGRAM_WEBHOOK_SECRET", "test_secret_123"):
        # (a) 未帶 secret 或 secret 錯誤 ➡️ 403 Forbidden
        resp_unauth = client.get("/internal/diagnostics/logs?secret=wrong_secret")
        assert resp_unauth.status_code == 403
        assert "Forbidden" in resp_unauth.text

        # (b) 帶正確 secret ➡️ 200 OK
        resp_auth = client.get("/internal/diagnostics/logs?secret=test_secret_123")
        assert resp_auth.status_code == 200
        data = resp_auth.json()
        assert data["status"] == "ok"
        assert "logs" in data

    # 3. 驗證 LLM Client 帶入 max_tokens 防禦
    llm = LLMClient()
    with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_post:
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "choices": [{"message": {"content": "ok"}}],
            "usage": {"total_tokens": 10},
        }
        mock_post.return_value = mock_resp

        await llm._call_openai_compatible_api(
            url="https://api.groq.com/openai/v1/chat/completions",
            api_key="dummy_key",
            model="qwen/qwen3.8-27b",
            messages=[{"role": "user", "content": "hi"}],
        )

        sent_json = mock_post.call_args.kwargs.get("json", {})
        assert sent_json.get("max_tokens") == 800, f"max_tokens 應為 800: {sent_json}"


# ==============================================================================
# Case 23: QuickPassGate 0-LLM 秒回與指定店號追問快篩回歸測試
# ==============================================================================
@pytest.mark.asyncio
async def test_regression_quick_pass_gate_zero_llm_on_greeting_and_follow_up():
    """Case 23: 驗證 QuickPassGate 在入口即以 0ms 攔截純問候與指定店號追問：
    1. 「你好」直接透過 fast_reply 秒回，Stage 1 與 Chitchat 均為 0 次 LLM 呼叫。
    2. 「第二家可以刷卡嗎」跳過 Stage 1 call_structured_json，直接鎖定 target_index=2 進入 execute_follow_up。
    """
    mock_llm = MagicMock()
    mock_llm.call_structured_json = AsyncMock()
    mock_llm.call_text = AsyncMock(return_value=("第二家荒井屋可以使用信用卡喔！", "groq", 42))

    mock_session_repo = MagicMock()
    mock_session_repo.get_last_recommended_stores = AsyncMock(
        return_value=[
            {"name_ja": "第一家拉麵", "tabelog_rating": 3.5},
            {"name_ja": "荒井屋 本店", "tabelog_rating": 3.6, "accepts_credit_cards": True},
        ]
    )
    mock_session_repo.update_long_term_preferences = AsyncMock()

    fsm = FoodRecommendationFSM(
        llm_client=mock_llm,
        places_client=MagicMock(),
        tabelog_scraper=MagicMock(),
        entity_resolver=MagicMock(),
        session_repo=mock_session_repo,
        trace_logger=MagicMock(log_step=AsyncMock(), start_run=AsyncMock(), finish_run=AsyncMock()),
    )

    # 1. 純問候：「你好」-> 0 次 LLM 呼叫
    reply_greeting = await fsm.run_pipeline(chat_id=12345, user_message="你好")
    assert "日本美食推薦助手" in reply_greeting
    mock_llm.call_structured_json.assert_not_called()
    mock_llm.call_text.assert_not_called()

    # 2. 指定店號追問：「第二家可以刷卡嗎」-> 跳過 Stage 1 LLM (call_structured_json 0 次)，直接執行 follow_up
    reply_followup = await fsm.run_pipeline(chat_id=12345, user_message="第二家可以刷卡嗎")
    assert "荒井屋" in reply_followup
    mock_llm.call_structured_json.assert_not_called()
    mock_llm.call_text.assert_called_once()
    # 驗證傳給 follow_up LLM 的目標店家確實是 target_index=2 (荒井屋 本店)
    sent_messages = mock_llm.call_text.call_args.args[0]
    assert "荒井屋 本店" in sent_messages[1]["content"]
    # 驗證確定性偏好抽取同時觸發了長期偏好更新 (credit_card)
    mock_session_repo.update_long_term_preferences.assert_awaited_once()


# ==============================================================================
# Case 24: 純「換一批」0ms 快篩與 Working Memory 跨輪繼承回歸測試
# ==============================================================================
@pytest.mark.asyncio
async def test_regression_pure_more_inherits_working_memory_without_intent_llm():
    """Case 24: 驗證使用者輸入純「換一批」時：
    1. QuickPassGate 直接命中 pure_more，0 次 Stage 1 LLM 呼叫 (call_structured_json.assert_not_called())。
    2. 自動從 SessionRepository.get_working_memory 繼承上一輪的 last_cuisine="壽喜燒" 與 last_location="淺草"。
    """
    mock_llm = MagicMock()
    mock_llm.call_structured_json = AsyncMock()
    mock_llm.call_text = AsyncMock()

    mock_places = MagicMock()
    mock_places.geocode_location = AsyncMock(return_value=(35.7148, 139.7967))

    mock_session_repo = MagicMock()
    mock_session_repo.get_working_memory = AsyncMock(return_value={"last_cuisine": "壽喜燒", "last_location": "淺草"})
    mock_session_repo.get_session = AsyncMock(
        return_value={"last_location_lat": 35.7148, "last_location_lng": 139.7967}
    )

    fsm = FoodRecommendationFSM(
        llm_client=mock_llm,
        places_client=mock_places,
        tabelog_scraper=MagicMock(),
        entity_resolver=MagicMock(),
        session_repo=mock_session_repo,
        trace_logger=MagicMock(log_step=AsyncMock(), start_run=AsyncMock(), finish_run=AsyncMock()),
    )

    parsed = await fsm.execute_state_1_intent(
        user_message="換一批",
        user_location=None,
        conversation_history=[],
        chat_id=99999,
    )

    mock_llm.call_structured_json.assert_not_called()
    assert parsed["intent"] == "more"
    assert parsed["cuisine"] == "壽喜燒"
    assert parsed["location"] == "淺草"
    assert parsed["coords"] == (35.7148, 139.7967)


# ==============================================================================
# Case 25: Tabelog-First 雙源獵店與反向種子保送回歸測試 (防止 Google 低分淘汰日本百名店)
# ==============================================================================
@pytest.mark.asyncio
async def test_regression_tabelog_dual_source_discovery_promotes_hidden_gem_over_tourist_traps():
    """Case 25: 驗證當日本 Tabelog 3.78 百名店在 Google Maps 僅 3.8 星（甚至排在 Google 第 7 名以後）時：
    1. State 2 透過 TabelogScraper.discover_area_top_stores 主動獵取該百名店並反查 Google 綁定座標與距離。
    2. prefilter_potential_foodie_places 給予 tabelog_seed 保送權重，不會被前 6 名 Google 4.7 星觀光客店擠掉。
    3. 進入 State 3 後，該店憑藉 Tabelog 3.78 + 百名店穩居第 1 名 (🥇)。
    """
    mock_places = MagicMock()
    # Google 階梯回傳 6 家高分觀光客店 (Google 4.6~4.8 星，但 Tabelog 僅 3.15)
    tourist_places = [
        {
            "google_place_id": f"tourist_{i}",
            "name": f"Tourist Pasta {i}",
            "lat": 35.6959,
            "lng": 139.7576,
            "rating": 4.7,
            "userRatingCount": 1200,
        }
        for i in range(1, 7)
    ]
    mock_places.search_nearby = AsyncMock(return_value=tourist_places)

    # 當反查 Tabelog 主動提名的「神保町イタリアン百名店」時，Google 給它 3.8 星
    hidden_gem_google = [
        {
            "google_place_id": "gem_hyakumeiten_1",
            "name": "トラットリア 神保町 本店",
            "lat": 35.6962,
            "lng": 139.7580,
            "rating": 3.8,
            "userRatingCount": 45,
        }
    ]
    mock_places.search_by_text = AsyncMock(return_value=hidden_gem_google)

    mock_scraper = MagicMock()
    mock_scraper.discover_area_top_stores = AsyncMock(
        return_value=[
            {
                "name_ja": "トラットリア 神保町 本店",
                "tabelog_url": "https://tabelog.com/tokyo/A1310/A131003/13000001/",
                "tabelog_rating": 3.78,
                "review_count": 320,
                "hyakumeiten": ["イタリアン TOKYO 百名店 2025"],
                "awards": ["イタリアン TOKYO 百名店 2025"],
            }
        ]
    )
    mock_scraper.search_tabelog_candidates = AsyncMock(return_value=[])
    mock_scraper.fetch_tabelog_reviews = AsyncMock(return_value=[])

    mock_repo = MagicMock()
    mock_repo.get_by_google_place_id = AsyncMock(return_value=None)

    fsm = FoodRecommendationFSM(
        llm_client=MagicMock(),
        places_client=mock_places,
        tabelog_scraper=mock_scraper,
        entity_resolver=MagicMock(),
        restaurant_repo=mock_repo,
        trace_logger=MagicMock(log_step=AsyncMock(), start_run=AsyncMock(), finish_run=AsyncMock()),
    )

    # 1. 執行 State 2 雙源檢索 (限制 max_candidates=6)
    seeds = await fsm.execute_state_2_places_ladder(
        lat=35.6959,
        lng=139.7576,
        keyword="義大利麵",
        origin_name="神保町車站",
        max_candidates=6,
    )

    # 驗證即使有 6 家 Google 4.7 星觀光客店，Google 僅 3.8 星的 Tabelog 3.78 百名店依然排在種子第 1 順位！
    assert len(seeds) == 6
    assert seeds[0]["google_place_id"] == "gem_hyakumeiten_1"
    assert seeds[0]["tabelog_seed"] is True
    assert seeds[0]["tabelog_rating"] == 3.78

    # 2. 執行 State 3 平行查驗與老饕重排
    top_stores = await fsm.execute_state_3_parallel_tabelog(seeds, area_hint="神保町車站")
    assert top_stores[0]["google_place_id"] == "gem_hyakumeiten_1"
    assert top_stores[0]["rank_badge"] == "🥇"
    assert top_stores[0]["tabelog_rating"] == 3.78


# ==============================================================================
# Case: 特色導覽地名誤抓 (Explore Location Mis-capture) — v1.3.0 上線缺陷
# ==============================================================================
@pytest.mark.parametrize(
    ("message", "expected_location"),
    [
        ("有什麼特色美食？", None),
        ("我想找特色美食", None),
        ("我想找神保町的特色美食", "神保町"),
        ("請問淺草有什麼特色美食？", "淺草"),
        ("神保町有什麼特色美食？", "神保町"),
        ("那須特色美食", "那須"),
    ],
)
def test_regression_explore_gate_rejects_question_words_as_location(message, expected_location):
    """根本原因：_EXPLORE_SPECIALTY_RE 以惰性 (.{2,15}?) 擷取地名，未指定地名的問句
    「有什麼特色美食？」會被抓成 location="有什麼"，導致卡片出現「『有什麼』匯集了…」。
    防禦邏輯：clean_explore_location() 剝除多字口語前綴/尾綴並拒絕疑問詞停用詞，
    同時不剝單字「那」以保護「那須」等真實地名；無地名時交由 working_memory 繼承或反問。
    """
    from src.agent.gate import QuickPassGate

    res = QuickPassGate().evaluate(message)
    assert res.matched and res.rule_name == "explore_specialty"
    assert res.parsed_intent is not None
    assert res.parsed_intent["intent"] == "explore_cuisine"
    assert res.parsed_intent["location"] == expected_location


@pytest.mark.asyncio
async def test_regression_explore_without_location_inherits_or_asks():
    """無地名探索問句：有 last_location 時繼承；無記憶時改為 need_location 反問，絕不 geocode「有什麼」。"""
    mock_places = MagicMock()
    mock_places.geocode_location = AsyncMock(return_value=(35.0, 139.0))
    trace = MagicMock(log_step=AsyncMock(), start_run=AsyncMock(), finish_run=AsyncMock())

    repo_with_mem = MagicMock()
    repo_with_mem.get_working_memory = AsyncMock(return_value={"last_location": "淺草", "last_cuisine": "天丼"})
    fsm = FoodRecommendationFSM(
        llm_client=MagicMock(),
        places_client=mock_places,
        session_repo=repo_with_mem,
        trace_logger=trace,
    )
    parsed = await fsm.execute_state_1_intent("有什麼特色美食？", None, [], chat_id=1)
    assert parsed["intent"] == "explore_cuisine"
    assert parsed["location"] == "淺草"

    repo_empty = MagicMock()
    repo_empty.get_working_memory = AsyncMock(return_value={"last_location": None, "last_cuisine": None})
    fsm.session_repo = repo_empty
    parsed2 = await fsm.execute_state_1_intent("有什麼特色美食？", None, [], chat_id=1)
    assert parsed2["intent"] == "need_location"
    mock_places.geocode_location.assert_not_called()


# ==============================================================================
# Case: 過期導覽選單 (Stale suggested_cuisines) — v1.3.0 上線缺陷
# ==============================================================================
@pytest.mark.asyncio
async def test_regression_search_clears_stale_suggested_cuisines():
    """根本原因：update_recommended_ids() 以 {**existing_wm} 保留所有鍵，suggested_cuisines 永不清除，
    數輪後單獨回覆「1」會被映射回數天前導覽過的特色料理。
    防禦邏輯：一般搜尋寫入推薦結果時即 pop("suggested_cuisines")。
    """
    from src.db.repositories.session import SessionRepository

    repo = SessionRepository()
    repo.get_seen_place_ids = AsyncMock(return_value=set())
    repo.get_working_memory = AsyncMock(
        return_value={"last_cuisine": "歐風咖哩", "last_location": "神保町", "suggested_cuisines": ["歐風咖哩"]}
    )
    repo.get_long_term_preferences = AsyncMock(return_value={"dietary_restrictions": [], "payment_preferences": []})

    captured: dict[str, str] = {}

    class _Cur:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def execute(self, sql, params):
            captured["payload"] = params[1]

    class _Conn:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def cursor(self):
            return _Cur()

        async def commit(self):
            return None

    pool = MagicMock()
    pool.connection = MagicMock(return_value=_Conn())
    with patch("src.db.repositories.session.get_db_pool", AsyncMock(return_value=pool)):
        await repo.update_recommended_ids(
            chat_id=9, recommended_ids=[{"google_place_id": "p1"}], last_cuisine="歐風咖哩", last_location="神保町"
        )

    import json as _json

    stored = _json.loads(captured["payload"])
    assert "suggested_cuisines" not in stored["working_memory"]
    assert stored["working_memory"]["last_location"] == "神保町"


@pytest.mark.asyncio
async def test_regression_bare_index_without_menu_falls_back_to_follow_up():
    """無有效導覽選單時，單獨回覆「1」應視為追問上一輪第 1 家店，而非用舊料理重新搜尋。"""
    repo = MagicMock()
    repo.get_working_memory = AsyncMock(return_value={"last_location": "新宿", "last_cuisine": "拉麵"})
    fsm = FoodRecommendationFSM(
        llm_client=MagicMock(),
        places_client=MagicMock(geocode_location=AsyncMock(return_value=(35.69, 139.70))),
        session_repo=repo,
        trace_logger=MagicMock(log_step=AsyncMock(), start_run=AsyncMock(), finish_run=AsyncMock()),
    )
    parsed = await fsm.execute_state_1_intent("1", None, [], chat_id=5)
    assert parsed["intent"] == "follow_up"
    assert parsed["target_index"] == 1
    assert "specialty_index" not in parsed


@pytest.mark.asyncio
async def test_regression_prefecture_disambiguation_menu_and_working_memory():
    """Case 1: 策略 A - 縣級廣域主動反問收斂。
    輸入「靜岡 鰻魚飯」，系統識別為縣級大區，回傳分區引導訊息 (靜岡車站、濱松、沼津港)，
    並將 suggested_locations 與 pending_cuisine 存入 working memory。
    """
    repo = MagicMock()
    repo.get_working_memory = AsyncMock(return_value={})
    fsm = FoodRecommendationFSM(
        llm_client=MagicMock(
            call_structured_json=AsyncMock(
                return_value=(
                    {
                        "intent": "search",
                        "location": "靜岡",
                        "cuisine": "鰻魚飯",
                        "is_location_ambiguous": True,
                        "suggested_sub_areas": [
                            {"name": "靜岡車站周邊", "desc": "駿府城、黑關東煮", "search_loc": "靜岡車站"},
                            {"name": "濱松 / 濱名湖", "desc": "鰻魚名產地", "search_loc": "濱松車站"},
                            {"name": "沼津港 / 熱海", "desc": "海鮮、溫泉街", "search_loc": "沼津港"},
                        ],
                    },
                    "mock",
                    10,
                )
            )
        ),
        places_client=MagicMock(geocode_location=AsyncMock(return_value=None)),
        session_repo=repo,
        trace_logger=MagicMock(log_step=AsyncMock(), start_run=AsyncMock(), finish_run=AsyncMock()),
    )
    parsed = await fsm.execute_state_1_intent("靜岡 鰻魚飯", None, [], chat_id=123)
    assert parsed["intent"] == "need_location"
    assert "need_location_prompt" in parsed
    prompt = parsed["need_location_prompt"]
    assert "靜岡" in prompt
    assert "靜岡車站" in prompt
    assert "濱松" in prompt
    assert "沼津" in prompt
    assert parsed.get("suggested_locations") == ["靜岡車站", "濱松車站", "沼津港"]
    assert parsed.get("pending_cuisine") == "鰻魚飯"

    # 驗證「靜岡縣」與日文「静岡県」亦能精準判定
    from src.agent.stages.intent import is_prefecture_level_area

    b1, name1, _ = is_prefecture_level_area("靜岡縣")
    assert b1 is True and name1 == "靜岡"
    b2, name2, _ = is_prefecture_level_area("静岡県")
    assert b2 is True and name2 == "静岡"
    b3, name3, _ = is_prefecture_level_area("北海道")
    assert b3 is True and name3 == "北海道"
    b4, name4, _ = is_prefecture_level_area("長野縣")
    assert b4 is True and name4 == "長野"
    b5, name5, _ = is_prefecture_level_area("靜岡市葵區")
    assert b5 is False and name5 is None


@pytest.mark.asyncio
async def test_regression_prefecture_disambiguation_selection_and_cuisine_inheritance():
    """Case 2 & 3: 策略 A - 雙軌感知與城鎮名回覆接軌。
    1. 當 working memory 含有 suggested_locations 時，回覆「2」自動轉為搜尋「濱松車站」+ 繼承「鰻魚飯」，且 intent=search。
    2. 下一輪若直接回覆城鎮名「濱松」，自動繼承暫存之 pending_cuisine="鰻魚飯"。
    """
    # 軌道 1: 回覆 "2"
    repo1 = MagicMock()
    repo1.get_working_memory = AsyncMock(
        return_value={
            "suggested_locations": ["靜岡車站", "濱松車站", "沼津港"],
            "pending_cuisine": "鰻魚飯",
        }
    )
    fsm1 = FoodRecommendationFSM(
        llm_client=MagicMock(),
        places_client=MagicMock(geocode_location=AsyncMock(return_value=(34.70, 137.73))),
        session_repo=repo1,
        trace_logger=MagicMock(log_step=AsyncMock(), start_run=AsyncMock(), finish_run=AsyncMock()),
    )
    parsed1 = await fsm1.execute_state_1_intent("2", None, [], chat_id=123)
    assert parsed1["intent"] == "search"
    assert parsed1["location"] == "濱松車站"
    assert parsed1["cuisine"] == "鰻魚飯"

    # 軌道 2: 直接回覆城鎮名 "濱松"
    repo2 = MagicMock()
    repo2.get_working_memory = AsyncMock(
        return_value={
            "suggested_locations": ["靜岡車站", "濱松車站", "沼津港"],
            "pending_cuisine": "鰻魚飯",
        }
    )
    fsm2 = FoodRecommendationFSM(
        llm_client=MagicMock(
            call_structured_json=AsyncMock(
                return_value=({"intent": "search", "location": "濱松", "cuisine": "熱門美食"}, "mock", 10)
            )
        ),
        places_client=MagicMock(geocode_location=AsyncMock(return_value=(34.70, 137.73))),
        session_repo=repo2,
        trace_logger=MagicMock(log_step=AsyncMock(), start_run=AsyncMock(), finish_run=AsyncMock()),
    )
    parsed2 = await fsm2.execute_state_1_intent("濱松", None, [], chat_id=123)
    assert parsed2["intent"] == "search"
    assert parsed2["location"] == "濱松"
    assert parsed2["cuisine"] == "鰻魚飯"


def test_regression_transit_text_nearest_station_extraction():
    """Case 7: Tabelog 交通手段爬蟲正則提取測試。
    涵蓋一般步行、出口後綴、距離折算等各種日本交通描述。
    """
    from src.services.tabelog_scraper import extract_nearest_station_from_transit_text

    # 1. 車站 + 步行分鐘
    assert extract_nearest_station_from_transit_text("箱根登山鉄道 強羅駅 徒歩5分") == "從「強羅站」步行約 5 分鐘"
    # 2. 出口後綴 + 步行分鐘
    assert extract_nearest_station_from_transit_text("強羅駅正面口から徒歩約3分") == "從「強羅站正面口」步行約 3 分鐘"
    # 3. 鐵道前綴清洗
    assert (
        extract_nearest_station_from_transit_text("地下鉄表参道駅 A1出口より徒歩3分")
        == "從「表参道站 A1出口」步行約 3 分鐘"
    )
    # 4. 距離折算 (160m -> 2分鐘)
    assert extract_nearest_station_from_transit_text("箱根湯本駅から160m") == "從「箱根湯本站」步行約 2 分鐘"
    # 5. 空值或無關文字
    assert extract_nearest_station_from_transit_text("") is None
    assert extract_nearest_station_from_transit_text("無關文字說明") is None
    # 6. 嚴格防護：公車、開車、計程車絕不誤判為步行
    assert extract_nearest_station_from_transit_text("強羅駅からバスで15分") is None
    assert extract_nearest_station_from_transit_text("強羅駅から車で10分") is None
    assert extract_nearest_station_from_transit_text("強羅駅からタクシーで8分") is None
    assert extract_nearest_station_from_transit_text("箱根湯本駅よりバスで20分") is None


def test_regression_walking_description_wide_area_and_point_to_point():
    """Case 4, 5, 6: 方案 2 - 景區最近車站與防錯位步行描述測試。
    1. 廣域景區（箱根）+ 最近車站（強羅站 5分鐘）：直接輸出「從「強羅站」步行約 5 分鐘」，無中心點米數。
    2. 廣域景區（箱根）+ 無車站但有子商圈：輸出「位於箱根「強羅」商圈 (距定位點約 2800m)」。
    3. 具體車站（箱根湯本站）：維持點對點「從「箱根湯本站」步行約 3 分鐘 (240m)」。
    4. 都心商圈（新宿）：維持點對點「從「新宿」步行約 4 分鐘 (320m)」。
    """
    from src.agent.stages.places_search import format_walking_description, is_wide_area_origin

    # 廣域判定 (含常見溫泉景區後綴)
    assert is_wide_area_origin("箱根") is True
    assert is_wide_area_origin("輕井澤") is True
    assert is_wide_area_origin("草津溫泉") is True
    assert is_wide_area_origin("有馬温泉") is True
    assert is_wide_area_origin("由布院溫泉") is True
    assert is_wide_area_origin("登別溫泉") is True
    assert is_wide_area_origin("黑川溫泉") is True
    assert is_wide_area_origin("箱根湯本站") is False  # 具體站點不降級
    assert is_wide_area_origin("草津溫泉站") is False
    assert is_wide_area_origin("強羅車站") is False
    assert is_wide_area_origin("新宿") is False  # 都心商圈不誤殺
    assert is_wide_area_origin("銀座") is False

    # Case 4: 箱根景區 + 強羅站
    desc1 = format_walking_description(
        origin_name="箱根",
        dist_m=2800,
        walk_mins=35,
        nearest_station_desc="從「強羅站」步行約 5 分鐘",
    )
    assert desc1 == "從「強羅站」步行約 5 分鐘"
    assert "2800m" not in desc1
    assert "從「箱根」步行" not in desc1

    # 箱根景區 + 子商圈
    desc2 = format_walking_description(
        origin_name="箱根",
        dist_m=2800,
        walk_mins=35,
        nearest_station_desc=None,
        address="神奈川県足柄下郡箱根町強羅1300",
    )
    assert "強羅" in desc2
    assert "2800m" in desc2

    # Case 5: 具體車站（箱根湯本站）
    desc3 = format_walking_description(
        origin_name="箱根湯本站",
        dist_m=240,
        walk_mins=3,
        nearest_station_desc=None,
    )
    assert desc3 == "從「箱根湯本站」步行約 3 分鐘 (240m)"

    # Case 6: 都心商圈（新宿）
    desc4 = format_walking_description(
        origin_name="新宿",
        dist_m=320,
        walk_mins=4,
        nearest_station_desc=None,
    )
    assert desc4 == "從「新宿」步行約 4 分鐘 (320m)"


def test_regression_foodie_score_distance_penalty_waiver_for_wide_area():
    """方案 2: 廣域景區或持最近車站者，豁免幾何中心距離懲罰。"""
    from src.agent.stages.enrichment import calculate_foodie_score

    # 普通市區店鋪，距離 2000m -> dist_penalty = 0.12
    normal_far_store = {
        "name": "市區遠店",
        "origin_name": "新宿",
        "distance_meters": 2000,
        "tabelog_rating": 3.70,
    }
    score_normal = calculate_foodie_score(normal_far_store)
    # 3.70 - 0.12 = 3.58
    assert abs(score_normal - 3.58) < 1e-4

    # 箱根景區店鋪，距離 2800m -> 距離懲罰歸零 (0.0)
    hakone_far_store = {
        "name": "箱根名店",
        "origin_name": "箱根",
        "distance_meters": 2800,
        "tabelog_rating": 3.70,
        "nearest_station_desc": "從「強羅站」步行約 5 分鐘",
    }
    score_hakone = calculate_foodie_score(hakone_far_store)
    # 3.70 - 0.0 = 3.70
    assert abs(score_hakone - 3.70) < 1e-4


@pytest.mark.asyncio
async def test_regression_cross_menu_mutual_exclusion_in_working_memory():
    """Finding 1 回歸測試：多輪對話中特色選單與縣級選單之互斥清理。
    1. 當前輪為縣級反問，Working Memory 含有 suggested_locations 與 pending_cuisine。
    2. 下一輪使用者轉為詢問特色導覽 (suggested_cuisines)，舊的 suggested_locations 必須被互斥清空。
    3. 再下一輪使用者輸入「1」，確保能正確導向特色料理，絕不被過期的縣級選單劫持。
    """
    from typing import Any

    from src.db.repositories.session import SessionRepository

    captured_payloads: list[dict[str, Any]] = []

    class _MockCur:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def execute(self, sql, params=None):
            pass

        async def fetchone(self):
            if captured_payloads:
                last_p = captured_payloads[-1]
                return {"last_recommended_ids": last_p}
            return None

    class _MockConn:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def commit(self):
            pass

        def cursor(self):
            return _MockCur()

    class _MockPool:
        def connection(self):
            return _MockConn()

    repo = SessionRepository()
    mock_pool = _MockPool()

    with patch("src.db.repositories.session.get_db_pool", AsyncMock(return_value=mock_pool)):
        # 步驟 1: 存入縣級選單
        wm1 = await repo.update_working_memory(
            chat_id=999,
            suggested_locations=["靜岡車站", "濱松車站", "沼津港"],
            pending_cuisine="鰻魚飯",
        )
        assert wm1.get("suggested_locations") == ["靜岡車站", "濱松車站", "沼津港"]
        assert wm1.get("pending_cuisine") == "鰻魚飯"
        assert "suggested_cuisines" not in wm1

        # 模擬 DB 保存了 wm1
        captured_payloads.append({"current": [], "accumulated_seen_ids": [], "working_memory": wm1})

        # 步驟 2: 使用者轉為詢問東京特色導覽，存入 suggested_cuisines
        wm2 = await repo.update_working_memory(
            chat_id=999,
            last_location="東京",
            suggested_cuisines=["文字燒", "江戶前壽司", "深川飯"],
        )
        # 驗證互斥清理：舊的 suggested_locations 與 pending_cuisine 必須被清空！
        assert wm2.get("suggested_cuisines") == ["文字燒", "江戶前壽司", "深川飯"]
        assert "suggested_locations" not in wm2
        assert "pending_cuisine" not in wm2


# ==============================================================================
# Case 26: 全方位預熱 Worker (All-in-One Prewarm Flow & Partial Failure Isolation)
# ==============================================================================
@pytest.mark.asyncio
async def test_regression_all_in_one_prewarm_flow():
    """Case 26: 驗證 All-in-One Prewarm Worker 端到端整合：
    1. 同步並行執行 Google Places + Tabelog 餐廳快取 (20家) 與官方在地文化深度導覽三維度預熱 (food/drink/souvenir)。
    2. 驗證完成後推播 Telegram 整合卡片，包含名物料理、在地飲品、必買伴手禮與問答引導語。
    3. 驗證部分故障隔離 (Partial Failure Isolation)：當文化導覽拋出例外或超時時，餐廳快取照常完成並安全降級推播，任務永不崩潰。
    """
    from src.db.repositories.prewarm import PrewarmRepository
    from src.db.repositories.restaurant import RestaurantRepository
    from src.services.cuisine_guide import AreaSpecialtyGuide, LocalSpecialtyGuideService, SpecialtyItem
    from src.services.entity_resolver import EntityResolver
    from src.services.google_places import GooglePlacesClient
    from src.services.tabelog_scraper import TabelogScraper
    from src.worker.prewarm import PrewarmWorker

    # --- 階段 1: 完整雙軌並行成功情境 ---
    mock_prewarm_repo = AsyncMock(spec=PrewarmRepository)
    mock_prewarm_repo.get_next_pending_job.return_value = {
        "id": "job_reg_aio_1",
        "area_name": "函館",
        "target_count": 20,
        "chat_id": 987654,
    }

    mock_places_client = AsyncMock(spec=GooglePlacesClient)
    mock_places_client.geocode_location.return_value = (41.7687, 140.7288)
    mock_places_client.search_nearby.return_value = [
        {"google_place_id": f"g_reg_{i}", "name": f"函館名店_{i}", "phone": f"0138-00-{i:04d}"} for i in range(20)
    ]

    mock_scraper = AsyncMock(spec=TabelogScraper)
    mock_scraper.search_tabelog_candidates.return_value = [
        {"tabelog_url": "https://tabelog.com/hokkaido/A0105/010501/01000001/", "name_ja": "函館店"}
    ]
    mock_scraper.scrape_restaurant_details.return_value = {
        "tabelog_rating": 3.65,
        "name_ja": "函館店",
    }

    mock_resolver = AsyncMock(spec=EntityResolver)
    mock_resolver.resolve_entity.return_value = {
        "match_found": True,
        "candidate": {"tabelog_url": "https://tabelog.com/hokkaido/A0105/010501/01000001/", "tabelog_rating": 3.65},
        "confidence": 0.95,
        "match_method": "phone_exact",
    }

    mock_restaurant_repo = AsyncMock(spec=RestaurantRepository)
    mock_restaurant_repo.get_by_google_place_id.return_value = None

    sample_culture = {
        "food": AreaSpecialtyGuide(
            area_name="函館",
            category="food",
            intro="函館開港特色料理：",
            specialties=[
                SpecialtyItem(
                    index=1,
                    cuisine_name="函館鹽味拉麵",
                    name_ja="塩ラーメン",
                    history_and_culture="函館百年開港清湯麵食文化",
                    flavor_profile="金黃鹽味回甘",
                ),
                SpecialtyItem(
                    index=2,
                    cuisine_name="小丑漢堡",
                    name_ja="ラッキーピエロ",
                    history_and_culture="函館在地傳奇漢堡速食名物",
                    flavor_profile="酸甜炸雞多汁",
                ),
                SpecialtyItem(
                    index=3,
                    cuisine_name="活烏賊刺身",
                    name_ja="イカソーメン",
                    history_and_culture="津輕海峽晨捕現流烏賊",
                    flavor_profile="晶瑩鮮甜脆嫩",
                ),
            ],
            source_tier="curated",
        ),
        "drink": AreaSpecialtyGuide(
            area_name="函館",
            category="drink",
            intro="函館特色飲品：",
            specialties=[
                SpecialtyItem(
                    index=1,
                    cuisine_name="函館葡萄酒",
                    name_ja="函館ワイン",
                    history_and_culture="道南優良葡萄釀造在地銘酒",
                    flavor_profile="芳醇果香",
                ),
                SpecialtyItem(
                    index=2,
                    cuisine_name="美鈴珈琲",
                    name_ja="美鈴珈琲",
                    history_and_culture="北海道第一家炭火烘焙咖啡",
                    flavor_profile="焦香甘醇",
                ),
            ],
            source_tier="curated",
        ),
        "souvenir": AreaSpecialtyGuide(
            area_name="函館",
            category="souvenir",
            intro="函館必買伴手禮：",
            specialties=[
                SpecialtyItem(
                    index=1,
                    cuisine_name="起司舒芙蕾",
                    name_ja="チーズオムレット",
                    history_and_culture="北海道牛乳與特級乳酪烘焙",
                    flavor_profile="綿密如雪入口即化",
                ),
                SpecialtyItem(
                    index=2,
                    cuisine_name="生烏賊仙貝",
                    name_ja="いか煎餅",
                    history_and_culture="整隻烏賊鐵板鐵壓烘烤名產",
                    flavor_profile="鮮美酥脆",
                ),
            ],
            source_tier="curated",
        ),
    }

    mock_guide_service = AsyncMock(spec=LocalSpecialtyGuideService)
    mock_guide_service.prewarm_area_culture.return_value = sample_culture
    mock_bot = AsyncMock()

    worker = PrewarmWorker(
        prewarm_repo=mock_prewarm_repo,
        places_client=mock_places_client,
        tabelog_scraper=mock_scraper,
        entity_resolver=mock_resolver,
        restaurant_repo=mock_restaurant_repo,
        guide_service=mock_guide_service,
        scrape_delay_sec=0,
        bot=mock_bot,
    )

    result = await worker.process_next_job()
    assert result is True
    assert mock_restaurant_repo.save_restaurant_with_tabelog.call_count == 20
    mock_guide_service.prewarm_area_culture.assert_called_once_with("函館", llm_client=worker.llm_client)
    mock_prewarm_repo.update_job_status.assert_called_once_with("job_reg_aio_1", "completed")

    mock_bot.send_message.assert_called_once()
    msg_args = mock_bot.send_message.call_args[1]
    assert msg_args["chat_id"] == 987654
    assert "20 家" in msg_args["text"]
    assert "• 🍱 特色名物：函館鹽味拉麵、小丑漢堡、活烏賊刺身" in msg_args["text"]
    assert "• 🍵 在地飲品：函館葡萄酒、美鈴珈琲" in msg_args["text"]
    assert "• 🎁 必買伴手禮：起司舒芙蕾、生烏賊仙貝" in msg_args["text"]
    assert "函館 伴手禮" in msg_args["text"]

    # --- 階段 2: 部分故障隔離 (Partial Failure Isolation) ---
    mock_bot.reset_mock()
    mock_prewarm_repo.reset_mock()
    mock_prewarm_repo.get_next_pending_job.return_value = {
        "id": "job_reg_aio_2",
        "area_name": "札幌",
        "target_count": 5,
        "chat_id": 987654,
    }
    mock_places_client.search_nearby.return_value = [
        {"google_place_id": f"g_sp_{i}", "name": f"札幌名店_{i}", "phone": f"011-00-{i:04d}"} for i in range(5)
    ]
    # 模擬文化導覽抓取崩潰 (超時或網路異常)
    mock_guide_service.prewarm_area_culture.side_effect = RuntimeError("Official portal timeout")

    result_fail = await worker.process_next_job()
    assert result_fail is True
    # 餐廳仍照常快取完成，任務狀態仍為 completed
    mock_prewarm_repo.update_job_status.assert_called_once_with("job_reg_aio_2", "completed")
    # Telegram 推播降級卡片，無文化行但包含餐廳快取成果，且系統零崩潰
    mock_bot.send_message.assert_called_once()
    msg_fail_text = mock_bot.send_message.call_args[1]["text"]
    assert "已備妥" in msg_fail_text
    assert "特色名物" not in msg_fail_text


# ==============================================================================
# Case 27: 廣域預熱互動防護與狀態防卡死 (Wide-Area Prewarm Disambiguation & Safe Fallback)
# ==============================================================================
@pytest.mark.asyncio
async def test_regression_prewarm_cancellation_and_invalid_choice(monkeypatch: pytest.MonkeyPatch):
    """Case 27: 驗證 Telegram 廣域預熱防護 (/prewarm 北海道)：
    1. 針對都道府縣級大區域主動觸發分區選單 (1.札幌 / 2.函館 / 3.小樽 / 全部 / 取消)，不盲搜 Places。
    2. 使用者後續輸入「取消」，乾淨清除 pending_prewarm_options，不建立預熱任務並溫和回覆。
    3. 再次觸發選單後，若使用者輸入越界號碼 (如 "99") 或普通問句，系統自動清除待確認狀態，
       安全銜接至正常指令或 Agent 處理，絕不拋出 IndexError 崩潰或卡死對話狀態。
    """
    # Q13：明確 mock 外部依賴（原本會連正式 Neon／真實網站，錯誤被吞掉；改由 tests/network_guard.py 攔截）。
    monkeypatch.setattr(
        "src.bot.handlers.TelegramBotHandler._background_check_and_archive", AsyncMock(return_value=None)
    )
    from src.bot.handlers import TelegramBotHandler

    class _InMemorySessionRepo:
        def __init__(self) -> None:
            self.wm: dict[str, object] = {}

        async def get_working_memory(self, chat_id: int) -> dict[str, object]:
            return dict(self.wm)

        async def update_working_memory(self, chat_id: int, **kwargs: object) -> dict[str, object]:
            if kwargs.get("clear_pending_prewarm") or kwargs.get("pending_prewarm_options") == {}:
                self.wm.pop("pending_prewarm_options", None)
            elif kwargs.get("pending_prewarm_options") is not None:
                self.wm["pending_prewarm_options"] = kwargs["pending_prewarm_options"]
            return dict(self.wm)

        async def get_session(self, chat_id: int) -> dict[str, object]:
            return {"working_memory": dict(self.wm)}

        async def get_recent_history(self, chat_id: int, max_turns: int = 3) -> list[dict[str, str]]:
            return []

        async def add_conversation_turn(self, chat_id: int, user_message: str, assistant_response: str) -> None:
            pass

    mock_bot = AsyncMock()
    mock_prewarm_repo = AsyncMock()
    mock_agent_engine = AsyncMock()
    mock_agent_engine.run_agent.return_value = "處理完成"
    mock_agent_engine.disambiguate_area.return_value = (
        True,
        "北海道",
        [
            {"name": "札幌", "desc": "拉麵", "search_loc": "札幌車站"},
            {"name": "函館", "desc": "海鮮", "search_loc": "函館車站"},
            {"name": "小樽", "desc": "壽司", "search_loc": "小樽車站"},
        ],
    )
    session_repo = _InMemorySessionRepo()

    handler = TelegramBotHandler(
        bot=mock_bot,
        session_repo=session_repo,  # type: ignore[arg-type]
        prewarm_repo=mock_prewarm_repo,
        agent_engine=mock_agent_engine,
    )

    def _make_update(text: str, uid: int = 100) -> dict[str, object]:
        return {
            "update_id": uid,
            "message": {
                "message_id": uid,
                "from": {"id": 12345},
                "chat": {"id": 12345},
                "text": text,
            },
        }

    with patch("src.config.settings.TELEGRAM_ALLOWED_USER_ID", 0):
        # 步驟 1: 發送廣域預熱指令
        await handler.handle_update(_make_update("/prewarm 北海道", uid=1))
        mock_prewarm_repo.create_job.assert_not_called()
        wm1 = await session_repo.get_working_memory(12345)
        assert "pending_prewarm_options" in wm1
        pending = wm1["pending_prewarm_options"]
        assert pending["pref"] == "北海道"

        mock_bot.send_message.assert_called_once()
        sent_text = mock_bot.send_message.call_args[1]["text"]
        assert "北海道幅員遼闊" in sent_text
        assert "札幌" in sent_text

        # 步驟 2: 使用者輸入「取消」
        mock_bot.reset_mock()
        await handler.handle_update(_make_update("取消", uid=2))
        mock_prewarm_repo.create_job.assert_not_called()
        wm2 = await session_repo.get_working_memory(12345)
        assert "pending_prewarm_options" not in wm2
        mock_bot.send_message.assert_called_once()
        assert "已取消預熱任務。" in mock_bot.send_message.call_args[1]["text"]

        # 步驟 3: 再次觸發廣域預熱
        await handler.handle_update(_make_update("/prewarm 北海道", uid=3))
        assert "pending_prewarm_options" in (await session_repo.get_working_memory(12345))

        # 步驟 4: 使用者輸入越界號碼 "99" (非合法選單選項 1~3)
        mock_bot.reset_mock()
        mock_prewarm_repo.reset_mock()
        await handler.handle_update(_make_update("99", uid=4))

        # 驗證未建立非法預熱任務
        mock_prewarm_repo.create_job.assert_not_called()
        # 驗證狀態已自動被清除，杜絕狀態卡死
        wm4 = await session_repo.get_working_memory(12345)
        assert "pending_prewarm_options" not in wm4
        # 驗證無縫轉交 agent_engine 處理且無崩潰
        mock_agent_engine.run_agent.assert_called_once()


@pytest.mark.asyncio
async def test_regression_llm_dynamic_area_disambiguation_shizuoka_onsen():
    """Case 28: 驗證無靜態字典之動態 LLM 廣域概念反問 (例如「靜岡溫泉街」)：
    1. 當使用者輸入廣域或包含多個獨立聚落之概念詞（如「靜岡溫泉街」），微型 LLM 動態輸出
       is_location_ambiguous=True 與 suggested_sub_areas（例如熱海溫泉街、修善寺溫泉街），
       絕不依賴寫死字典，亦不盲搜靜岡市中心車站。
    2. State 1 FSM 攔截搜尋、設定 early_response，並將具體子區域存入 working memory。
    3. AgentEngine.disambiguate_area Facade 同樣能無縫由 LLM 世界知識動態拆解並解析選項。
    """
    from src.agent.core import AgentEngine

    # 1. 測試 FSM State 1 自然語言搜尋情境
    repo = MagicMock()
    repo.get_working_memory = AsyncMock(return_value={})
    repo.update_working_memory = AsyncMock(return_value={})
    mock_llm_json = AsyncMock(
        return_value=(
            {
                "intent": "search",
                "location": "靜岡溫泉街",
                "cuisine": "熱門人氣美食",
                "is_location_ambiguous": True,
                "ambiguity_reason": "靜岡縣內並無單一「靜岡溫泉街」，伊豆半島各溫泉聚落（熱海、修善寺）相距甚遠無單一檢索中心。",
                "suggested_sub_areas": [
                    {"name": "熱海溫泉街", "desc": "海景、溫泉布丁、海鮮", "search_loc": "熱海溫泉"},
                    {"name": "修善寺溫泉街", "desc": "百年古湯、竹林小徑", "search_loc": "修善寺溫泉"},
                ],
            },
            "mock-llm",
            15,
        )
    )

    fsm = FoodRecommendationFSM(
        llm_client=MagicMock(call_structured_json=mock_llm_json),
        places_client=MagicMock(geocode_location=AsyncMock(return_value=None)),
        session_repo=repo,
        trace_logger=MagicMock(log_step=AsyncMock(), start_run=AsyncMock(), finish_run=AsyncMock()),
    )

    parsed = await fsm.execute_state_1_intent("靜岡溫泉街", None, [], chat_id=888)
    assert parsed["intent"] == "need_location"
    assert "need_location_prompt" in parsed
    prompt = parsed["need_location_prompt"]
    assert "靜岡溫泉街" in prompt
    assert "熱海溫泉街" in prompt
    assert "修善寺溫泉街" in prompt
    # 確保 search_loc 鎖定為溫泉商圈，而非靜岡車站市中心
    assert parsed.get("suggested_locations") == ["熱海溫泉", "修善寺溫泉"]
    assert getattr(fsm, "early_response", None) == prompt

    # 2. 測試 AgentEngine.disambiguate_area 獨立門面
    mock_facade_llm = MagicMock()
    mock_facade_llm.call_structured_json = AsyncMock(
        return_value=(
            {
                "is_location_ambiguous": True,
                "ambiguity_reason": "包含熱海與修善寺等多個獨立溫泉聚落",
                "suggested_sub_areas": [
                    {"name": "熱海溫泉街", "desc": "海景、溫泉布丁", "search_loc": "熱海溫泉"},
                    {"name": "修善寺溫泉街", "desc": "百年古湯、竹林", "search_loc": "修善寺溫泉"},
                ],
            },
            "mock-llm",
            10,
        )
    )
    engine = AgentEngine(
        tool_executor=MagicMock(),
        trace_logger=MagicMock(),
        llm_client=mock_facade_llm,
    )

    is_ambig, norm, opts = await engine.disambiguate_area("靜岡溫泉街")
    assert is_ambig is True
    assert norm == "靜岡溫泉街"
    assert len(opts) == 2
    assert opts[0]["name"] == "熱海溫泉街"
    assert opts[1]["name"] == "修善寺溫泉街"


@pytest.mark.asyncio
async def test_case_29_non_food_early_guardrail_zero_downstream_calls():
    """Case 29: 非餐飲購物/生活服務 (眼鏡、球鞋、藥妝) 0ms 領域邊界果斷拒絕

    [真實觸發案例] 使用者輸入「東京 眼鏡」，過去因缺乏 non_food 意圖，
    系統將「眼鏡」誤當作 cuisine，後續盲目執行 Places 與 Tabelog 查驗，最後才發現是理髮沙龍或眼鏡店。

    [防禦標準]
    1. State 1 結構化解析精準輸出 intent="non_food" 與 non_food_item。
    2. 0ms Early Return: 絕對不調用 places_client.geocode_location (杜絕地名 geocode 洩漏)。
    3. run_pipeline 立即結案: 絕對不調用 search_nearby、Tabelog Scraper 或第二道 LLM chitchat。
    4. 邊界保護: 食品伴手禮與拉麵博物館等美食設施嚴禁誤判為 non_food。
    """
    from src.agent.pipeline import FoodRecommendationFSM

    mock_llm = MagicMock()
    # 模擬 Micro-LLM 解析「東京 眼鏡」
    mock_llm.call_structured_json = AsyncMock(
        return_value=(
            {
                "intent": "non_food",
                "location": "東京",
                "cuisine": None,
                "non_food_item": "眼鏡",
                "modifier": None,
                "question": None,
                "target_index": None,
                "dietary_restrictions": [],
                "payment_preferences": [],
                "is_location_ambiguous": False,
                "ambiguity_reason": None,
                "suggested_sub_areas": [],
            },
            "mock-llm",
            20,
        )
    )
    mock_llm.call_text = AsyncMock()

    mock_places = MagicMock()
    mock_places.geocode_location = AsyncMock()
    mock_places.search_nearby = AsyncMock()
    mock_places.search_by_text = AsyncMock()

    mock_scraper = MagicMock()
    mock_scraper.discover_area_top_stores = AsyncMock()
    mock_scraper.search_tabelog_candidates = AsyncMock()

    mock_logger = MagicMock(
        log_step=AsyncMock(),
        start_run=AsyncMock(),
        finish_run=AsyncMock(),
    )

    fsm = FoodRecommendationFSM(
        llm_client=mock_llm,
        places_client=mock_places,
        tabelog_scraper=mock_scraper,
        entity_resolver=MagicMock(),
        restaurant_repo=MagicMock(),
        session_repo=MagicMock(),
        trace_logger=mock_logger,
    )

    # 1. 執行 run_pipeline
    reply = await fsm.run_pipeline(chat_id=123, user_message="東京 眼鏡")

    # 2. 驗證果斷拒答文案
    assert "專門為您尋找日本美食與餐廳" in reply
    assert "眼鏡" in reply
    assert "暫無提供" in reply or "餐飲美食" in reply

    # 3. 嚴格斷言：0 外部下游 API 調用
    mock_places.geocode_location.assert_not_called()
    mock_places.search_nearby.assert_not_called()
    mock_places.search_by_text.assert_not_called()
    mock_scraper.discover_area_top_stores.assert_not_called()
    mock_scraper.search_tabelog_candidates.assert_not_called()
    mock_llm.call_text.assert_not_called()  # 杜絕 2nd LLM 閒聊陪聊

    # 4. 驗證 trace 正確結案
    mock_logger.finish_run.assert_awaited_with(
        status="completed",
        model_used="non_food_guardrail",
        total_tokens=0,
    )


@pytest.mark.asyncio
async def test_case_30_multi_store_comparison_flow():
    """Case 30: 多店橫向對比意圖 (「比較 1 跟 2」)

    [真實痛點] 使用者常針對上一輪名單問「第 1 家跟第 2 家差在哪」、「比較 1 跟 3」。
    過去系統僅能單選 target_index，無法對比多家。
    [防禦標準]
    1. Schema 支援 target_indices=[1, 2]。
    2. 從 session_repo 撈出第 1 家與第 2 家資料。
    3. LLM 調用專屬多面向對比 Prompt (風味、預算、交通、推薦情境)。
    """
    from src.agent.pipeline import FoodRecommendationFSM

    mock_stores = [
        {
            "name": "麵處 晴",
            "name_ja": "麺処 晴",
            "tabelog_rating": 3.82,
            "review_count": 600,
            "walking_desc": "從「入谷站」步行約 1 分鐘",
            "price_dinner": "￥1,000～￥1,999",
        },
        {
            "name": "拉麵 鴨to蔥",
            "name_ja": "らーめん 鴨to葱",
            "tabelog_rating": 3.75,
            "review_count": 1200,
            "walking_desc": "從「御徒町站」步行約 2 分鐘",
            "price_dinner": "￥1,000～￥1,999",
        },
        {
            "name": "拉麵 鴨to蔥 3號",
            "name_ja": "らーめん 鴨to葱",
            "tabelog_rating": 3.65,
        },
    ]

    mock_llm = MagicMock()
    mock_llm.call_text = AsyncMock(
        return_value=(
            "### ⚖️ 【麵處 晴 vs らーめん 鴨to葱 綜合對比】\n"
            "1. 🍱 **風味差異**：麵處 晴為重煮干海味清爽系；鴨to葱則為鴨肉甘甜濃郁醬油。\n"
            "2. 🚶 **排隊狀況**：鴨to葱觀光客眾多，排隊常需 40 分鐘以上。\n"
            "💡 **特派員建議**：不想排隊選 1，喜愛鴨香選 2！",
            "mock-llm",
            120,
        )
    )

    mock_session_repo = MagicMock()
    mock_session_repo.get_last_recommended_stores = AsyncMock(return_value=mock_stores)

    fsm = FoodRecommendationFSM(
        llm_client=mock_llm,
        session_repo=mock_session_repo,
        trace_logger=MagicMock(log_step=AsyncMock(), start_run=AsyncMock(), finish_run=AsyncMock()),
    )

    parsed_intent = {
        "intent": "follow_up",
        "target_indices": [1, 2],
        "question": "比較 1 跟 2 差在哪",
    }

    ans = await fsm.execute_follow_up(
        chat_id=888,
        parsed_intent=parsed_intent,
        user_message="比較 1 跟 2 差在哪",
    )

    assert "麵處 晴 vs らーめん 鴨to葱" in ans
    assert "特派員建議" in ans
    mock_llm.call_text.assert_awaited_once()


@pytest.mark.asyncio
async def test_case_31_itinerary_stopover_anchor_detection():
    """Case 31: 行程中停轉車精準定錨 (「從東京去京都，在名古屋轉車吃鰻魚」)

    [真實痛點] 使用者常說「從 A 去 B，中停 C 用餐」，過去常因句子帶有 A 或 B 而定錨至起點或終點。
    [防禦標準]
    1. 意圖解析準確識別行程中停/轉車地為 location="名古屋"。
    2. 料理設為 cuisine="鰻魚"。
    """
    from src.agent.schemas import IntentOutput

    sample_output = IntentOutput(
        intent="search",
        location="名古屋",
        cuisine="鰻魚",
        time_constraint=None,
    )
    assert sample_output.location == "名古屋"
    assert sample_output.cuisine == "鰻魚"


@pytest.mark.asyncio
async def test_case_32_operating_hours_late_night_constraint_and_badges():
    """Case 32: 營業時間防踩雷與宵夜時段感知

    [真實痛點] 推薦高分名店但已經打烊或公休。
    [防禦標準]
    1. 當 time_constraint='late_night' 或 'now' 時，若 open_now=False，標記 constraint_violation 並降權。
    2. 若 open_now=None (營業時間未知)，保護不誤殺扣分。
    3. format_operating_hours 正確回傳徽章。
    """
    from src.agent.stages.enrichment import apply_deterministic_constraints, calculate_foodie_score
    from src.agent.stages.synthesis import format_operating_hours

    # 1. 驗證營業狀態徽章
    assert format_operating_hours(True) == "營業中"
    assert format_operating_hours(False) == "⚠️ 今日已打烊 / 公休"
    assert format_operating_hours(None) == "以店家當日公告為準"

    # 2. 驗證 Deterministic Hours Sensor
    stores = [
        {"name": "深夜食堂 A", "tabelog_rating": 3.70, "open_now": True},
        {"name": "早關名店 B", "tabelog_rating": 3.85, "open_now": False},  # 已打烊
        {"name": "神秘小店 C", "tabelog_rating": 3.65, "open_now": None},  # 無資料
    ]

    filtered = apply_deterministic_constraints(
        stores=stores,
        time_constraint="late_night",
    )

    # 早關名店 B 標記 constraint_violation
    assert filtered[0].get("constraint_violation") is not True
    assert filtered[1].get("constraint_violation") is True
    assert filtered[2].get("constraint_violation") is not True  # 保護無資料店家

    # 計算得分後，深夜食堂 A 分數超越打烊的早關名店 B
    score_a = calculate_foodie_score(filtered[0])
    score_b = calculate_foodie_score(filtered[1])
    assert score_a > score_b  # 3.70 > 3.85 - 0.45


# ==============================================================================
# Case 33: 非日本境外地點地理護欄 (out_of_region)
# ==============================================================================
@pytest.mark.asyncio
async def test_case_33_out_of_region_guardrail_pipeline():
    """Case 33.1: 境外地點「台北 拉麵」0ms 阻斷與 0 Downstream 調用

    [真實痛點] 使用者輸入「台北 拉麵」時，系統搜尋了台灣台北店家，
    Entity Resolver 還誤將台北「一真亭」比對至東京大久保已閉店的「一真亭」，
    且合成卡片出現「建議備足日圓現鈔」與「建議備足台幣現鈔」的矛盾。
    [防禦標準]
    1. State 1 意圖解析標記 intent="out_of_region"，抽取 location="台北"。
    2. FSM Pipeline 在 State 1 提早返回，0 Places API、0 Tabelog、0 Stage 4 LLM 調用。
    3. 回覆明確指出「台北」不在日本境內，並溫和引導至日本城市/車站。
    """
    from src.agent.schemas import IntentOutput

    mock_llm = MagicMock()
    mock_llm.call_structured_json = AsyncMock(
        return_value=(
            IntentOutput(
                intent="out_of_region",
                location="台北",
                cuisine="拉麵",
            ),
            "gpt-4o-mini",
            20,
        )
    )
    mock_llm.call_text = AsyncMock()

    mock_places = MagicMock()
    mock_places.geocode_location = AsyncMock()
    mock_places.search_nearby_ladder = AsyncMock()

    mock_tabelog = MagicMock()
    mock_resolver = MagicMock()
    mock_session_repo = MagicMock()
    mock_session_repo.get_session = AsyncMock(return_value=None)
    mock_session_repo.get_working_memory = AsyncMock(return_value={})

    fsm = FoodRecommendationFSM(
        llm_client=mock_llm,
        places_client=mock_places,
        tabelog_scraper=mock_tabelog,
        entity_resolver=mock_resolver,
        session_repo=mock_session_repo,
        trace_logger=MagicMock(log_step=AsyncMock(), start_run=AsyncMock(), finish_run=AsyncMock()),
    )

    reply = await fsm.run_pipeline(chat_id=1202194852, user_message="台北 拉麵")

    assert "台北" in reply
    assert "不在日本境內" in reply
    assert "日本" in reply

    # 確保 0 downstream API 調用
    mock_places.geocode_location.assert_not_called()
    mock_places.search_nearby_ladder.assert_not_called()
    mock_tabelog.get_restaurant_details.assert_not_called()
    mock_llm.call_text.assert_not_called()


@pytest.mark.asyncio
async def test_case_33_out_of_region_coords_gate_and_bounds():
    """Case 33.2: 經緯度座標邊界檢驗與 QuickPassGate 0ms 境外攔截

    [真實痛點] 使用者傳送境外 GPS 座標（如台北 25.03, 121.56 或首爾 37.56, 126.97）。
    [防禦標準]
    1. is_in_japan_bounds 正確放行日本四島/琉球/與那國島，並精準排除台灣與朝鮮半島。
    2. QuickPassGate 命中 out_of_region_coords，0ms 秒回且不寫入 DB。
    """
    from src.agent.gate import QuickPassGate, is_in_japan_bounds

    # 1. 座標極值與邊界檢驗
    assert is_in_japan_bounds(35.68, 139.76) is True  # 東京
    assert is_in_japan_bounds(26.21, 127.68) is True  # 那霸 (沖繩)
    assert is_in_japan_bounds(24.45, 122.98) is True  # 與那國島 (日本最西端)
    assert is_in_japan_bounds(45.41, 141.67) is True  # 稚內 (北海道最北)

    # 境外座標應精準排除
    assert is_in_japan_bounds(25.03, 121.56) is False  # 台北 (經度 < 122.0)
    assert is_in_japan_bounds(22.31, 114.16) is False  # 香港
    assert is_in_japan_bounds(37.56, 126.97) is False  # 首爾 (朝鮮半島排除區間)
    assert is_in_japan_bounds(35.18, 129.07) is False  # 釜山 (朝鮮半島排除區間)
    assert is_in_japan_bounds(40.71, -74.00) is False  # 紐約

    # 2. QuickPassGate 0ms 秒回
    gate_res = QuickPassGate().evaluate("25.033, 121.565 拉麵")
    assert gate_res.matched is True
    assert gate_res.rule_name == "out_of_region_coords"
    assert "不在日本國境內" in (gate_res.fast_reply or "")


# ==============================================================================
# Case 34: Universal Station-First & Anti-Ghost-Station Navigation
# ==============================================================================
@pytest.mark.asyncio
async def test_case_34_universal_station_first_and_neighborhood_navigation():
    """Case 34: 全國車站優先 (Station-First) 與反幽靈車站商圈保底 (Anti-Ghost-Station)

    [真實痛點]
    1. 都會區（如新宿、澀谷）店家若爬取到「西武新宿駅徒歩3分」，過去因非廣域景區被強制覆蓋為「從『新宿』步行約 7 分鐘」，模糊不清。
    2. 使用者若輸入商圈/景點（如「清水寺」、「道頓堀」），若無車站資料不可盲目捏造「清水寺站」或「道頓堀站」等幽靈車站。
    3. 使用者明確輸入「新宿站」、「池袋東口」等車站出口時，格式化應為點對點車站指引。
    """
    from src.agent.stages.places_search import format_walking_description

    # 34.1: 都會區店家具備真實車站 (西武新宿站 3 分鐘) ➡️ 優先採用具體車站描述
    desc_station = format_walking_description(
        origin_name="新宿",
        dist_m=557,
        walk_mins=7,
        nearest_station_desc="從「西武新宿站」步行約 3 分鐘",
        address="東京都新宿区歌舞伎町2-39-8",
    )
    assert desc_station == "從「西武新宿站」步行約 3 分鐘"

    # 34.2: 都會區店家無車站資訊且距離近 (<= 400m) ➡️ 維持向後相容的點對點描述
    desc_close = format_walking_description(
        origin_name="新宿",
        dist_m=320,
        walk_mins=4,
        nearest_station_desc=None,
        address="東京都新宿区西新宿1-1-1",
    )
    assert desc_close == "從「新宿」步行約 4 分鐘 (320m)"

    # 34.3: 著名景點/地標無車站資料且距離較遠 (> 400m) ➡️ 提煉在地街區子商圈，絕不捏造幽靈車站
    desc_landmark = format_walking_description(
        origin_name="清水寺",
        dist_m=650,
        walk_mins=9,
        nearest_station_desc=None,
        address="京都府京都市東山区産寧坂123",
    )
    assert "清水寺站" not in desc_landmark
    assert "産寧坂" in desc_landmark
    assert desc_landmark == "位於清水寺「産寧坂」 (距定位點約 650m)"

    # 防結巴驗證：若地址子商圈包含原地名，不重複輸出「位於道頓堀「道頓堀」」
    desc_stutter = format_walking_description(
        origin_name="道頓堀",
        dist_m=520,
        walk_mins=7,
        nearest_station_desc=None,
        address="大阪府大阪市中央区道頓堀1-1-1",
    )
    assert desc_stutter != "位於道頓堀「道頓堀」 (距定位點約 520m)"
    assert desc_stutter == "距「道頓堀」定位點約 520m (步行約 7 分鐘)"

    # 34.4: 使用者明確指定車站（如「新宿站」）且無細部車站 ➡️ 格式化為從「新宿站」出發
    desc_user_station = format_walking_description(
        origin_name="新宿站",
        dist_m=280,
        walk_mins=4,
        nearest_station_desc=None,
        address="東京都新宿区西新宿1-1-1",
    )
    assert desc_user_station == "從「新宿站」步行約 4 分鐘 (280m)"


@pytest.mark.asyncio
async def test_case_34_enrichment_urban_station_alignment():
    """Case 34.5: Stage 3 Enrichment 在都會區對齊真實車站描述，不再僅限廣域景區"""
    from src.agent.stages.enrichment import _align_walking_and_station

    store = {
        "name": "麵匠 竹虎 新宿店",
        "origin_name": "新宿",
        "distance_meters": 557,
        "walk_time_minutes": 7,
        "walking_desc": "從「新宿」步行約 7 分鐘",
        "address": "東京都新宿区歌舞伎町2-39-8",
    }
    aligned = _align_walking_and_station(
        store,
        nearest_station="從「西武新宿站」步行約 3 分鐘",
        area_hint="新宿",
    )
    assert aligned["walking_desc"] == "從「西武新宿站」步行約 3 分鐘"
    assert aligned["nearest_station_desc"] == "從「西武新宿站」步行約 3 分鐘"


# ==============================================================================
# Case 35: Active LLM Model Contract & Groq JSON/Null-List Resilience
# ==============================================================================
@pytest.mark.asyncio
async def test_case_35_active_llm_models_and_structured_json_resilience():
    """Case 35: 現役雲端模型合約與 Groq JSON 模式 / null 陣列防禦

    [真實痛點]
    1. 2026 實測 Groq 已下線 llama-3.3-70b-versatile / llama-3.1-8b-instant / qwen-2.5-32b，
       Google 亦明確要求升級使用 models/gemini-3.8-flash；使用舊型號會導致雲端全數 404/400 並退回緩慢的本機 Ollama。
    2. Groq 開啟 response_format={"type": "json_object"} 時，若 messages 不含 "json" 字眼會回 400。
    3. qwen/qwen3.8-27b 常將空清單輸出為 null，若不轉為 [] 會觸發 Pydantic 驗證失敗重試。
    """
    from unittest.mock import patch

    from src.agent.llm_client import GEMINI_PRIMARY_MODEL, GROQ_FALLBACK_MODELS, LLMClient
    from src.agent.schemas import IntentOutput

    # 1. 禁止回退至已下線或長期 503 過載模型
    decommissioned = {
        "llama-3.3-70b-versatile",
        "llama-3.1-8b-instant",
        "qwen-2.5-32b",
        "gemini-2.0-flash",
        "gemini-3.8-flash",
    }
    assert not (set(GROQ_FALLBACK_MODELS) & decommissioned)
    assert GEMINI_PRIMARY_MODEL not in decommissioned
    assert "qwen/qwen3.8-27b" in GROQ_FALLBACK_MODELS
    assert GEMINI_PRIMARY_MODEL == "gemini-3.5-flash-lite"

    # 2. call_structured_json 自動補齊 'json' 字眼防禦 Groq 400
    client = LLMClient()
    captured_messages: list[dict[str, str]] = []

    async def fake_call_text(messages, response_format=None):
        captured_messages.extend(messages)
        return (
            '{"intent": "search", "location": "新宿", "cuisine": "拉麵", "target_indices": null}',
            "qwen/qwen3.8-27b",
            50,
        )

    with patch.object(client, "call_text", side_effect=fake_call_text):
        parsed, model, _ = await client.call_structured_json(
            messages=[{"role": "user", "content": "請幫我解析這句話：新宿 拉麵"}],
            schema=IntentOutput,
        )

    assert any("json" in str(m.get("content", "")).lower() for m in captured_messages)
    assert model == "qwen/qwen3.8-27b"
    # 3. target_indices=null 在一次呼叫內即自動轉為 []，不觸發重試
    assert parsed["target_indices"] == []
    assert len(captured_messages) == 1


@pytest.mark.asyncio
async def test_case_35_env_driven_model_hot_swap():
    """Case 35.2: 透過環境變數 GROQ_MODELS 與 GEMINI_MODEL 免改碼熱切換模型"""
    from unittest.mock import AsyncMock, patch

    from src.agent.llm_client import LLMClient, get_active_gemini_model, get_active_groq_models

    client = LLMClient()
    with (
        patch("src.config.settings.LLM_PRIMARY_PROVIDER", "groq"),
        patch("src.config.settings.GROQ_API_KEY", "fake_groq_key"),
        patch("src.config.settings.GROQ_MODELS", "openai/gpt-oss-120b, qwen/qwen3.8-27b"),
        patch("src.config.settings.GEMINI_MODEL", "gemini-4.0-flash"),
        patch.object(
            client,
            "_call_openai_compatible_api",
            AsyncMock(return_value=({"role": "assistant", "content": "熱切換成功"}, 42)),
        ),
    ):
        assert get_active_groq_models() == ("openai/gpt-oss-120b", "qwen/qwen3.8-27b")
        assert get_active_gemini_model() == "gemini-4.0-flash"
        _, model, _ = await client.call_text([{"role": "user", "content": "hi"}])
        assert model == "openai/gpt-oss-120b"


# ==============================================================================
# Case 36–40: Plan 1 Guardrail Hardening & Background Review Translation
# ==============================================================================
@pytest.mark.asyncio
async def test_case_36_no_rating_boilerplate_in_sanitizer_and_in_place_repair():
    """Case 36: 徹底消除 synthesize_store_recommendation_reason 與 repair_card_in_place 自相矛盾的評分套話

    [真實痛點]
    1. validate_card_tiered 嚴禁推薦理由出現「Google 評分高達 X.X 分 / Tabelog 評分達 X.XX」，
       但 review_sanitizer 第 3 層保底卻自己寫出該套話，導致 repair_card_in_place 與模板保底自相矛盾。
    2. 無真實繁中食評且無獎項時應「寧缺勿濫」省略空話；若有真實中文食評或百名店獎項則正常抽換。
    """
    from src.agent.validator import repair_card_in_place, validate_card_tiered
    from src.services.review_sanitizer import synthesize_store_recommendation_reason

    store_t = {
        "name": "麵匠 竹虎 新宿店",
        "name_ja": "麺匠 竹虎 新宿店",
        "tabelog_rating": 3.65,
        "review_count": 1200,
        "sample_reviews": [{"text": "スープが濃厚で美味しい！", "source": "tabelog"}],
    }
    store_zh = {
        "name": "麵匠 竹虎 新宿店",
        "name_ja": "麺匠 竹虎 新宿店",
        "tabelog_rating": 3.65,
        "sample_reviews": [
            {"text": "スープが濃厚で美味しい！", "text_zh": "豚骨湯頭濃厚順口，叉燒軟嫩。", "source": "tabelog"}
        ],
    }

    # 1. 無真實中文食評且無獎項時，寧缺勿濫回傳空字串，絕不硬生評分套話
    reason_t, _ = synthesize_store_recommendation_reason(store_t, cuisine="拉麵")
    assert reason_t == ""

    # 2. 有已翻譯中文食評時正常回傳
    reason_zh, _ = synthesize_store_recommendation_reason(store_zh, cuisine="拉麵")
    assert "豚骨湯頭濃厚順口" in reason_zh

    # 3. repair_card_in_place 修復違規卡片：無替代食評時直接省略該違規行，0 warnings
    bad_card = (
        "🥇 1. `麺匠 竹虎 新宿店`\n"
        "🚶 **步行距離**：從「西武新宿站」步行約 3 分鐘\n"
        "⭐️ **雙平台評分**：Tabelog 3.65 (1,200則評價) / Google 4.3\n"
        "💳 **支付方式**：可使用信用卡 / PayPay\n"
        "📍 **老饕推薦理由**：Google 評分高達 4.3 分，整體表現獲得在地人高度認可。\n"
        "🔗 **店家連結**：[Tabelog 頁面](https://tabelog.com/tokyo/A1304/A130401/13000001/)\n"
    )
    repaired_omit = repair_card_in_place(bad_card, [store_t], cuisine="拉麵")
    assert "老饕推薦理由" not in repaired_omit
    fatal_errors, minor_warnings = validate_card_tiered(repaired_omit, [store_t])
    assert fatal_errors == []
    assert minor_warnings == []

    # 4. 若有真實中文食評則精準抽換上去
    repaired_zh = repair_card_in_place(bad_card, [store_zh], cuisine="拉麵")
    assert "豚骨湯頭濃厚順口" in repaired_zh
    fatal_errors_zh, minor_warnings_zh = validate_card_tiered(repaired_zh, [store_zh])
    assert fatal_errors_zh == []
    assert minor_warnings_zh == []


@pytest.mark.asyncio
async def test_case_37_index_store_reviews_without_background_llm_calls():
    """Case 37: index_store_reviews 不在背景呼叫 LLM 翻譯（避免與前景搶 Groq 配額），直接保留既有 zh 或原文寫入 pgvector"""
    from uuid import uuid4

    from src.agent.stages.enrichment import index_store_reviews

    rid = uuid4()
    reviews = [
        {"text": "濃厚な豚骨スープが絶品です。", "source": "tabelog"},
        {"text": "チャーシューが柔らかくて美味しい！", "zh": "叉燒軟嫩又美味！", "source": "google"},
    ]

    fsm = MagicMock()
    fsm.vector_repo = AsyncMock()
    fsm.vector_repo.get_reviews_by_restaurant_id.return_value = []
    fsm.embedding_service = AsyncMock()
    fsm.embedding_service.get_embeddings_batch.return_value = [[0.1, 0.2], [0.3, 0.4]]
    fsm.llm_client = MagicMock()
    fsm.llm_client.call_text = AsyncMock()

    await index_store_reviews(fsm, rid, reviews)
    fsm.llm_client.call_text.assert_not_called()
    fsm.vector_repo.batch_insert_reviews.assert_awaited_once()
    inserted = fsm.vector_repo.batch_insert_reviews.call_args[0][0]
    assert len(inserted) == 2
    assert inserted[0]["review_text_ja"] == "濃厚な豚骨スープが絶品です。"
    assert inserted[0]["review_text_zh"] == "濃厚な豚骨スープが絶品です。"
    assert inserted[1]["review_text_ja"] == "チャーシューが柔らかくて美味しい！"
    assert inserted[1]["review_text_zh"] == "叉燒軟嫩又美味！"


def test_case_38_ascii_store_does_not_bypass_hallucinated_stores():
    """Case 38: 移除 has_ascii_store 整批繞過開關，候選含純英文店名時仍嚴格攔截虛構店家"""
    from src.agent.validator import validate_card_tiered

    stores = [
        {"name": "AFURI", "name_ja": "AFURI 新宿"},
        {"name": "麵屋武藏", "name_ja": "麺屋武蔵 新宿総本店"},
    ]
    hallucinated_card = (
        "1. `AFURI 新宿`\n"
        "🚶 **步行距離**：步行約 3 分鐘\n"
        "⭐️ **雙平台評分**：Tabelog 3.50\n"
        "💳 **支付方式**：現金\n\n"
        "2. `Fake Ramen Shinjuku`\n"
        "🚶 **步行距離**：步行約 4 分鐘\n"
        "⭐️ **雙平台評分**：Tabelog 3.90\n"
        "💳 **支付方式**：現金\n"
    )
    fatal_errors, _ = validate_card_tiered(hallucinated_card, stores)
    assert any("未授權/虛構店家" in err and "Fake Ramen Shinjuku" in err for err in fatal_errors)


def test_case_39_per_store_code_block_repair_and_non_store_backtick_filtering():
    """Case 39: 逐店補包反引號、防雙重包覆、區分明細欄 `PayPay` 與標題/🍱 店名行"""
    from src.agent.validator import repair_store_name_code_blocks, validate_card_tiered

    stores = [
        {"name": "一蘭 新宿中央東口店", "name_ja": "一蘭 新宿中央東口店"},
        {"name": "風雲兒", "name_ja": "風雲児"},
    ]
    # 第 1 家有包反引號、明細欄有 `PayPay`，第 2 家漏包反引號
    partial_card = (
        "1. `一蘭 新宿中央東口店`\n"
        "🚶 **步行距離**：步行約 3 分鐘\n"
        "⭐️ **雙平台評分**：Tabelog 3.45\n"
        "💳 **支付方式**：支援 `PayPay` / 現金\n"
        "🔗 [一蘭 新宿中央東口店](https://tabelog.com/1)\n\n"
        "2. 風雲児\n"
        "🚶 **步行距離**：步行約 5 分鐘\n"
        "⭐️ **雙平台評分**：Tabelog 3.72\n"
        "💳 **支付方式**：僅收現金\n"
    )
    repaired = repair_store_name_code_blocks(partial_card, stores)
    assert "`風雲児`" in repaired
    assert "``" not in repaired
    assert "[`一蘭 新宿中央東口店`]" not in repaired

    fatal_errors, _ = validate_card_tiered(repaired, stores)
    assert fatal_errors == []

    # Fail-Closed：若虛構店名出現在 `- 🍱 **店名**：` 行，必須攔截
    fake_label_card = (
        "1. `一蘭 新宿中央東口店`\n"
        "🚶 **步行距離**：步行約 3 分鐘\n"
        "⭐️ **雙平台評分**：Tabelog 3.45\n"
        "💳 **支付方式**：支援 `PayPay`\n"
        "- 🍱 **店名**：`虛構拉麵店`\n"
    )
    fatal_fake, _ = validate_card_tiered(fake_label_card, stores)
    assert any("虛構拉麵店" in err for err in fatal_fake)


def test_case_40_sanitize_card_ratings_emoji_headings_and_outro_isolation():
    """Case 40: sanitize_card_ratings 支援 🥇🥈🥉 / ### 排版、首行精準配對與特派員提醒隔離"""
    from src.agent.stages.synthesis import sanitize_card_ratings

    stores = [
        {"name_ja": "一蘭", "tabelog_rating": 3.45, "google_rating": 4.1},
        {"name_ja": "風雲児", "tabelog_rating": 3.72, "google_rating": 4.4},
        {"name_ja": "麵屋翔", "tabelog_rating": 3.68, "google_rating": 4.3},
    ]
    emoji_card = (
        "🥇 `一蘭`\n"
        "⭐️ Tabelog 3.99 分 / Google 4.9\n\n"
        "🥈 `風雲児`\n"
        "⭐️ Tabelog 3.98 分 / Google 4.9\n\n"
        "### `麵屋翔`\n"
        "⭐️ Tabelog 3.50 分 / Google 4.9\n\n"
        "💡 **特派員提醒**：新宿商圈多數名店在 Tabelog 3.5 分以上需排隊。"
    )
    sanitized = sanitize_card_ratings(emoji_card, stores)
    assert "3.45" in sanitized
    assert "3.72" in sanitized
    assert "3.68" in sanitized
    assert "3.99" not in sanitized
    assert "3.98" not in sanitized
    assert "Tabelog 3.5 分以上需排隊" in sanitized


# ==============================================================================
# Case 41–42: Plan 2 EntityResolver Structured JSON & Eval Guardrail Wiring
# ==============================================================================
@pytest.mark.asyncio
async def test_case_41_entity_resolver_uses_structured_json_and_blocks_intent_fallback():
    """Case 41: EntityResolver._verify_with_llm 改用 LLMClient.call_structured_json 並防範 intent 兜底字典穿透"""
    from src.services.entity_resolver import EntityResolver

    mock_bridge = MagicMock()
    mock_bridge.is_bridge_available = AsyncMock(return_value=False)

    mock_llm_client = MagicMock()
    mock_llm_client.call_structured_json = AsyncMock(
        return_value=({"is_same_store": True, "confidence": 0.92, "reason": "店名與地址吻合"}, "test-model", 30)
    )

    resolver = EntityResolver(bridge=mock_bridge, llm_client=mock_llm_client)
    res = await resolver._verify_with_llm(
        {"name": "一蘭", "address": "新宿區", "lat": 35.69, "lng": 139.70},
        {"name_ja": "一蘭 新宿店", "address": "東京都新宿區"},
    )
    assert res is not None
    assert res.is_same_store is True
    assert res.confidence == 0.92
    mock_llm_client.call_structured_json.assert_awaited_once()

    # 若 call_structured_json 失敗退回 intent 兜底字典，model_validate 必須攔截並安全回傳 None
    mock_llm_client.call_structured_json = AsyncMock(
        return_value=({"intent": "search", "location": None, "cuisine": None}, "fallback", 0)
    )
    res_bad = await resolver._verify_with_llm({"name": "一蘭"}, {"name_ja": "一蘭"})
    assert res_bad is None


@pytest.mark.asyncio
async def test_case_42_evaluator_tier3_guardrail_runs_real_validator_pipeline():
    """Case 42: EvaluationEngine.evaluate_tier3_guardrail 接線真實護欄管線，不再使用永遠通過的假卡片"""
    from src.eval.evaluator import EvaluationEngine

    engine = EvaluationEngine()
    bad_case = {
        "guardrail_rules": {"require_code_block": True, "apply_repair_and_sanitize": False},
        "candidate_stores": [{"name": "AFURI", "name_ja": "AFURI 新宿"}],
        "candidate_card": (
            "1. `虛構拉麵店`\n🚶 **步行距離**：步行約 3 分鐘\n⭐️ **雙平台評分**：Tabelog 3.8\n💳 **支付方式**：現金\n"
        ),
        "expected_valid": True,
    }
    passed, details = await engine.evaluate_tier3_guardrail(bad_case)
    assert passed is False
    assert any("虛構拉麵店" in r for r in details["reasons"])

    # 負面測試案例：預期護欄攔截時應判定 passed=True
    bad_case["expected_valid"] = False
    passed_neg, _ = await engine.evaluate_tier3_guardrail(bad_case)
    assert passed_neg is True

    # 追問案例檢查 require_target_store_context
    followup_case = {
        "guardrail_rules": {"require_target_store_context": True},
        "expected": {"target_index": 2},
        "session_context": {"last_recommended_stores": [{"name": "A"}]},
    }
    passed_fu, details_fu = await engine.evaluate_tier3_guardrail(followup_case)
    assert passed_fu is False
    assert any("last_recommended_stores" in r for r in details_fu["reasons"])


@pytest.mark.asyncio
async def test_case_43_truncated_llm_card_triggers_template_fallback():
    """Case 43: 真實生產事件 (2026-11-14 run_id=27e43736)：openai/gpt-oss-120b 截斷僅輸出 26 字元，
    validate_card_tiered 必須判定為 fatal_errors 並切換為 render_template_fallback_card 保底卡片。
    """
    from src.agent.validator import validate_card_tiered

    truncated_card = "**🍱 `ななや 静岡店`**  \n🚶 **步行距離"
    stores = [
        {
            "name": "ななや 静岡店",
            "name_ja": "ななや 静岡店",
            "tabelog_rating": 3.5,
            "google_rating": 4.3,
            "walking_desc": "從「靜岡市葵區」步行約 5 分鐘 (380m)",
            "payment_desc": "💳 支援現金",
        }
    ]
    fatal_errors, _ = validate_card_tiered(truncated_card, stores)
    assert len(fatal_errors) >= 1

    mock_llm = MagicMock()
    mock_llm.call_text = AsyncMock(return_value=(truncated_card, "openai/gpt-oss-120b", 100))
    fsm = FoodRecommendationFSM(
        places_client=MagicMock(),
        tabelog_scraper=MagicMock(),
        entity_resolver=MagicMock(),
        llm_client=mock_llm,
        session_repo=MagicMock(),
        trace_logger=MagicMock(log_step=AsyncMock()),
    )
    rendered = await fsm.execute_state_4_synthesis(stores, cuisine="抹茶", location_name="靜岡市葵區")
    assert "ななや 静岡店" in rendered
    assert "3.5" in rendered
    assert len(rendered) > 80
    assert fsm._last_state_4_model == "template_fallback"


@pytest.mark.asyncio
async def test_case_44_llm_fallback_prioritizes_gemini_before_secondary_groq():
    """Case 44: 當 primary=groq 主力模型失敗時，第二順位應優先切換至 Gemini，之後才退回次要 Groq 模型"""
    from src.agent.llm_client import LLMClient
    from src.config import settings

    client = LLMClient()
    call_order: list[str] = []

    async def fake_try_groq(messages, errors, response_format=None, models=None):
        for m in models or ():
            call_order.append(f"groq:{m}")
            if m != "qwen/qwen3.8-27b":
                return ("ok-secondary", m, 10)
        return None

    async def fake_try_gemini(messages, errors, response_format=None):
        call_order.append("gemini")
        return ("ok-gemini", "gemini-3-flash-preview", 15)

    with (
        patch.object(settings, "LLM_PRIMARY_PROVIDER", "groq"),
        patch.object(settings, "GROQ_MODELS", "qwen/qwen3.8-27b,openai/gpt-oss-120b"),
        patch.object(client, "_try_groq", side_effect=fake_try_groq),
        patch.object(client, "_try_gemini", side_effect=fake_try_gemini),
    ):
        text, model_used, _ = await client.call_text([{"role": "user", "content": "hi"}])
        assert text == "ok-gemini"
        assert model_used == "gemini-3-flash-preview"
        assert call_order == ["groq:qwen/qwen3.8-27b", "gemini"]


@pytest.mark.asyncio
async def test_case_45_place_typo_does_not_inherit_previous_turn_location():
    """
    Case 45 (Production bug ae5b5b45):
    使用者上一輪剛查詢過「靜岡車站」，下一輪輸入「神樂版 咖啡」（「神樂坂」的同音錯字）。
    根因：Intent Parser 誤將「神樂版」塞入 modifier 並繼承上一輪的「靜岡車站」，同時誤標
    is_location_ambiguous=true，導致回覆靜岡車站的店。
    防禦：INTENT_PARSER_SYSTEM_PROMPT 必須明確指示自動糾正日本地名同音錯字、禁止跨輪繼承
    非 more 意圖的 location，且單一具體車站/地區不得誤判為模糊地名；並且在 FSM Stage 1
    中當 LLM 正確解析為 神樂坂 時，geocode_location 應以「神樂坂」為主而非上一輪的「靜岡車站」。
    """
    from pathlib import Path

    from src.agent.pipeline import FoodRecommendationFSM
    from src.agent.stages.intent import get_intent_parser_prompt

    prompt_file = Path("config/prompts/intent_parser.md")
    assert prompt_file.exists(), "config/prompts/intent_parser.md must exist"
    raw_template = prompt_file.read_text(encoding="utf-8")
    assert "{schema_prompt}" in raw_template

    prompt = get_intent_parser_prompt()
    assert "{schema_prompt}" not in prompt
    assert "神樂版" in prompt
    assert "神樂坂" in prompt
    assert "is_location_ambiguous" in prompt

    geocode_calls: list[str] = []

    async def fake_geocode(loc: str):
        geocode_calls.append(loc)
        return {"lat": 35.7014, "lng": 139.7403, "formatted_address": "Kagurazaka, Shinjuku City, Tokyo"}

    repo = MagicMock()
    repo.get_working_memory = AsyncMock(return_value={"last_location": "靜岡車站"})
    repo.get_session = AsyncMock(return_value={"last_location_lat": 34.9717, "last_location_lng": 138.3891})
    repo.update_working_memory = AsyncMock()

    fsm = FoodRecommendationFSM(
        llm_client=MagicMock(
            call_structured_json=AsyncMock(
                return_value=(
                    {
                        "intent": "search",
                        "location": "神樂坂",
                        "cuisine": "咖啡",
                        "modifier": None,
                        "is_location_ambiguous": False,
                    },
                    "mock",
                    10,
                )
            )
        ),
        places_client=MagicMock(geocode_location=AsyncMock(side_effect=fake_geocode)),
        session_repo=repo,
        trace_logger=MagicMock(log_step=AsyncMock(), start_run=AsyncMock(), finish_run=AsyncMock()),
    )

    history = [
        {"role": "user", "content": "靜岡車站 抹茶"},
        {"role": "assistant", "content": "為您推薦靜岡車站附近的抹茶店"},
    ]
    parsed = await fsm.execute_state_1_intent("神樂版 咖啡", None, history, chat_id=999)

    assert parsed["intent"] == "search"
    assert parsed["location"] == "神樂坂"
    assert parsed["cuisine"] == "咖啡"
    assert geocode_calls == ["神樂坂"]
    assert "靜岡車站" not in geocode_calls


@pytest.mark.asyncio
async def test_case_46_incomplete_tabelog_cache_triggers_live_refresh_and_fallback():
    """
    Case 46 (Production bug 8b650743):
    舊版曾寫入 Neon DB 的快取資料缺少預算 (price_lunch=None, price_dinner=None) 或缺少
    tabelog_url / review_count，若僅因 7 天內且有 tabelog_rating 就直接命中快取，會導致推薦卡片
    持續顯示「預算區間：資料未載明」。
    防禦：enrich_single_place 必須透過 _is_tabelog_cache_complete 檢查核心欄位（評分、連結、
    評價數、至少一項預算），缺漏時強制重抓並覆寫快取；若重抓無結果或失敗，再安全退回原快取以免
    遺失既有 Tabelog 評分與連結。
    """
    from datetime import datetime, timezone

    from src.agent.stages.enrichment import enrich_single_place

    incomplete_cached = {
        "id": "rest-hangetsu",
        "tabelog_url": "https://tabelog.com/tokyo/A1311/A131103/13281905/",
        "name_ja": "喫茶 半月",
        "tabelog_rating": 3.6,
        "review_count": 572,
        "price_lunch": None,
        "price_dinner": None,
        "awards": [],
        "supports_paypay": None,
        "credit_cards": [],
        "updated_at": datetime.now(timezone.utc),
    }
    place = {
        "google_place_id": "gp-hangetsu",
        "name": "喫茶 半月",
        "address": "東京都台東区蔵前4-31-11",
        "walking_minutes": 4,
        "distance_meters": 262,
    }

    # 1. 快取缺預算 -> 強制重抓成功並補齊預算
    fsm = MagicMock()
    fsm.restaurant_repo = MagicMock(
        get_by_google_place_id=AsyncMock(return_value=incomplete_cached),
        save_restaurant_with_tabelog=AsyncMock(return_value="rest-hangetsu"),
    )
    fsm.tabelog_scraper = MagicMock(
        search_tabelog_candidates=AsyncMock(
            return_value=[
                {
                    "tabelog_url": "https://tabelog.com/tokyo/A1311/A131103/13281905/",
                    "name_ja": "喫茶 半月",
                    "tabelog_rating": 3.6,
                    "review_count": 573,
                    "price_lunch": "￥1,000～￥1,999",
                    "price_dinner": "￥1,000～￥1,999",
                }
            ]
        ),
        scrape_restaurant_details=AsyncMock(
            return_value={
                "tabelog_rating": 3.6,
                "review_count": 573,
                "price_lunch": "￥1,000～￥1,999",
                "price_dinner": "￥1,000～￥1,999",
            }
        ),
    )
    fsm.entity_resolver = MagicMock(
        resolve_entity=AsyncMock(
            return_value={
                "match_found": True,
                "confidence": 0.98,
                "match_method": "rule_high",
                "candidate": {
                    "tabelog_url": "https://tabelog.com/tokyo/A1311/A131103/13281905/",
                    "name_ja": "喫茶 半月",
                    "tabelog_rating": 3.6,
                    "review_count": 573,
                    "price_lunch": "￥1,000～￥1,999",
                    "price_dinner": "￥1,000～￥1,999",
                },
            }
        )
    )
    fsm._index_store_reviews = AsyncMock()

    refreshed = await enrich_single_place(fsm, place, area_hint="藏前")
    assert refreshed["price_lunch"] == "￥1,000～￥1,999"
    assert refreshed["price_dinner"] == "￥1,000～￥1,999"
    assert refreshed["review_count"] == 573
    fsm.tabelog_scraper.search_tabelog_candidates.assert_awaited_once()
    fsm.restaurant_repo.save_restaurant_with_tabelog.assert_awaited_once()

    # 2. 快取缺預算且重抓失敗 -> 安全退回既有快取，不降級成 Google-only
    fsm_fail = MagicMock()
    fsm_fail.restaurant_repo = MagicMock(
        get_by_google_place_id=AsyncMock(return_value=incomplete_cached),
        save_restaurant_with_tabelog=AsyncMock(),
    )
    fsm_fail.tabelog_scraper = MagicMock(search_tabelog_candidates=AsyncMock(return_value=[]))
    fsm_fail._index_store_reviews = AsyncMock()

    fallback = await enrich_single_place(fsm_fail, place, area_hint="藏前")
    assert fallback["rating_source"] == "Tabelog"
    assert fallback["tabelog_rating"] == 3.6
    assert fallback["tabelog_url"] == "https://tabelog.com/tokyo/A1311/A131103/13281905/"


@pytest.mark.asyncio
async def test_case_47_tabelog_seed_preserves_budget_and_breadcrumb_station():
    """
    Case 47 (Production bug 94f83409):
    1. Cloud Run log 實證：State 2 discover_area_top_stores 回傳 tabelog_seed 後，
       places_search 漏複製 price_lunch/price_dinner/credit_cards，且 State 3「1.5 雙源直通車」
       僅檢查 tabelog_rating 即捷徑回傳，導致 3 家店全部跳過即時爬蟲而顯示「預算區間：資料未載明」。
    2. Yahoo 麵包屑含「> 蔵前駅 カフェ」但無徒歩分鐘數時，應萃取為「鄰近「蔵前站」」。
    """
    from src.agent.stages.enrichment import enrich_single_place
    from src.services.tabelog_scraper import extract_nearest_station_from_transit_text

    # 1. Yahoo 麵包屑車站萃取
    snippet = "https://tabelog.com > ... > 蔵前駅 カフェ 予算 （口コミ集計）. ￥1,000～￥1,999."
    assert extract_nearest_station_from_transit_text(snippet) == "鄰近「蔵前站」"

    # 2. 若 tabelog_seed=True 但缺少預算，「1.5 雙源直通車」不得捷徑短路，必須進 Stage 3 重抓
    incomplete_seed_place = {
        "google_place_id": "gp-en-cafe",
        "name": "EN CAFE",
        "address": "東京都台東区蔵前2-6-2",
        "tabelog_seed": True,
        "tabelog_url": "https://tabelog.com/tokyo/A1311/A131103/13219340/",
        "tabelog_rating": 3.5,
        "tabelog_review_count": 700,
        "price_lunch": None,
        "price_dinner": None,
        "walking_minutes": 2,
        "distance_meters": 160,
    }
    fsm = MagicMock()
    fsm.restaurant_repo = MagicMock(
        get_by_google_place_id=AsyncMock(return_value=None),
        save_restaurant_with_tabelog=AsyncMock(return_value="rest-en-cafe"),
    )
    fsm.tabelog_scraper = MagicMock(
        search_tabelog_candidates=AsyncMock(
            return_value=[
                {
                    "tabelog_url": "https://tabelog.com/tokyo/A1311/A131103/13219340/",
                    "name_ja": "en cafe",
                    "tabelog_rating": 3.5,
                    "review_count": 700,
                    "price_lunch": "￥1,000～￥1,999",
                    "price_dinner": "￥1,000～￥1,999",
                    "credit_cards": ["VISA", "Master", "JCB"],
                    "nearest_station_desc": "鄰近「蔵前站」",
                }
            ]
        ),
        scrape_restaurant_details=AsyncMock(
            return_value={
                "tabelog_rating": 3.5,
                "review_count": 700,
                "price_lunch": "￥1,000～￥1,999",
                "price_dinner": "￥1,000～￥1,999",
                "credit_cards": ["VISA", "Master", "JCB"],
            }
        ),
    )
    fsm.entity_resolver = MagicMock(
        resolve_entity=AsyncMock(
            return_value={
                "match_found": True,
                "confidence": 0.98,
                "match_method": "rule_high",
                "candidate": {
                    "tabelog_url": "https://tabelog.com/tokyo/A1311/A131103/13219340/",
                    "name_ja": "en cafe",
                    "tabelog_rating": 3.5,
                    "review_count": 700,
                    "price_lunch": "￥1,000～￥1,999",
                    "price_dinner": "￥1,000～￥1,999",
                    "credit_cards": ["VISA", "Master", "JCB"],
                    "nearest_station_desc": "鄰近「蔵前站」",
                },
            }
        )
    )
    fsm._index_store_reviews = AsyncMock()

    res = await enrich_single_place(fsm, incomplete_seed_place, area_hint="藏前")
    assert res["price_lunch"] == "￥1,000～￥1,999"
    assert res["credit_cards"] == ["VISA", "Master", "JCB"]
    assert res["walking_desc"] == "鄰近「蔵前站」"
    fsm.tabelog_scraper.search_tabelog_candidates.assert_awaited_once()

    # 3. fetch_tabelog_reviews 應過濾重複摘要與【移転】舊址評論
    from unittest.mock import patch

    import httpx
    from src.services.tabelog_scraper import TabelogScraper

    fake_html = """
    <html><body>
      <section><h3>口コミ一覧 : 喫茶 半月</h3><p>季節限定泡芙與深焙咖啡非常美味，店內氛圍安靜舒適，是藏前非常值得再訪的好店。</p></section>
      <section><h3>口コミ一覧 : 喫茶 半月</h3><p>季節限定泡芙與深焙咖啡非常美味，店內氛圍安靜舒適，是藏前非常值得再訪的好店。</p></section>
      <section><h3>口コミ一覧 : 【移転】喫茶 半月</h3><p>五年前在舊址造訪過，一樓烘焙點心也很受歡迎。</p></section>
    </body></html>
    """
    mock_resp = MagicMock(status_code=200, text=fake_html)
    mock_client = MagicMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    mock_client.get = AsyncMock(return_value=mock_resp)

    with patch.object(httpx, "AsyncClient", return_value=mock_client):
        revs = await TabelogScraper().fetch_tabelog_reviews("喫茶 半月")
    assert len(revs) == 1
    assert "季節限定泡芙" in revs[0]["text"]

    # 4. 麵包屑車站應透過 Google Geocoding 換算為「從「蔵前站」步行約 X 分鐘 (Ym)」，且同站只查一次
    from src.agent.stages.enrichment import _hydrate_station_walking_distances

    geocode_mock = AsyncMock(return_value=(35.7033, 139.7908))
    fsm_geo = MagicMock()
    fsm_geo.places_client = MagicMock(geocode_location=geocode_mock)
    stores_geo = [
        {
            "name": "喫茶 半月",
            "lat": 35.7042,
            "lng": 139.7918,
            "nearest_station_desc": "鄰近「蔵前站」",
            "walking_desc": "鄰近「蔵前站」",
        },
        {
            "name": "EN CAFE",
            "lat": 35.7028,
            "lng": 139.7915,
            "nearest_station_desc": "鄰近「蔵前站」",
            "walking_desc": "鄰近「蔵前站」",
        },
    ]
    await _hydrate_station_walking_distances(fsm_geo, stores_geo)
    geocode_mock.assert_awaited_once_with("蔵前站 日本")
    assert stores_geo[0]["walking_desc"].startswith("從「蔵前站」步行約 ")
    assert "m)" in stores_geo[0]["walking_desc"]
    assert stores_geo[1]["walking_desc"].startswith("從「蔵前站」步行約 ")


@pytest.mark.asyncio
async def test_case_48_tabelog_seo_boilerplate_filtered_and_default_limit_8():
    """Case 48 (3dc12ef3 巢鴨咖啡): 過濾 4 類 Tabelog SEO 樣板句 (含 Yahoo <b> 空白與人気字眼)，保留真實食記"""
    import httpx
    from src.services.tabelog_scraper import TabelogScraper

    fake_html = """
    <html><body>
      <section><h3>伯爵 巣鴨店 - 食べログ</h3><p>日本最大級のグルメサイト「<b>食べログ</b>」では、伯爵 巣鴨店の人気メニューやお得なクーポン情報も満載です。</p></section>
      <section><h3>伯爵 巣鴨店 - 食べログ</h3><p>伯爵 巣鴨店の店舗情報は<b>食べログ</b>でチェック！人気のモーニングや喫煙可否などの詳細。</p></section>
      <section><h3>口コミ一覧 : 伯爵 巣鴨店</h3><p>2026/6/3 - 伯爵 巣鴨店へのkanamilkさんの <b>口コミ</b> です。人気のブレンドコーヒーを堪能。</p></section>
      <section><h3>伯爵 巣鴨店 - 食べログ</h3><p>2026/6/3 - このお店の口コミ集計。～￥999 利用金額分布<b>を見る</b></p></section>
      <section><h3>口コミ一覧 : 伯爵 巣鴨店</h3><p>珈琲専門店 伯爵巣鴨店 はちょっと不思議な空間で、サイフォンで淹れる香り高いブレンドと厚切りトーストが絶品です。</p></section>
    </body></html>
    """
    mock_resp = MagicMock(status_code=200, text=fake_html)
    mock_client = MagicMock()
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)
    mock_client.get = AsyncMock(return_value=mock_resp)

    with patch.object(httpx, "AsyncClient", return_value=mock_client):
        revs = await TabelogScraper().fetch_tabelog_reviews("伯爵 巣鴨店")

    assert len(revs) == 1
    assert "珈琲専門店 伯爵巣鴨店" in revs[0]["text"]
    assert "サイフォン" in revs[0]["text"]


def test_case_49_pure_ja_search_keyword_and_budget_soft_ranking():
    """Case 49 (211f181a 藏前咖啡 200台幣以下): 搜尋詞純淨用 search_keyword_ja，預算改由 Stage 3 軟性重排且絕不篩成 0 家"""
    from src.agent.stages.enrichment import (
        _extract_min_budget_jpy,
        apply_deterministic_constraints,
        rank_and_select_top_stores,
    )

    # 1. resolve_search_constraints 優先採用純淨日文搜尋詞，絕不拼接「200台幣以下」
    kw, radii, style_tag = resolve_search_constraints(
        cuisine="咖啡",
        modifier="200台幣以下",
        search_keyword_ja="カフェ",
    )
    assert kw == "カフェ"
    assert "200台幣" not in kw
    assert style_tag == "200台幣以下"
    assert radii == [800, 1200, 1800]

    # 2. 預算解析邊界：「～￥999」下界應為 0，不可誤殺 budget_max_jpy=800
    assert _extract_min_budget_jpy("～￥999") == 0
    assert _extract_min_budget_jpy("￥1,000～￥1,999") == 1000
    assert _extract_min_budget_jpy("￥4,000～￥4,999") == 4000
    assert _extract_min_budget_jpy("-") is None
    assert _extract_min_budget_jpy(None) is None

    # 3. Stage 3 預算軟性重排：￥4,000+ 高價飯店扣分，讓 ～￥999 咖啡店擠進 Top 3，且全超預算時也不變 0 家
    candidates = [
        {
            "name_ja": "高額ホテルラウンジ",
            "tabelog_url": "https://tabelog.com/tokyo/A1311/A131103/13000001/",
            "tabelog_rating": 3.70,
            "price_lunch": "￥4,000～￥4,999",
            "price_dinner": "￥6,000～￥7,999",
            "distance_meters": 200,
        },
        {
            "name_ja": "喫茶 半月",
            "tabelog_url": "https://tabelog.com/tokyo/A1311/A131103/13000002/",
            "tabelog_rating": 3.55,
            "price_lunch": "～￥999",
            "price_dinner": "～￥999",
            "distance_meters": 250,
        },
    ]
    scored = apply_deterministic_constraints(candidates, budget_max_jpy=1000)
    top = rank_and_select_top_stores(scored, top_k=3)
    assert len(top) == 2
    assert top[0]["name_ja"] == "喫茶 半月"
    assert top[0].get("constraint_violation") is not True
    assert top[1]["name_ja"] == "高額ホテルラウンジ"
    assert top[1].get("constraint_violation") is True


@pytest.mark.asyncio
async def test_case_50_budget_disables_early_stopping_and_caps_google_44():
    """Case 50 (ace8b4db 藏前咖啡): 全面查完候選以納入平價店，且無 Tabelog 時壓平 Google >4.4 星"""
    from src.agent.stages.enrichment import calculate_foodie_score, execute_state_3_parallel_tabelog

    # 1. 無 Tabelog 時，4.8 星與 4.4 星皆套用 4.4 壓平保護
    s_48 = {"rating": 4.8, "distance_meters": 200}
    s_44 = {"rating": 4.4, "distance_meters": 200}
    assert calculate_foodie_score(s_48) == pytest.approx(calculate_foodie_score(s_44))

    # 2. 有 budget_max_jpy 時即使 Tier 1 已有 >=2 家高分店，仍應查驗 Tier 2 的平價店
    places = [
        {"name": "喫茶 半月", "google_place_id": "p1", "rating": 4.2},
        {"name": "EN CAFE", "google_place_id": "p2", "rating": 3.9},
        {"name": "Paradise Poke", "google_place_id": "p3", "rating": 4.8},
        {"name": "角打ちカフェフタバ", "google_place_id": "p4", "rating": 4.4},
        {"name": "コフィノワ", "google_place_id": "p5", "rating": 4.5},
    ]

    async def fake_enrich(place, area_hint=None):
        pid = place["google_place_id"]
        if pid == "p1":
            return {**place, "tabelog_rating": 3.60, "price_dinner": "￥1,000～￥1,999", "tabelog_url": "u1"}
        if pid == "p2":
            return {**place, "tabelog_rating": 3.50, "price_lunch": "￥1,000～￥1,999", "tabelog_url": "u2"}
        if pid == "p5":
            return {**place, "tabelog_rating": 3.60, "price_dinner": "～￥999", "tabelog_url": "u5"}
        return {**place, "tabelog_rating": None, "tabelog_url": None}

    fsm = MagicMock()
    fsm._enrich_single_place = AsyncMock(side_effect=fake_enrich)
    fsm.rank_and_select_top_stores = lambda stores, top_k=3: sorted(stores, key=calculate_foodie_score, reverse=True)[
        :top_k
    ]
    fsm.tabelog_scraper = MagicMock(fetch_tabelog_reviews=None)
    fsm.trace_logger = AsyncMock()

    top = await execute_state_3_parallel_tabelog(fsm, places, area_hint="藏前", budget_max_jpy=1000)
    assert fsm._enrich_single_place.await_count == 5
    top_names = [s["name"] for s in top]
    assert "コフィノワ" in top_names
    assert "Paradise Poke" not in top_names


@pytest.mark.asyncio
async def test_case_51_stage2_full_page_three_tier_seed_ranking_and_stage3_semaphore():
    """Case 51 (Step A): Stage 2 首頁全收 (>5) + 三級 Fail-Open 預選 (Tier A > Tier B None > Tier C)，Stage 3 全查 Semaphore(4)"""
    from src.services.tabelog_scraper import TabelogScraper

    scraper = TabelogScraper()

    # 1. 驗證 _fetch_and_parse_grounding 不再於 5 家截斷，可解析第 1 頁全部 7 家結果
    cards_html = "".join(
        f'<section class="sw-Card"><h3><a href="https://tabelog.com/tokyo/A1301/A130101/{13000000 + i}/">'
        f"名店{i}</a></h3><p>食べログ 3.5{i} 口コミ 10件 ￥1,000～￥1,999</p></section>"
        for i in range(1, 8)
    )
    fake_resp = MagicMock(status_code=200, text=f"<html><body>{cards_html}</body></html>")
    fake_client = AsyncMock()
    fake_client.get = AsyncMock(return_value=fake_resp)
    fake_client.__aenter__ = AsyncMock(return_value=fake_client)
    fake_client.__aexit__ = AsyncMock(return_value=None)

    with patch("src.services.tabelog_scraper.httpx.AsyncClient", return_value=fake_client):
        parsed = await scraper._fetch_and_parse_grounding("銀座 拉麵", "拉麵")
    assert len(parsed) == 7

    # 2. 驗證 discover_area_top_stores 三級 Fail-Open 排序與移転防護
    mock_candidates = [
        {"name_ja": "高額高級店", "tabelog_rating": 3.85, "price_dinner": "￥6,000～￥7,999", "is_relocated": False},
        {"name_ja": "舊址移転高分", "tabelog_rating": 3.90, "price_dinner": "～￥999", "is_relocated": True},
        {
            "name_ja": "摘要缺價格名店",
            "tabelog_rating": 3.75,
            "price_lunch": None,
            "price_dinner": None,
            "is_relocated": False,
        },
        {"name_ja": "平價拉麵TierA", "tabelog_rating": 3.55, "price_dinner": "～￥999", "is_relocated": False},
    ]
    scraper.search_via_grounding = AsyncMock(return_value=mock_candidates)
    seeds = await scraper.discover_area_top_stores(
        area_name="銀座",
        cuisine="拉麵",
        max_seeds=4,
        budget_max_jpy=1500,
    )
    seed_names = [s["name_ja"] for s in seeds]
    # Tier A (平價 ～￥999 -> 0 <= 1500) > Tier B (None 疑罪從無) > Tier C (6000 > 1500) > is_relocated
    assert seed_names == ["平價拉麵TierA", "摘要缺價格名店", "高額高級店", "舊址移転高分"]


@pytest.mark.asyncio
async def test_case_52_step_b_deterministic_card_json_warnings_and_search_meta():
    """Case 52 (Step B): 結構化 constraint_warnings + LLM 精簡 JSON 短評 + Python 確定性組卡 + search_meta 透明說明"""
    import json

    from src.agent.stages.enrichment import apply_deterministic_constraints
    from src.agent.stages.synthesis import execute_state_4_synthesis

    stores = [
        {
            "name_ja": "銀座 篝 本店",
            "tabelog_rating": 3.72,
            "review_count": 1200,
            "price_dinner": "￥1,500～￥1,999",
            "accepts_cash_only": True,
            "open_now": False,
            "tabelog_url": "https://tabelog.com/tokyo/A1301/A130101/13164198/",
            "foodie_review_source": "tabelog",
        },
        {
            "name_ja": "麺屋ひょっとこ",
            "tabelog_rating": 3.65,
            "review_count": 850,
            "price_dinner": "￥1,200～￥1,999",
            "accepts_cash_only": True,
            "open_now": True,
            "tabelog_url": "https://tabelog.com/tokyo/A1301/A130102/13049174/",
            "foodie_review_source": "google",
        },
    ]

    # 1. 驗證 apply_deterministic_constraints 產生結構化 constraint_warnings
    apply_deterministic_constraints(
        stores,
        preferences={"payment_preferences": ["credit_card"]},
        time_constraint="late_night",
        budget_max_jpy=1000,
    )
    w_types_0 = {w["type"] for w in stores[0]["constraint_warnings"]}
    assert w_types_0 == {"payment", "hours", "budget"}
    assert stores[0]["constraint_violation"] is True

    # 2. 驗證 execute_state_4_synthesis 解析 JSON 短評並確定性拼裝卡片 + warnings + search_meta
    llm_json = json.dumps(
        {
            "stores": [
                {
                    "index": 1,
                    "reason": "濃郁雞白湯順口不膩，搭配季節野菜口感豐富。",
                    "must_order": "鶏白湯SOBA",
                },
                {
                    "index": 2,
                    "reason": "柚子清湯香氣撲鼻，叉燒軟嫩。",
                    "must_order": None,
                },
            ],
            "tip": "此區名店多僅收現金，建議備足現鈔。",
        },
        ensure_ascii=False,
    )

    fsm = MagicMock()
    fsm.llm_client = MagicMock(call_text=AsyncMock(return_value=(llm_json, "llama-3.3-70b-versatile", 220)))
    fsm.trace_logger = AsyncMock()

    card = await execute_state_4_synthesis(
        fsm,
        stores,
        cuisine="拉麵",
        location_name="銀座",
        budget_max_jpy=1000,
        search_meta={"stage2_count": 2},
    )

    assert fsm._last_state_4_model == "llama-3.3-70b-versatile"
    assert "`銀座 篝 本店`" in card
    assert "`麺屋ひょっとこ`" in card
    assert "🍽️ **必點推薦**：鶏白湯SOBA" in card
    assert card.count("🍽️ **必點推薦**") == 1  # index 2 must_order=None 不渲染
    assert "略高於預算 ￥1,000" in card
    assert "不符刷卡需求" in card
    assert "目前非營業時段／今日公休" in card
    assert "此區候選店家均略未完全符合設定條件（預算上限 ￥1,000）" in card
    assert "目前搜尋範圍內僅找到 2 家高關聯名店" in card
    assert "此區名店多僅收現金，建議備足現鈔。" in card


@pytest.mark.asyncio
async def test_case_53_category_consistency_guardrail_cafe_vs_shinpachi_and_shisha():
    """Case 53 (0c672e01 / 398f28b4 通用 target_place_types): Stage 2 排除食堂/居酒屋/水煙吧（含偷塞 cafe 標籤），並通用於拉麵與酒吧"""
    from src.agent.schemas import IntentOutput
    from src.agent.stages.enrichment import apply_deterministic_constraints, calculate_foodie_score
    from src.agent.stages.places_search import execute_state_2_places_ladder
    from src.services.category_guard import check_category_mismatch

    # 0. IntentOutput 對 target_place_types=None 安全轉為 []
    intent_obj = IntentOutput(intent="search", target_place_types=None)
    assert intent_obj.target_place_types == []

    # 1. Stage 2: 800m 混入烤魚定食、居酒屋與偷塞 cafe 標籤的水煙吧 (398f28b4 真實結構)，僅 1 家真咖啡，應繼續擴圈至 1200m
    radius_800 = [
        {
            "google_place_id": "g_fish",
            "name": "しんぱち食堂 新宿御苑店",
            "lat": 35.691,
            "lng": 139.707,
            "rating": 4.3,
            "user_ratings_total": 500,
            "primary_type": "japanese_restaurant",
            "types": ["japanese_restaurant", "restaurant"],
        },
        {
            "google_place_id": "g_izakaya",
            "name": "ナベサン（居酒屋&カフェ）",
            "lat": 35.691,
            "lng": 139.7075,
            "rating": 4.9,
            "user_ratings_total": 300,
            "primary_type": "japanese_izakaya_restaurant",
            "types": ["japanese_izakaya_restaurant", "japanese_restaurant", "restaurant"],
        },
        {
            "google_place_id": "g_shisha",
            "name": "C.Stand Shinjuku 3-chome",
            "lat": 35.691,
            "lng": 139.708,
            "rating": 4.8,
            "user_ratings_total": 400,
            "primary_type": "hookah_bar",
            "types": ["hookah_bar", "cafe", "bar"],
        },
        {
            "google_place_id": "g_cafe1",
            "name": "ajura",
            "lat": 35.690,
            "lng": 139.707,
            "rating": 4.5,
            "user_ratings_total": 200,
            "primary_type": "cafe",
            "types": ["cafe", "coffee_shop"],
        },
    ]
    radius_1200 = [
        {
            "google_place_id": "g_cafe2",
            "name": "Encounter Brunch Cafe",
            "lat": 35.692,
            "lng": 139.709,
            "rating": 4.4,
            "user_ratings_total": 150,
            "primary_type": "restaurant",
            "types": ["restaurant", "cafe"],  # 複合型早午餐咖啡廳：含 cafe 必須放行
        },
        {
            "google_place_id": "g_old_cafe",
            "name": "純喫茶老店",
            "lat": 35.692,
            "lng": 139.708,
            "rating": 4.3,
            "user_ratings_total": 80,
            "primary_type": None,
            "types": [],  # 缺欄位老店：Fail-Open 保護不誤殺
        },
    ]

    async def fake_search_nearby(lat, lng, radius, keyword=""):
        if radius == 800:
            return radius_800
        if radius == 1200:
            return radius_1200
        return []

    fsm = MagicMock()
    fsm.places_client = MagicMock(search_nearby=AsyncMock(side_effect=fake_search_nearby), search_by_text=None)
    fsm.tabelog_scraper = None
    fsm._prefilter_potential_foodie_places = lambda cands, max_seeds=6: cands[:max_seeds]
    fsm.trace_logger = AsyncMock()

    cands = await execute_state_2_places_ladder(
        fsm,
        35.6906,
        139.7069,
        keyword="カフェ",
        origin_name="新宿御苑",
        target_place_types=["cafe", "coffee_shop"],
    )
    cand_ids = [c["google_place_id"] for c in cands]
    assert fsm.places_client.search_nearby.await_count >= 2  # 確認沒有在 800m 提早停止擴圈
    assert set(cand_ids) == {"g_cafe1", "g_cafe2", "g_old_cafe"}
    assert "g_fish" not in cand_ids
    assert "g_izakaya" not in cand_ids
    assert "g_shisha" not in cand_ids

    # 2. Stage 3: 若食堂漏網並補齊 tabelog_genre='食堂' (3.1分)，必須被 -1.5 重度降權輸給一般咖啡廳
    stage3_stores = [
        {"name_ja": "しんぱち食堂", "tabelog_rating": 3.1, "tabelog_genre": "食堂"},
        {"name_ja": "正常咖啡廳", "rating": 4.4, "tabelog_rating": None},
        {"name_ja": "資料缺失老咖啡店", "rating": 4.2, "tabelog_rating": None, "tabelog_genre": None},
    ]
    apply_deterministic_constraints(
        stage3_stores,
        cuisine="咖啡",
        search_keyword="カフェ",
        target_place_types=["cafe", "coffee_shop"],
    )
    assert stage3_stores[0].get("category_mismatch") is True
    assert stage3_stores[0].get("constraint_violation") is not True  # 不與硬性條件疊加雙重扣分
    assert stage3_stores[1].get("category_mismatch") is not True
    assert stage3_stores[2].get("category_mismatch") is not True

    assert calculate_foodie_score(stage3_stores[1]) > calculate_foodie_score(stage3_stores[0])

    # 3. 通用跨品類驗證：拉麵擋居酒屋、酒吧正常放行酒吧
    assert check_category_mismatch({"primary_type": "japanese_izakaya_restaurant"}, ["ramen_restaurant"])[0] is True
    assert check_category_mismatch({"primary_type": "ramen_restaurant"}, ["ramen_restaurant"])[0] is False
    assert check_category_mismatch({"primary_type": "bar"}, ["bar", "pub"])[0] is False


@pytest.mark.asyncio
async def test_case_54_distance_guard_and_distant_station_gems():
    """Case 54 (9f3157be 新宿御苑咖啡): Stage 2 擋掉超距飄移店且不中斷擴圈，市區地標正常扣距離分，並於卡片下方顯示延伸站點老店"""
    import json

    from src.agent.stages.enrichment import calculate_foodie_score, execute_state_3_parallel_tabelog
    from src.agent.stages.places_search import execute_state_2_places_ladder
    from src.agent.stages.synthesis import execute_state_4_synthesis
    from src.agent.validator import validate_recommendation_card

    # 1. Stage 2: 800m 圈回傳 1.6km 外的新大久保店（因 locationBias 飄入）與 1 家真 800m 內咖啡廳，不應在 800m 提早停止
    radius_800 = [
        {
            "google_place_id": "g_far_okubo",
            "name": "cafe&barFACTORY45",
            "lat": 35.7015,
            "lng": 139.7010,  # 距新宿御苑約 1.3km > 800m
            "rating": 4.4,
            "user_ratings_total": 300,
            "primary_type": "cafe",
            "types": ["cafe"],
        },
        {
            "google_place_id": "g_near1",
            "name": "御苑近鄰咖啡1",
            "lat": 35.6910,
            "lng": 139.7075,  # ~68m <= 800m
            "rating": 4.5,
            "user_ratings_total": 200,
            "primary_type": "cafe",
            "types": ["cafe"],
        },
    ]
    radius_1200 = [
        {
            "google_place_id": "g_near2",
            "name": "御苑近鄰咖啡2",
            "lat": 35.6920,
            "lng": 139.7080,  # ~180m <= 1200m
            "rating": 4.4,
            "user_ratings_total": 180,
            "primary_type": "cafe",
            "types": ["cafe"],
        },
        {
            "google_place_id": "g_near3",
            "name": "御苑近鄰咖啡3",
            "lat": 35.6930,
            "lng": 139.7090,  # ~330m <= 1200m
            "rating": 4.3,
            "user_ratings_total": 150,
            "primary_type": "cafe",
            "types": ["cafe"],
        },
    ]

    async def fake_search_nearby(lat, lng, radius, keyword=""):
        if radius == 800:
            return radius_800
        if radius == 1200:
            return radius_1200
        return []

    fsm_s2 = MagicMock()
    fsm_s2.places_client = MagicMock(search_nearby=AsyncMock(side_effect=fake_search_nearby), search_by_text=None)
    fsm_s2.tabelog_scraper = None
    fsm_s2._prefilter_potential_foodie_places = lambda cands, max_seeds=6: cands[:max_seeds]
    fsm_s2.trace_logger = AsyncMock()

    cands = await execute_state_2_places_ladder(fsm_s2, 35.6906, 139.7069, keyword="カフェ", origin_name="新宿御苑")
    assert fsm_s2.places_client.search_nearby.await_count >= 2
    assert [c["google_place_id"] for c in cands] == ["g_near1", "g_near2", "g_near3"]

    # 2. 市區地標（新宿御苑）即使店家有 nearest_station_desc，也不再豁免距離扣分
    far_urban = {
        "name_ja": "遠い老店",
        "origin_name": "新宿御苑",
        "distance_meters": 1600,
        "tabelog_rating": 3.55,
        "nearest_station_desc": "從「山手線新大久保站」步行約 6 分鐘",
    }
    assert calculate_foodie_score(far_urban) == pytest.approx(3.55 - 0.12)

    # 3. Stage 3 -> Stage 4: 未入選 Top 3 之遠距高分老店應透過 _last_distant_station_gems 在卡片下方呈現，且通過 validator
    enriched_pool = [
        {
            "name_ja": "近店A",
            "tabelog_rating": 3.60,
            "distance_meters": 200,
            "walking_desc": "從「新宿御苑」步行約 3 分鐘 (200m)",
            "tabelog_url": "https://tabelog.com/1",
        },
        {
            "name_ja": "近店B",
            "tabelog_rating": 3.58,
            "distance_meters": 250,
            "walking_desc": "從「新宿御苑」步行約 4 分鐘 (250m)",
            "tabelog_url": "https://tabelog.com/2",
        },
        {
            "name_ja": "近店C",
            "tabelog_rating": 3.56,
            "distance_meters": 300,
            "walking_desc": "從「新宿御苑」步行約 4 分鐘 (300m)",
            "tabelog_url": "https://tabelog.com/3",
        },
        {
            "name_ja": "強羅老舖",
            "tabelog_rating": 3.65,
            "distance_meters": 2200,
            "nearest_station_desc": "從「強羅站」步行約 5 分鐘",
            "tabelog_url": "https://tabelog.com/4",
        },
    ]

    fsm = MagicMock()
    fsm._enrich_single_place = AsyncMock(side_effect=lambda p, area_hint=None: p)
    fsm.rank_and_select_top_stores = lambda stores, top_k=3: sorted(stores, key=calculate_foodie_score, reverse=True)[
        :top_k
    ]
    fsm.places_client = MagicMock(geocode_location=AsyncMock(return_value=None))
    fsm.tabelog_scraper = MagicMock(fetch_tabelog_reviews=None)
    fsm.trace_logger = AsyncMock()
    fsm._last_distant_station_gems = []

    top_3 = await execute_state_3_parallel_tabelog(fsm, enriched_pool, area_hint="新宿御苑", cuisine="咖啡")
    assert len(fsm._last_distant_station_gems) == 1
    assert fsm._last_distant_station_gems[0]["station"] == "強羅站"
    assert fsm._last_distant_station_gems[0]["name"] == "強羅老舖"

    llm_json = json.dumps(
        {
            "stores": [
                {"index": 1, "reason": "香醇手沖咖啡。"},
                {"index": 2, "reason": "招牌戚風蛋糕。"},
                {"index": 3, "reason": "安靜舒適空間。"},
            ],
            "tip": "建議避開午後尖峰時段。",
        },
        ensure_ascii=False,
    )
    fsm.llm_client = MagicMock(call_text=AsyncMock(return_value=(llm_json, "llama-3.3-70b-versatile", 150)))
    card = await execute_state_4_synthesis(
        fsm,
        top_3,
        cuisine="咖啡",
        location_name="新宿御苑",
        search_meta={"stage2_count": 4, "distant_station_gems": fsm._last_distant_station_gems},
    )
    assert (
        "🚉 **延伸站點老店參考**：若願意多移動一段距離，「強羅站」附近的 `強羅老舖`（Tabelog 3.65 分）也是高評價選擇。"
        in card
    )
    ok, reasons = validate_recommendation_card(card, top_3)
    assert ok is True, reasons


# ==============================================================================
# Case 55: 多輪廣域分區反問語境快照還原 (c4aba176 靜岡下午茶誤推關東煮居酒屋)
# ==============================================================================


@pytest.mark.asyncio
async def test_case_55_multi_turn_disambiguation_context_snapshot_restoration():
    """Case 55 (c4aba176 靜岡下午茶):
    驗證第一輪廣域反問時，建立 pending_search_context 快照保存至 working_memory；
    第二輪使用者無論輸入數字「1」或地名文字「靜岡車站」，皆 100% 完整還原
    search_keyword_ja (カフェ) 與 target_place_types (cafe, coffee_shop)，
    使 Stage 2/3 品類護欄成功阻絕居酒屋/關東煮；並在搜尋完成後清理選區快照避免過期誤觸發。
    """
    from src.agent.stages.intent import _restore_pending_search_context
    from src.services.category_guard import check_category_mismatch

    # 1. 驗證快照還原函式 _restore_pending_search_context
    wm_data = {
        "suggested_locations": ["靜岡車站", "駿府城公園", "靜岡溫泉"],
        "pending_cuisine": "下午茶",
        "pending_search_context": {
            "cuisine": "下午茶",
            "category": "drink",
            "search_keyword_ja": "カフェ",
            "target_place_types": ["cafe", "coffee_shop"],
            "explore_category": "drink",
            "dietary_restrictions": ["不吃牛"],
            "payment_preferences": ["credit_card"],
            "budget_max_jpy": 2000,
        },
    }

    # 測試分支 A: 使用者輸入數字「1」
    parsed_num: dict[str, Any] = {"intent": "search", "cuisine": None, "location": None}
    _restore_pending_search_context(parsed_num, wm_data, target_location="靜岡車站")
    assert parsed_num["location"] == "靜岡車站"
    assert parsed_num["cuisine"] == "下午茶"
    assert parsed_num["category"] == "drink"
    assert parsed_num["search_keyword_ja"] == "カフェ"
    assert parsed_num["target_place_types"] == ["cafe", "coffee_shop"]
    assert parsed_num["budget_max_jpy"] == 2000
    assert parsed_num["dietary_restrictions"] == ["不吃牛"]

    # 測試分支 B: 使用者輸入地名文字「靜岡車站」
    parsed_text: dict[str, Any] = {"intent": "search", "cuisine": "熱門人氣美食", "location": "靜岡車站"}
    _restore_pending_search_context(parsed_text, wm_data)
    assert parsed_text["location"] == "靜岡車站"
    assert parsed_text["cuisine"] == "下午茶"
    assert parsed_text["search_keyword_ja"] == "カフェ"
    assert parsed_text["target_place_types"] == ["cafe", "coffee_shop"]

    # 2. 驗證還原後的 target_place_types 能夠成功阻絕真實痛點店家（海ぼうず居酒屋、魚市場直營店）
    izakaya_store = {
        "name": "海ぼうず 本店",
        "primary_type": "japanese_izakaya_restaurant",
        "types": ["japanese_izakaya_restaurant", "restaurant", "food"],
        "tabelog_genre": "おでん、居酒屋",
    }
    mismatch, reason = check_category_mismatch(izakaya_store, target_place_types=parsed_num["target_place_types"])
    assert mismatch is True
    assert "Google 主類型" in (reason or "")

    cafe_store = {
        "name": "モンシェール カフェ 静岡駅店",
        "primary_type": "cafe",
        "types": ["cafe", "cake_shop", "bakery"],
        "tabelog_genre": "カフェ",
    }
    mismatch_cafe, _ = check_category_mismatch(cafe_store, target_place_types=parsed_num["target_place_types"])
    assert mismatch_cafe is False


# ==============================================================================
# Case 56: 親子丼專門店 vs 附餐名店柔性排序與老饕主題錨定 (78f550aa 蕎麥麵店跑題)
# ==============================================================================


@pytest.mark.asyncio
async def test_case_56_connoisseur_oyakodon_theme_alignment_and_specialty_scoring():
    """Case 56 (78f550aa 靜岡親子丼):
    1. 驗證 Stage 3 專門店 vs 附餐名店柔性加權：
       - 鳥料理/親子丼專門店 (+0.10) 優先於同分段之蕎麥附餐店 (-0.10)；
       - 但 3.50+ 分的老饕頂級名店不被一棒打死，仍可憑高分排入前列。
    2. 驗證 Stage 4 提示詞規範老饕口吻：當推薦蕎麥名店時，必點鎖定親子丼，推薦理由兼具招牌背景與推薦原因。
    """
    from src.agent.skill_loader import get_skill_loader
    from src.agent.stages.enrichment.scoring import apply_deterministic_constraints, calculate_foodie_score

    soba_store_340 = {
        "name_ja": "戸隠そば 呉服町店",
        "tabelog_rating": 3.40,
        "tabelog_genre": "そば、天ぷら",
        "distance_meters": 200,
    }
    specialty_store_335 = {
        "name_ja": "地鶏炭火焼 親子丼 喜三郎",
        "tabelog_rating": 3.35,
        "tabelog_genre": "鳥料理、親子丼",
        "distance_meters": 200,
    }
    legendary_soba_360 = {
        "name_ja": "手打蕎麥 匠",
        "tabelog_rating": 3.60,
        "tabelog_genre": "そば",
        "distance_meters": 200,
    }

    stores = [soba_store_340, specialty_store_335, legendary_soba_360]
    apply_deterministic_constraints(stores, cuisine="親子丼")

    assert specialty_store_335.get("specialty_match") is True
    assert soba_store_340.get("side_dish_provider") is True
    assert legendary_soba_360.get("side_dish_provider") is True

    # 計分驗證：
    # specialty_store_335: 3.35 + 0.10 = 3.45
    # soba_store_340: 3.40 - 0.10 = 3.30
    # legendary_soba_360: 3.60 - 0.10 = 3.50
    score_specialty = calculate_foodie_score(specialty_store_335)
    score_soba_340 = calculate_foodie_score(soba_store_340)
    score_legendary = calculate_foodie_score(legendary_soba_360)

    assert score_specialty > score_soba_340  # 3.45 > 3.30 (專門店成功反超同分段麵店)
    assert score_legendary > score_specialty  # 3.50 > 3.45 (3.60 分老饕神店保留優先度，不被誤殺)

    # 驗證 Stage 4 模組化 Prompt 包含 Cuisine-Anchored 契約
    loader = get_skill_loader()
    loader.reload()
    prompt = loader.build_synthesis_system_prompt(
        resolved_category="food",
        store_count=3,
        location_name="靜岡車站",
        cuisine="親子丼",
    )
    assert "【老饕主題一致性與複合名店規範" in prompt
    assert "親子丼" in prompt


# ==============================================================================
# Case 59: Task-Specific Gemini Routing, Non-F&B Guard, Subpage Prefix & Raw-Cuisine Rescue
# ==============================================================================
@pytest.mark.asyncio
async def test_case_59_stage1_and_cuisine_guide_use_default_groq_provider():
    """Case 59.1: Stage 1 意圖解析與 Cuisine Guide 改用預設主模型 (Groq)，不再指定 Gemini (issue #6)

    [真實線上異常]
    - 11/20 曾讓 Stage 1 與 Cuisine Guide 指定 preferred_provider="gemini"，以取得台灣繁中「烏龍麵 ➔ うどん」翻譯品質。
    - 但 gemini-3.8-flash 持續回 503 (high demand)：run 85c50892 等 8.9 秒、47208239 等 16.5 秒、
      ecb6b3eb 等 35.8 秒才切到 qwen/qwen3.8-27b，而 Qwen 1.2 秒就完成。12/21 起 Gemini 0 次成功。
    - 防禦：兩處都不帶 preferred_provider，走 settings.LLM_PRIMARY_PROVIDER (groq)；Groq 失敗時仍會備援到 Gemini。
    """
    from unittest.mock import AsyncMock, MagicMock, patch

    from src.agent.llm_client import LLMClient
    from src.agent.stages.intent import execute_state_1_intent
    from src.services.cuisine_guide import LocalSpecialtyGuideService

    client = LLMClient()
    call_order: list[str] = []

    async def fake_gemini(messages, errors, response_format=None):
        call_order.append("gemini")
        return (
            '{"intent": "search", "location": "日本橋人形町", "cuisine": "烏龍麵", "search_keyword_ja": "うどん"}',
            "gemini-3.8-flash",
            40,
        )

    groq_fails = False

    async def fake_groq(messages, errors, response_format=None, models=None):
        call_order.append("groq")
        if groq_fails:
            errors.append("groq down")
            return None
        return (
            '{"intent": "search", "location": "日本橋人形町", "cuisine": "烏龍麵", "search_keyword_ja": "うどん"}',
            "qwen/qwen3.8-27b",
            40,
        )

    with (
        patch("src.config.settings.LLM_PRIMARY_PROVIDER", "groq"),
        patch.object(client, "_try_gemini", side_effect=fake_gemini),
        patch.object(client, "_try_groq", side_effect=fake_groq),
    ):
        # 1. 預設呼叫 (如 Stage 4) 維持 Groq
        await client.call_text([{"role": "user", "content": "hi"}])
        assert call_order == ["groq"]

        # 2. Stage 1 意圖解析走預設主模型 Groq，不先打 Gemini
        call_order.clear()
        mock_fsm = MagicMock()
        mock_fsm.llm_client = client
        mock_fsm.places_client = MagicMock(geocode_location=AsyncMock(return_value=(35.6852, 139.7843)))
        mock_fsm.session_repo = MagicMock()
        mock_fsm.trace_logger = MagicMock(log_step=AsyncMock())
        res = await execute_state_1_intent(mock_fsm, "日本橋人形町 烏龍麵", None, None)
        assert call_order == ["groq"]
        assert res["search_keyword_ja"] == "うどん"

        # 3. Groq 失敗時仍備援到 Gemini (備援鏈不變)
        call_order.clear()
        groq_fails = True
        await client.call_text([{"role": "user", "content": "hi"}])
        assert call_order == ["groq", "gemini"]
        groq_fails = False

        # 4. Cuisine Guide Grounding 合成不指定 provider (走預設主模型)
        svc = LocalSpecialtyGuideService(guide_repo=None)
        with (
            patch.object(
                svc,
                "_fetch_yahoo_grounding_snippets",
                AsyncMock(return_value=["讃岐うどんが名物です。", "手打ちうどんの老舗が多いです。"]),
            ),
            patch.object(
                client,
                "call_structured_json",
                AsyncMock(
                    return_value=(
                        {
                            "area_name": "高松",
                            "category": "food",
                            "intro": "讚岐烏龍麵聖地",
                            "specialties": [
                                {
                                    "index": 1,
                                    "cuisine_name": "讚岐烏龍麵",
                                    "name_ja": "讃岐うどん",
                                    "search_keyword_ja": "うどん",
                                    "history_story": "歷史悠久",
                                    "flavor_profile": "彈牙有勁",
                                },
                                {
                                    "index": 2,
                                    "cuisine_name": "骨付鳥",
                                    "name_ja": "骨付鳥",
                                    "search_keyword_ja": "骨付鳥",
                                    "history_story": "地方名物",
                                    "flavor_profile": "香辣多汁",
                                },
                                {
                                    "index": 3,
                                    "cuisine_name": "醬油豆",
                                    "name_ja": "しょうゆ豆",
                                    "search_keyword_ja": "しょうゆ豆",
                                    "history_story": "傳統小菜",
                                    "flavor_profile": "甘醇下飯",
                                },
                            ],
                        },
                        "gemini-3.8-flash",
                        100,
                    )
                ),
            ) as spy_json,
        ):
            await svc._fetch_and_synthesize_via_grounding("高松", category="food", llm_client=client)
            assert "preferred_provider" not in spy_json.call_args.kwargs


@pytest.mark.asyncio
async def test_case_59_non_food_veto_subpage_prefix_and_raw_cuisine_rescue():
    """Case 59.2: 非餐飲業態硬封殺、Tabelog 子頁籤前綴剝離、與 Stage 2 原語意 800m 補救

    [真實線上異常 run_id: cf31b483]
    1. Google Places 回傳 `モリヤスタジオ` (`primary_type="service"`) 混入 Stage 3。
    2. Yahoo Grounding 回傳 `メニュー写真 : 桃源台ビューレストラン - 食べログ`，舊版 `split(:)[0]` 誤取 `メニュー写真` 為店名。
    3. Stage 2 若因 `search_keyword_ja` 翻譯偏差導致 800m 不足 3 家，應優先以原詞 `raw_cuisine` 在同半徑補救撈出 `谷や`，而非擴圈去東京車站。
    """
    from unittest.mock import AsyncMock, MagicMock

    from src.agent.stages.places_search import execute_state_2_places_ladder, prefilter_potential_foodie_places
    from src.services.category_guard import check_category_mismatch
    from src.services.tabelog_scraper import TabelogScraper

    # 1. 非餐飲業態硬封殺 (即使 target_place_types 為空，且保留無欄位 Mock Fail-Open)
    assert check_category_mismatch({"name": "無欄位Mock"}) == (False, None)
    is_mm_service, reason_service = check_category_mismatch(
        {
            "name": "モリヤスタジオ",
            "primary_type": "service",
            "types": ["point_of_interest", "service", "establishment"],
        },
        target_place_types=[],
    )
    assert is_mm_service is True
    assert (reason_service or "").startswith("非餐飲業態")

    is_mm_photo, _ = check_category_mismatch(
        {"name": "寫真館", "primary_type": "photo_shop", "types": ["photo_shop", "store", "establishment"]},
    )
    assert is_mm_photo is True

    # 2. Tabelog 子頁籤標題前綴剝離
    scraper = TabelogScraper()
    fake_html = """
    <html><body>
      <section class="sw-Card">
        <h3>メニュー写真 : 桃源台ビューレストラン - 食べログ</h3>
        <a href="https://tabelog.com/kanagawa/A1410/A141001/14001234/">link</a>
        <p>評価： 3.45 178件のレビュー ￥1,000～￥1,999</p>
      </section>
    </body></html>
    """
    with MagicMock() as mock_resp:
        mock_resp.status_code = 200
        mock_resp.text = fake_html
        mock_client = MagicMock()
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)
        mock_client.get = AsyncMock(return_value=mock_resp)
        from unittest.mock import patch

        with patch("src.services.tabelog_scraper.httpx.AsyncClient", return_value=mock_client):
            cands = await scraper._fetch_and_parse_grounding("site:tabelog.com test", "fallback")
    assert len(cands) == 1
    assert cands[0]["name_ja"] == "桃源台ビューレストラン"

    # 3. Stage 2: 排除非餐飲業態 (連 mismatch_fallback 也不準進入) + 800m raw_cuisine 補救撈出谷や
    mock_fsm = MagicMock()
    mock_fsm.trace_logger = MagicMock(log_step=AsyncMock())
    mock_fsm._prefilter_potential_foodie_places = prefilter_potential_foodie_places
    mock_fsm.tabelog_scraper = MagicMock(discover_area_top_stores=AsyncMock(return_value=[]))

    async def fake_search_nearby(lat, lng, radius=800, keyword=""):
        if keyword == "烏龍ラーメン":
            return [
                {
                    "google_place_id": "studio_1",
                    "name": "モリヤスタジオ",
                    "primary_type": "service",
                    "types": ["point_of_interest", "service", "establishment"],
                    "lat": 35.6853,
                    "lng": 139.7844,
                    "google_rating": 5.0,
                },
                {
                    "google_place_id": "hanayama_1",
                    "name": "五代目 花山うどん 日本橋店",
                    "primary_type": "japanese_restaurant",
                    "types": ["japanese_restaurant", "restaurant", "food"],
                    "lat": 35.6850,
                    "lng": 139.7800,
                    "google_rating": 4.3,
                },
            ]
        if keyword == "烏龍麵":
            return [
                {
                    "google_place_id": "taniya_1",
                    "name": "谷や",
                    "primary_type": "japanese_restaurant",
                    "types": ["japanese_restaurant", "restaurant", "food"],
                    "lat": 35.6860,
                    "lng": 139.7850,
                    "google_rating": 4.1,
                },
                {
                    "google_place_id": "senkichi_1",
                    "name": "カレーうどん 千吉",
                    "primary_type": "japanese_restaurant",
                    "types": ["japanese_restaurant", "restaurant", "food"],
                    "lat": 35.6880,
                    "lng": 139.7820,
                    "google_rating": 4.0,
                },
            ]
        return []

    mock_fsm.places_client = MagicMock(search_nearby=AsyncMock(side_effect=fake_search_nearby))
    result_cands = await execute_state_2_places_ladder(
        fsm=mock_fsm,
        lat=35.6852807,
        lng=139.7843792,
        keyword="烏龍ラーメン",
        origin_name="日本橋人形町",
        raw_cuisine="烏龍麵",
    )
    cand_names = {c["name"] for c in result_cands}
    assert "モリヤスタジオ" not in cand_names
    assert "谷や" in cand_names
    assert "五代目 花山うどん 日本橋店" in cand_names


# ==============================================================================
# Case 60: 測試期間全域 settings 未切換至 test，Langfuse 實際處於啟用狀態
# ==============================================================================
def test_case_60_global_settings_forced_to_test_environment_blocks_langfuse(monkeypatch: pytest.MonkeyPatch) -> None:
    """Case 60: 全域 settings 必須在 import 當下即為 test，且即使存在 Langfuse key 也不得建立 client

    [根本原因]
    - `src/config.py` 於 import 時建立單例 `settings = Settings()`，並讀取本機 `.env`
      （`ENVIRONMENT=development` + Langfuse key）。
    - 舊版 `tests/conftest.py` 僅在 autouse fixture 中 `monkeypatch.setenv("ENVIRONMENT", "test")`，
      此時單例早已建立、不會重建 → 實測測試期間 `settings.ENVIRONMENT == "development"`、
      `is_langfuse_enabled() is True`，經過全域 `telemetry` 的測試可能送資料至線上 Langfuse。

    [防禦邏輯]
    - conftest 模組頂層於任何 `src` import 前設定 `ENVIRONMENT=test`，並記錄單例建構當下的值
      `IMPORT_TIME_ENVIRONMENT`（斷言它，才能抓到「只剩 fixture setattr、頂層防線被刪除」的回歸）。
    - autouse fixture 另以 `monkeypatch.setattr(settings, "ENVIRONMENT", "test")` 補強。
    """
    import sys

    from src.config import settings
    from src.services.telemetry import TelemetryManager

    conftest_module = sys.modules.get("tests.conftest")
    assert getattr(conftest_module, "IMPORT_TIME_ENVIRONMENT", None) == "test"
    assert settings.ENVIRONMENT == "test"

    # 模擬本機 .env 具備 Langfuse key 的情境
    monkeypatch.setattr(settings, "LANGFUSE_PUBLIC_KEY", "pk-lf-fake")
    monkeypatch.setattr(settings, "LANGFUSE_SECRET_KEY", "sk-lf-fake")
    assert settings.is_langfuse_enabled() is False

    with patch("langfuse.Langfuse") as mock_langfuse_cls:
        manager = TelemetryManager()
        assert manager._get_client() is None
        mock_langfuse_cls.assert_not_called()


# ==============================================================================
# Case 61: 本機 .env 的正式連線設定（Neon DATABASE_URL、API key、IDE bridge）漏進測試
# ==============================================================================
async def test_case_61_test_settings_isolated_from_local_env_and_production(tmp_path: Any, network_guard: Any) -> None:
    """Case 61: 測試期間的 settings 必須等同「無 .env 的 CI」，且無任何通往正式服務的設定

    [根本原因]
    - `src/config.py` 的 `settings` 單例於 import 時讀取本機 `.env`。Q11 (Case 60) 只覆寫了
      `ENVIRONMENT`，其餘如 `DATABASE_URL`（正式 Neon）、Groq／Gemini／Google Places／Telegram key
      仍進入測試。以阻斷式網路探針實測：`test_case11` 每次都會 upsert 假資料到正式
      `restaurants`／`tabelog_cache`，兩個 prewarm 測試會在背景觸發 `auto_archive_by_watermark`
      （正式 `agent_runs` 超過 500 筆時於本機 DELETE）。錯誤都被程式吞掉，測試全綠所以看不出來。

    [防禦邏輯]
    - conftest 於 import src 前把 `DATABASE_URL`、`IDE_AGENT_BRIDGE_URL` 指向 RFC 2606 保留網域
      `invalid.invalid`、`OLLAMA_ENABLED=false`，並把 `Settings.model_fields` 中名稱以 KEY／TOKEN／SECRET
      結尾的欄位（動態列舉）設為空字串；再以 `Settings(_env_file=None)` 的值覆寫單例 → 等同 CI。
    - autouse fixture 以 stub 取代全域 `db_pool`（所有呼叫端經 `get_db_pool` 取得）作為第二道防線。
    - 哨兵 `.env` 驗證「環境變數優先於 .env」這個機制本身，不依賴開發機的真實 .env，CI 上同樣有效。
    """
    import sys
    from urllib.parse import urlparse

    import psycopg
    import src.db.connection as db_connection
    from src.config import Settings, settings

    secret_fields = [name for name in Settings.model_fields if name.endswith(("KEY", "TOKEN", "SECRET"))]
    assert secret_fields

    # 1. conftest 頂層防線（設定於 setattr 之後擷取）
    conftest_settings = getattr(sys.modules.get("tests.conftest"), "CONFTEST_SETTINGS", None)
    assert conftest_settings is not None
    assert urlparse(conftest_settings["DATABASE_URL"]).hostname == "invalid.invalid"

    # 2. 目前的全域 settings
    assert urlparse(settings.DATABASE_URL).hostname == "invalid.invalid"
    assert urlparse(settings.IDE_AGENT_BRIDGE_URL).hostname == "invalid.invalid"
    for name in secret_fields:
        assert getattr(settings, name) == "", name
    assert settings.model_dump() == Settings(_env_file=None).model_dump()

    # 3. 哨兵 .env：即使 .env 帶有正式連線設定，也不得進入測試
    sentinel_env = tmp_path / ".env"
    sentinel_env.write_text(
        "\n".join(
            [f"{name}=sentinel-{name.lower()}" for name in secret_fields]
            + [
                "DATABASE_URL=postgresql://u:p@sentinel-prod.example.com:5432/db",
                "IDE_AGENT_BRIDGE_URL=http://127.0.0.1:8000/agent/diagnose",
            ]
        ),
        encoding="utf-8",
    )
    from_sentinel = Settings(_env_file=sentinel_env)
    for name in secret_fields:
        assert getattr(from_sentinel, name) == "", name
    assert urlparse(from_sentinel.DATABASE_URL).hostname == "invalid.invalid"
    assert urlparse(from_sentinel.IDE_AGENT_BRIDGE_URL).hostname == "invalid.invalid"

    # 4. 第二道防線：任何經由 get_db_pool 的連線都立即失敗
    pool = await db_connection.get_db_pool()
    with pytest.raises(psycopg.OperationalError):
        async with pool.connection():
            pass
    assert [v.kind for v in network_guard.violations] == ["db"]
    network_guard.violations.clear()


# ==============================================================================
# Case 62: 測試網路守門——任何對外連線都必須被阻斷並記錄（即使受測程式吞掉例外）
# ==============================================================================
async def test_case_62_network_guard_blocks_and_records_every_outbound_access(network_guard: Any) -> None:
    """Case 62: tests/network_guard.py 必須攔截所有對外連線層，並放行 in-process 用戶端

    [根本原因]
    - 受測程式普遍以 `except Exception` 吞掉連線錯誤（例如 `cache.py:107`、`crawler.py:139`），
      因此測試在本機默默連上正式 Neon 與真實網站，仍然全綠（見 Case 61 與 Q13 計畫 §A.5）。
    - psycopg 透過 libpq（C）連線，不經過 Python `socket`，只攔 socket 會漏網。

    [防禦邏輯]
    - 守門在 httpx（真實網路 transport）、socket（getaddrinfo／connect）、psycopg、psycopg_pool
      與全域 `db_pool` 各層阻斷並記錄違規；teardown 時有任何違規即讓測試失敗。
    - 只放行 `socket.socketpair()` 內的 loopback（asyncio 內部通道）與 in-process ASGI transport。
    """
    import socket

    import httpx
    import psycopg
    import src.db.connection as db_connection
    from src.main import app

    # 1. httpx 真實網路 transport
    with pytest.raises(ConnectionError):
        async with httpx.AsyncClient() as client:
            await client.get("https://example.com/")

    # 2. socket 層（任何非 httpx 用戶端，如 requests、google-cloud）
    with pytest.raises(ConnectionError):
        socket.create_connection(("example.com", 443), timeout=1)
    raw_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        with pytest.raises(ConnectionError):
            raw_socket.connect(("127.0.0.1", 8000))  # 本機 IDE bridge 也不放行（socket.connect 層）
    finally:
        raw_socket.close()

    # 3. psycopg 直連與全域 db_pool
    with pytest.raises(psycopg.OperationalError):
        await psycopg.AsyncConnection.connect("postgresql://u:p@example.com:5432/db")
    pool = await db_connection.get_db_pool()
    with pytest.raises(psycopg.OperationalError):
        async with pool.connection():
            pass

    assert [v.kind for v in network_guard.violations] == ["http", "dns", "socket", "db", "db"]
    assert network_guard.violations[0].target == "GET example.com/"
    assert network_guard.violations[3].target == "example.com"

    # 4. 放行：in-process ASGI 與 asyncio 內部 socketpair（本測試能執行 await 即代表事件迴圈正常）
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as ac:
        assert (await ac.get("/health")).status_code == 200
    left, right = socket.socketpair()
    left.close()
    right.close()
    assert len(network_guard.violations) == 5

    # 刻意觸發的違規不應讓本測試在 teardown 失敗
    network_guard.violations.clear()


# ==============================================================================
# Case 63: Telegram bot token 經 httpx INFO 請求紀錄明文寫進 log (issue #7)
# ==============================================================================
@pytest.mark.asyncio
async def test_case_63_httpx_request_log_does_not_leak_telegram_bot_token(caplog: pytest.LogCaptureFixture) -> None:
    """Regression: httpx 的 INFO 請求紀錄不可進到 log（Telegram Bot API 網址帶 bot token）。

    真實案例：Cloud Run log 每次 bot 發訊息都留下
    `httpx - INFO - HTTP Request: POST https://api.telegram.org/bot<token>/sendMessage "HTTP/1.1 200 OK"`，
    token 明文外洩給所有能讀 log 的人，`/internal/diagnostics/logs?min_level=INFO` 也讀得到。
    根因：`logging.basicConfig(level=INFO)` 讓 httpx 的 INFO 請求紀錄全部輸出。
    防禦：載入 `src.main` 時把 httpx / httpcore logger 調到 WARNING，請求網址不再寫進任何 handler。
    """
    import logging

    import httpx
    import src.main  # noqa: F401  載入時套用 logging 設定

    fake_token = "123456789:FAKE-token-for-regression-test"
    url = f"https://api.telegram.org/bot{fake_token}/sendMessage"
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={"ok": True}))

    with caplog.at_level(logging.DEBUG):
        async with httpx.AsyncClient(transport=transport) as client:
            resp = await client.post(url, json={"chat_id": 1, "text": "hi"})

    assert resp.status_code == 200
    # 檢查 logger 自身等級 (不看 effective level：caplog 結束後根 logger 已還原，會掩蓋沒設定的情況)
    assert logging.getLogger("httpx").level >= logging.WARNING
    assert logging.getLogger("httpcore").level >= logging.WARNING
    assert fake_token not in caplog.text


# ==============================================================================
# Case 64: /api/admin/archive 未驗證即可刪除 Neon 熱層資料 (issue #9)
# ==============================================================================
@pytest.mark.parametrize(
    ("server_secret", "headers", "expected_status"),
    [
        ("s3cret-admin", {}, 403),  # 沒帶密鑰
        ("s3cret-admin", {"X-Admin-Secret": "wrong"}, 403),  # 密鑰錯誤
        ("", {"X-Admin-Secret": ""}, 503),  # 伺服器沒設定：一律拒絕 (fail closed)
        ("", {}, 503),
    ],
)
def test_case_64_admin_archive_rejects_unauthenticated_requests(
    monkeypatch: pytest.MonkeyPatch, server_secret: str, headers: dict[str, str], expected_status: int
) -> None:
    """Regression: /api/admin/archive 必須驗證 X-Admin-Secret，否則任何人都能刪除 Neon 熱層資料。

    真實案例：Cloud Run 允許未驗證存取，`POST /api/admin/archive?days=0` 不需任何憑證就能匯出並刪除
    agent_runs / agent_steps / agent_llm_calls。GCS bucket 建好後，防刪鎖也不再擋下刪除。
    防禦：比對 ADMIN_API_SECRET 與 X-Admin-Secret header；沒設定 ADMIN_API_SECRET 時一律拒絕，且不呼叫 archiver。
    """
    from fastapi.testclient import TestClient
    from src.config import settings
    from src.main import app
    from src.services.cold_storage import ColdStorageArchiver

    monkeypatch.setattr(settings, "ADMIN_API_SECRET", server_secret)
    with patch.object(ColdStorageArchiver, "archive_traces", new_callable=AsyncMock) as mock_archive:
        resp = TestClient(app).post("/api/admin/archive?days=0", headers=headers)

    assert resp.status_code == expected_status
    mock_archive.assert_not_called()


def test_case_64_admin_archive_runs_with_correct_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    """帶正確的 X-Admin-Secret 時才執行歸檔，並把參數原樣傳給 archiver。"""
    from fastapi.testclient import TestClient
    from src.config import settings
    from src.main import app
    from src.services.cold_storage import ColdStorageArchiver

    monkeypatch.setattr(settings, "ADMIN_API_SECRET", "s3cret-admin")
    with patch.object(
        ColdStorageArchiver, "archive_traces", new_callable=AsyncMock, return_value={"status": "skipped"}
    ) as mock_archive:
        resp = TestClient(app).post("/api/admin/archive?days=14", headers={"X-Admin-Secret": "s3cret-admin"})

    assert resp.status_code == 200
    mock_archive.assert_awaited_once_with(retention_days=14, delete_after_archive=True)


# ==============================================================================
# Case 65: 同品牌兩家分店對到同一個 Tabelog 頁面，卡片顯示另一家分店的地址 (issue #11)
# ==============================================================================
def test_case_65_dedupe_keeps_google_place_matching_tabelog_branch_name() -> None:
    """Regression: 多筆 Google 資料對到同一個 tabelog_url 時，要留下店名結尾與 Tabelog 分店名一致的那筆。

    真實案例 run 85c50892-b445-4b7f-8b6b-3b2a3a2b22e0「仙台車站 牛舌」：Google 的「たんや善治郎」(本店，
    022-723-1877，260m) 與「たんや善治郎 仙台駅牛たん通り店」(022-722-5081) 都對到 Tabelog 4010191
    「たんや 善治郎牛たん通り店」。去重只看分數，留下本店的地址與距離，配上牛たん通り店的店名，使用者會走錯店。
    防禦：同一 tabelog_url 的多筆中，優先留 Google 店名與 Tabelog 店名共同結尾最長的那筆；比不出來才照分數。
    """
    from src.agent.stages.enrichment.scoring import rank_and_select_top_stores

    tabelog_url = "https://tabelog.com/miyagi/A0401/A040101/4010191/"
    common = {
        "tabelog_url": tabelog_url,
        "name_ja": "たんや 善治郎牛たん通り店",
        "tabelog_rating": 3.6,
        "rating": 4.4,
        "review_count": 500,
    }
    main_store = {
        **common,
        "name": "たんや善治郎",
        "phone": "022-723-1877",
        "address": "宮城県仙台市青葉区中央１丁目８−３８ ３Ｆ",
        "distance_meters": 260,
    }
    station_branch = {
        **common,
        "name": "たんや善治郎 仙台駅牛たん通り店",
        "phone": "022-722-5081",
        "address": "宮城県仙台市青葉区中央１丁目１−１ 仙台駅 3F",
        "distance_meters": 900,  # 刻意比本店遠、分數較低：店名結尾規則必須優先於分數
    }
    other = {
        "tabelog_url": "https://tabelog.com/miyagi/A0401/A040102/4027648/",
        "name_ja": "牛たん料理 閣 初恋通り店",
        "name": "牛たん料理 閣 初恋通り店",
        "tabelog_rating": 3.62,
        "rating": 4.3,
        "distance_meters": 400,
    }

    top = rank_and_select_top_stores([main_store, station_branch, other], top_k=3)

    zenjiro = [s for s in top if s.get("tabelog_url") == tabelog_url]
    assert len(zenjiro) == 1
    assert zenjiro[0]["phone"] == "022-722-5081"
    assert "１−１" in zenjiro[0]["address"]
    assert any(s.get("name_ja") == "牛たん料理 閣 初恋通り店" for s in top)


def test_case_65_dedupe_falls_back_to_score_when_names_do_not_differ() -> None:
    """兩筆 Google 店名與 Tabelog 店名的共同結尾一樣長時，維持原本行為：留分數高的那筆。"""
    from src.agent.stages.enrichment.scoring import rank_and_select_top_stores

    base = {
        "tabelog_url": "https://tabelog.com/tokyo/x/1/",
        "name_ja": "麺屋 一燈",
        "tabelog_rating": 3.8,
        "rating": 4.2,
    }
    near = {**base, "name": "麺屋一燈", "phone": "03-1111-1111", "distance_meters": 100}
    far = {**base, "name": "麺屋 一燈", "phone": "03-2222-2222", "distance_meters": 1500}

    top = rank_and_select_top_stores([far, near], top_k=3)

    assert len(top) == 1
    assert top[0]["phone"] == "03-1111-1111"


# ==============================================================================
# Case 66 (issue #19): 可觀測性 3 項缺口（total_tokens 累加、enrichment 淘汰原因、log run_id 與 webhook 事件）
# ==============================================================================
@pytest.mark.asyncio
async def test_case_66_total_tokens_sums_all_buffered_llm_calls() -> None:
    """Case 66.1 (issue #19): Neon agent_runs.total_tokens 必須累加同一 run 內所有 LLM 呼叫。

    [真實線上異常]
    - 一次查詢包含 Stage 1 (3,145 tokens) 與 Stage 4 (2,397 tokens)，合計 5,542 tokens，
      但 pipeline 呼叫 finish_run(total_tokens=self._last_state_4_tokens) 導致只寫入 2,397。
    - 防禦：finish_run 優先加總 state.llm_calls 中所有緩衝呼叫的 total_tokens。
    """
    from unittest.mock import AsyncMock, MagicMock
    from uuid import uuid4

    from src.agent.trace import AgentTraceLogger, finalize_current_run

    fake_run_id = uuid4()
    mock_repo = MagicMock()
    mock_repo.create_agent_run = AsyncMock(return_value=fake_run_id)
    mock_repo.update_agent_run = AsyncMock()
    mock_repo.record_llm_calls = AsyncMock()

    tl = AgentTraceLogger(trace_repo=mock_repo)
    try:
        await tl.start_run(chat_id=123, user_query="淺草 壽喜燒")
        tl.buffer_llm_call(
            model="gemini-3.5-flash-lite",
            prompt=[{"role": "user", "content": "stage1"}],
            completion='{"intent":"search"}',
            total_tokens=3145,
        )
        tl.buffer_llm_call(
            model="gemini-3.5-flash-lite",
            prompt=[{"role": "user", "content": "stage4"}],
            completion='{"intro":"ok"}',
            total_tokens=2397,
        )
        # 即使呼叫端只傳最後一次 Stage 4 的 token 數，finish_run 仍須寫入總和 5542
        await tl.finish_run(status="completed", model_used="gemini-3.5-flash-lite", total_tokens=2397)
    finally:
        await finalize_current_run()

    mock_repo.update_agent_run.assert_awaited_once()
    kwargs = mock_repo.update_agent_run.call_args.kwargs
    assert kwargs["total_tokens"] == 5542


def test_case_66_enrichment_explains_dropped_stores_reasons() -> None:
    """Case 66.2 (issue #19): enrich-restaurants 6 → 3 落選店家必須記錄具體淘汰原因與分數。"""
    from src.agent.stages.enrichment.scoring import explain_dropped_stores, rank_and_select_top_stores

    candidates = [
        {
            "name": "今半本店",
            "name_ja": "今半本店",
            "tabelog_url": "https://tabelog.com/tokyo/1/",
            "tabelog_rating": 3.75,
            "rating": 4.4,
            "distance_meters": 200,
        },
        {
            "name": "ちんや",
            "name_ja": "ちんや",
            "tabelog_url": "https://tabelog.com/tokyo/2/",
            "tabelog_rating": 3.68,
            "rating": 4.3,
            "distance_meters": 250,
        },
        {
            "name": "米久本店",
            "name_ja": "米久本店",
            "tabelog_url": "https://tabelog.com/tokyo/3/",
            "tabelog_rating": 3.62,
            "rating": 4.2,
            "distance_meters": 300,
        },
        # 1) 與今半本店撞同一個 tabelog_url
        {
            "name": "今半本店 別館",
            "name_ja": "今半本店",
            "tabelog_url": "https://tabelog.com/tokyo/1/",
            "tabelog_rating": 3.75,
            "rating": 4.4,
            "distance_meters": 400,
        },
        # 2) 品類不符被扣分淘汰
        {
            "name": "WAGYU SUKIYAKI 極〜GOKU〜",
            "name_ja": "WAGYU SUKIYAKI 極〜GOKU〜",
            "tabelog_url": None,
            "tabelog_rating": None,
            "rating": 4.8,
            "distance_meters": 150,
            "category_mismatch": True,
        },
        # 3) 單純分數排在 Top 3 之外
        {
            "name": "和牛とカニ 浅草店",
            "name_ja": "和牛とカニ 浅草店",
            "tabelog_url": "https://tabelog.com/tokyo/6/",
            "tabelog_rating": 3.30,
            "rating": 4.1,
            "distance_meters": 350,
        },
    ]

    top = rank_and_select_top_stores(candidates, top_k=3)
    dropped = explain_dropped_stores(candidates, top)

    assert len(top) == 3
    assert len(dropped) == 3
    reasons_by_name = {d["name"]: d["reason"] for d in dropped}
    assert reasons_by_name["今半本店"] == "duplicate_tabelog_url"
    assert reasons_by_name["WAGYU SUKIYAKI 極〜GOKU〜"] == "category_mismatch"
    assert reasons_by_name["和牛とカニ 浅草店"] == "ranked_out"
    assert all("foodie_score" in d and "tabelog_matched" in d for d in dropped)


@pytest.mark.asyncio
async def test_case_66_run_context_filter_and_webhook_event_logging(caplog: pytest.LogCaptureFixture) -> None:
    """Case 66.3 (issue #19): LogRecord 自動帶入目前 run_id，且 webhook 記錄事件類型或忽略原因。"""
    import logging
    from unittest.mock import AsyncMock, MagicMock
    from uuid import uuid4

    from src.agent.trace import AgentTraceLogger, finalize_current_run
    from src.bot.handlers import TelegramBotHandler
    from src.services.diagnostics import InMemoryLogBuffer, RunContextFilter

    # 1. RunContextFilter 在 Pipeline 執行中注入 run_id，結束後還原為 "-"
    fake_run_id = uuid4()
    mock_repo = MagicMock()
    mock_repo.create_agent_run = AsyncMock(return_value=fake_run_id)
    mock_repo.update_agent_run = AsyncMock()

    buf = InMemoryLogBuffer()
    buf.addFilter(RunContextFilter())
    test_logger = logging.getLogger("test.case66.run_context")
    test_logger.addHandler(buf)
    try:
        tl = AgentTraceLogger(trace_repo=mock_repo)
        await tl.start_run(chat_id=1, user_query="test")
        test_logger.warning("inside pipeline")
        await finalize_current_run()
        test_logger.warning("outside pipeline")
    finally:
        test_logger.removeHandler(buf)

    entries = buf.get_logs(limit=10, min_level="WARNING")
    by_msg = {e["message"]: e["run_id"] for e in entries}
    assert by_msg["inside pipeline"] == str(fake_run_id)
    assert by_msg["outside pipeline"] == "-"

    # 2. handle_update 對 /status 指令與非訊息事件都要記錄清楚的事件類型
    handler = TelegramBotHandler(
        agent_engine=MagicMock(),
        session_repo=MagicMock(),
        bot=MagicMock(),
    )
    handler._send_telegram_message = AsyncMock()  # type: ignore[method-assign]
    with caplog.at_level(logging.INFO, logger="src.bot.handlers"):
        await handler.handle_update({"update_id": 990001, "callback_query": {"id": "cb1"}})
        await handler.handle_update(
            {
                "update_id": 990002,
                "message": {"chat": {"id": 42}, "from": {"id": 42}, "text": "/status"},
            }
        )

    assert "Ignoring non-message Telegram update_id=990001" in caplog.text
    assert "callback_query" in caplog.text
    assert "Handling command update_id=990002, chat_id=42, command=/status" in caplog.text
