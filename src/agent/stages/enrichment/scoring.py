# -*- coding: utf-8 -*-
"""Foodie scoring, deterministic constraints, and store ranking for Enrichment stage."""

from __future__ import annotations

import re
from typing import Any, Optional

from src.agent.schemas import extract_preferences_from_text
from src.agent.stages.places_search import is_wide_area_origin
from src.services.category_guard import check_category_mismatch
from src.services.tabelog_scraper import TabelogScraper

_extract_min_budget_jpy = TabelogScraper._extract_min_budget_jpy


def calculate_foodie_score(store: dict[str, Any]) -> float:
    """計算單一店家老饕綜合重排得分 (Foodie Score)"""
    t_rating = store.get("tabelog_rating")
    g_rating = float(store.get("rating") or store.get("google_rating") or 3.5)
    dist_m = float(store.get("distance_meters") or 300)
    awards = store.get("awards") or []
    hyakumeiten = store.get("hyakumeiten") or []
    rev_count = int(store.get("review_count") or 0)

    # 1. 基礎評分 (Tabelog 優先，若無則降權折算上限 3.05)
    if t_rating and float(t_rating) > 0:
        base_score = float(t_rating)
    else:
        # 沿用日本在地老店保護曲線：壓平超過 4.4 星之 Google 虛高分，避免無 Tabelog 店家靠單一 4.8 星輾壓候選
        effective_g = min(g_rating, 4.4) if g_rating >= 3.8 else g_rating
        base_score = min(effective_g * 0.65, 3.05)  # Google 評分降權折算，確保 Tabelog 高分店絕對優先

    # 2. 老饕榮譽加分
    award_bonus = 0.0
    if awards or hyakumeiten:
        award_bonus += 0.15
    if rev_count >= 500:
        award_bonus += 0.05

    # 3. 距離懲罰 (僅對廣域景區豁免幾何中心點扣分；市區具體地標正常套用距離懲罰)
    dist_penalty = 0.0
    if not is_wide_area_origin(store.get("origin_name")):
        if dist_m > 1500:
            dist_penalty = 0.12
        elif dist_m > 800:
            dist_penalty = 0.05

    # 4. 硬性條件違反懲罰 (Deterministic Constraint Sensor) & 品類不符重度降權
    constraint_penalty = 0.45 if store.get("constraint_violation") is True else 0.0
    category_penalty = 1.50 if store.get("category_mismatch") is True else 0.0
    specialty_bonus = 0.10 if store.get("specialty_match") is True else 0.0
    side_dish_penalty = 0.10 if store.get("side_dish_provider") is True else 0.0

    return (
        base_score
        + award_bonus
        + specialty_bonus
        - dist_penalty
        - constraint_penalty
        - category_penalty
        - side_dish_penalty
    )


def apply_deterministic_constraints(
    stores: list[dict[str, Any]],
    modifier: Optional[str] = None,
    preferences: Optional[dict[str, Any]] = None,
    time_constraint: Optional[str] = None,
    budget_max_jpy: Optional[int] = None,
    cuisine: Optional[str] = None,
    search_keyword: Optional[str] = None,
    explore_category: Optional[str] = None,
    target_place_types: Optional[list[str]] = None,
) -> list[dict[str, Any]]:
    """Deterministic Constraint Sensor: 根據當輪 modifier、長期偏好、預算與時間對明確違反條件的店家標記降權"""
    if not stores:
        return []

    payment_reqs: set[str] = set()
    dietary_reqs: set[str] = set()

    if isinstance(preferences, dict):
        pay_list = preferences.get("payment_preferences")
        if isinstance(pay_list, list):
            payment_reqs.update(str(p) for p in pay_list if p)
        diet_list = preferences.get("dietary_restrictions")
        if isinstance(diet_list, list):
            dietary_reqs.update(str(d) for d in diet_list if d)

    if modifier:
        extracted = extract_preferences_from_text(modifier)
        payment_reqs.update(extracted.get("payment_preferences", []))
        dietary_reqs.update(extracted.get("dietary_restrictions", []))
        # 若 modifier 包含宵夜/早餐關鍵字且未傳入 time_constraint，自動啟動時間感知
        if not time_constraint:
            if any(k in modifier for k in ("宵夜", "深夜", "半夜")):
                time_constraint = "late_night"
            elif any(k in modifier for k in ("早餐", "早午餐", "早點")):
                time_constraint = "breakfast"
            elif any(k in modifier for k in ("現在有開", "現在開著", "營業中")):
                time_constraint = "now"

    check_category = bool(target_place_types)
    has_cuisine_ranking = bool(
        (cuisine or search_keyword or "").strip() not in ("", "熱門人氣美食", "熱門美食", "グルメ")
    )

    if (
        not payment_reqs
        and not dietary_reqs
        and not time_constraint
        and budget_max_jpy is None
        and not check_category
        and not has_cuisine_ranking
    ):
        return stores

    for store in stores:
        warnings: list[dict[str, str]] = []
        seen_types: set[str] = set()
        store_name = str(store.get("name_ja") or store.get("name") or "")

        def _add_warning(w_type: str, detail: str) -> None:
            if w_type not in seen_types:
                seen_types.add(w_type)
                warnings.append({"type": w_type, "detail": detail})

        # 1. 支付條件檢驗
        if "credit_card" in payment_reqs:
            is_cash_only = store.get("accepts_cash_only") is True
            cards = store.get("credit_cards")
            no_cards = isinstance(cards, list) and len(cards) == 0 and store.get("accepts_credit_cards") is not True
            if is_cash_only or no_cards:
                _add_warning("payment", "不符刷卡需求")

        if "paypay" in payment_reqs:
            if store.get("supports_paypay") is False or store.get("accepts_cash_only") is True:
                _add_warning("payment", "不符 PayPay 行動支付需求")

        # 2. 飲食禁忌檢驗
        matched_diet: list[str] = []
        if "不吃牛" in dietary_reqs and "牛" in store_name:
            matched_diet.append("牛")
        if "不吃豬" in dietary_reqs and any(k in store_name for k in ("豚", "豬", "猪")):
            matched_diet.append("豬")
        if "不吃生食" in dietary_reqs and any(k in store_name for k in ("寿司", "鮨", "刺身", "壽司")):
            matched_diet.append("生食")
        if "不吃辣" in dietary_reqs and any(k in store_name for k in ("激辛", "麻辣", "担々", "擔擔", "辛")):
            matched_diet.append("辣")
        if matched_diet:
            _add_warning("dietary", f"店名含忌口關鍵字（{'／'.join(matched_diet)}）")

        # 3. 營業時間與即時營業狀態檢驗 (Deterministic Hours Sensor)
        # 嚴格守門：只有在明確標註已打烊/今日公休 (open_now is False) 時才懲罰；若無資料 (open_now is None) 則保護不扣分
        if time_constraint in ("now", "late_night", "breakfast"):
            if store.get("open_now") is False:
                _add_warning("hours", "目前非營業時段／今日公休")

        # 4. 預算上限軟性檢驗 (Deterministic Budget Sensor)
        # 僅在明確取得下界金額且高於 budget_max_jpy 時標記降權，絕不刪除候選店家
        if budget_max_jpy is not None and budget_max_jpy > 0:
            lunch_min = _extract_min_budget_jpy(store.get("price_lunch"))
            dinner_min = _extract_min_budget_jpy(store.get("price_dinner"))
            if time_constraint == "late_night":
                effective_min = dinner_min if dinner_min is not None else lunch_min
            else:
                candidates_min = [p for p in (lunch_min, dinner_min) if p is not None]
                effective_min = min(candidates_min) if candidates_min else None
            if effective_min is not None and effective_min > budget_max_jpy:
                _add_warning("budget", f"略高於預算 ￥{budget_max_jpy:,}")

        if warnings:
            store["constraint_violation"] = True
            store["constraint_warnings"] = warnings

        if check_category:
            is_mismatch, cat_reason = check_category_mismatch(
                store,
                target_place_types=target_place_types,
            )
            if is_mismatch:
                store["category_mismatch"] = True
                if cat_reason:
                    existing_warnings = list(store.get("constraint_warnings") or [])
                    existing_warnings.append({"type": "category", "detail": cat_reason})
                    store["constraint_warnings"] = existing_warnings

        # 5. 專門店 vs 附屬菜單店 柔性加權 (依 Tabelog 分類與店名動態判定，零硬編碼字典)
        target_c = (cuisine or search_keyword or "").strip()
        if target_c and target_c not in ("熱門人氣美食", "熱門美食", "グルメ"):
            target_tokens = {target_c}
            if len(target_c) >= 2 and target_c.endswith(("丼", "鍋", "飯", "麵", "面")):
                target_tokens.add(target_c[-1])
            if target_c.startswith(("日式", "日本")):
                target_tokens.add(target_c[2:])

            genre = str(store.get("tabelog_genre") or "").strip()
            name = str(store.get("name_ja") or store.get("name") or "").strip()
            text_target = f"{genre} {name}"

            if any(tok in text_target for tok in target_tokens if tok):
                store["specialty_match"] = True
            elif genre:
                is_noodle_target = any(
                    k in target_c for k in ("そば", "蕎麦", "うどん", "烏龍", "ラーメン", "拉麵", "麺", "麵")
                )
                store_is_noodle = any(k in genre for k in ("そば", "蕎麦", "うどん", "ラーメン"))
                if store_is_noodle and not is_noodle_target:
                    store["side_dish_provider"] = True

    return stores


def _branch_suffix_len(store: dict[str, Any]) -> int:
    """Google 店名 (name) 與 Tabelog 店名 (name_ja) 去掉空白後的共同結尾長度，用來判斷是不是同一家分店。"""
    google_name = re.sub(r"\s+", "", str(store.get("name") or ""))
    tabelog_name = re.sub(r"\s+", "", str(store.get("name_ja") or ""))
    length = 0
    for a, b in zip(reversed(google_name), reversed(tabelog_name)):
        if a != b:
            break
        length += 1
    return length


def rank_and_select_top_stores(
    stores: list[dict[str, Any]],
    top_k: int = 3,
) -> list[dict[str, Any]]:
    """依老饕綜合得分降序重排，並進行嚴格去重 (Deduplication)，選取 Top K 高分店家，注入排名徽章"""
    if not stores:
        return []

    ranked = sorted(stores, key=calculate_foodie_score, reverse=True)

    # 同一 tabelog_url 有多筆 Google 資料時 (例如同品牌兩家分店都對到同一頁)，留下 Google 店名與
    # Tabelog 店名共同結尾最長的那筆，地址與距離才會是那家分店的 (issue #11)；一樣長時維持分數順序
    best_for_url: dict[str, dict[str, Any]] = {}
    for s in ranked:
        t_url = s.get("tabelog_url")
        if not t_url:
            continue
        current = best_for_url.get(t_url)
        if current is None or _branch_suffix_len(s) > _branch_suffix_len(current):
            best_for_url[t_url] = s
    ranked = [s for s in ranked if not s.get("tabelog_url") or best_for_url[s["tabelog_url"]] is s]

    deduped: list[dict[str, Any]] = []
    seen_tabelog_urls: set[str] = set()
    seen_names: set[str] = set()

    for s in ranked:
        t_url = s.get("tabelog_url")
        raw_name = s.get("name_ja") or s.get("name") or ""
        clean_name = re.sub(r"[\s\-_・，,（）()]+", "", raw_name).lower()

        if t_url and t_url in seen_tabelog_urls:
            continue
        if clean_name and clean_name in seen_names:
            continue

        if t_url:
            seen_tabelog_urls.add(t_url)
        if clean_name:
            seen_names.add(clean_name)

        deduped.append(s)
        if len(deduped) >= top_k:
            break

    top_stores = deduped
    rank_badges = ["🥇", "🥈", "🥉", "🏅", "🎖️"]
    for idx, s in enumerate(top_stores):
        s["rank_index"] = idx + 1
        s["rank_badge"] = rank_badges[idx] if idx < len(rank_badges) else f"#{idx + 1}"

    return top_stores


def explain_dropped_stores(
    all_enriched: list[dict[str, Any]],
    top_stores: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """為未入選 Top K 的候選店家產出明確淘汰原因摘要，供 Neon / Langfuse / Cloud Run 追蹤 (issue #19)。"""
    if not all_enriched:
        return []

    top_ids = {id(s) for s in top_stores}
    ranked = sorted(all_enriched, key=calculate_foodie_score, reverse=True)

    # 重現 rank_and_select_top_stores 的 URL 與名稱去重邏輯，準確區分重複淘汰與分數落選
    best_for_url: dict[str, dict[str, Any]] = {}
    for s in ranked:
        t_url = s.get("tabelog_url")
        if not t_url:
            continue
        current = best_for_url.get(t_url)
        if current is None or _branch_suffix_len(s) > _branch_suffix_len(current):
            best_for_url[t_url] = s

    seen_names: set[str] = set()
    dropped: list[dict[str, Any]] = []
    for s in ranked:
        t_url = s.get("tabelog_url")
        raw_name = str(s.get("name_ja") or s.get("name") or "")
        clean_name = re.sub(r"[\s\-_・，,（）()]+", "", raw_name).lower()

        if id(s) in top_ids:
            if clean_name:
                seen_names.add(clean_name)
            continue

        if t_url and best_for_url.get(t_url) is not s:
            reason = "duplicate_tabelog_url"
        elif clean_name and clean_name in seen_names:
            reason = "duplicate_name"
        elif s.get("category_mismatch") is True:
            reason = "category_mismatch"
        elif s.get("constraint_violation") is True:
            reason = "constraint_violation"
        else:
            reason = "ranked_out"

        if clean_name and reason not in ("duplicate_tabelog_url", "duplicate_name"):
            seen_names.add(clean_name)

        dropped.append(
            {
                "name": raw_name,
                "reason": reason,
                "foodie_score": round(calculate_foodie_score(s), 3),
                "tabelog_rating": s.get("tabelog_rating"),
                "google_rating": s.get("rating") or s.get("google_rating"),
                "tabelog_matched": bool(t_url),
                "category_mismatch": bool(s.get("category_mismatch")),
                "constraint_violation": bool(s.get("constraint_violation")),
            }
        )

    return dropped
