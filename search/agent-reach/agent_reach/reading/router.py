"""Discounted UCB1 + EWMA health adaptive multi-engine search router with daily spend guardrails."""

from __future__ import annotations

import math
import os
import random
from typing import Any

from .query_intel import classify_intent

DEFAULT_ENGINE_COSTS_USD = {
    "bocha": 0.004,
    "parallel": 0.001,
    "perplexity": 0.005,
    "tavily": 0.004,
    "serper": 0.002,
    "brave": 0.003,
    "brave-context": 0.004,
    "valyu": 0.006,
    "jina": 0.005,
    "exa": 0.004,
    "open-websearch": 0.0,
    "ddgs": 0.0,
    "bing-cn": 0.0,
}


def _load_telemetry():
    try:
        from telemetry import ledger

        return ledger
    except Exception:
        return None


class BanditRouter:
    """Latency-quality-cost online router replacing static Tier-0/Tier-1 waterfalls."""

    def __init__(
        self,
        *,
        explore_eps: float = 0.08,
        ucb_c: float = 0.45,
        half_life_hours: float = 24.0,
        daily_budget_usd: float | None = None,
    ):
        self.explore_eps = float(explore_eps)
        self.ucb_c = float(ucb_c)
        self.half_life_hours = float(half_life_hours)
        if daily_budget_usd is not None:
            self.daily_budget_usd = float(daily_budget_usd)
        else:
            try:
                self.daily_budget_usd = float(os.environ.get("WSC_DAILY_PAID_BUDGET_USD", "2.0"))
            except (TypeError, ValueError):
                self.daily_budget_usd = 2.0

    def within_paid_budget(self) -> bool:
        if self.daily_budget_usd <= 0:
            return False
        tel = _load_telemetry()
        if tel is None or not tel.is_enabled():
            return True
        return tel.daily_cost_usd("search") < self.daily_budget_usd

    def rank_engines(
        self,
        candidates: list[str],
        *,
        query: str = "",
        intent_info: dict[str, Any] | None = None,
        rng: random.Random | None = None,
        db_path: str | None = None,
        force_priors: bool = False,
    ) -> list[str]:
        """Order candidate search engines by prior + Discounted UCB1 reward with bounded exploration."""
        cands = list(candidates)
        if len(cands) <= 1:
            return cands

        tel = _load_telemetry()
        tel_active = bool(tel and tel.is_enabled(db_path))
        if not tel_active and not force_priors:
            return cands

        info = intent_info or classify_intent(query)
        cjk = bool(info.get("has_cjk"))
        intent = str(info.get("intent") or "general_web")

        # Intent-specific static prior when telemetry has insufficient samples
        priors: dict[str, float] = {}
        for idx, eng in enumerate(cands):
            base = (len(cands) - idx) * 0.02
            if cjk and eng in {"bocha", "bing-cn"}:
                base += 0.25
            if intent == "academic" and eng in {"valyu", "exa", "parallel"}:
                base += 0.22
            if intent == "code_docs" and eng in {"brave-context", "exa", "parallel", "open-websearch"}:
                base += 0.20
            priors[eng] = base

        stats = tel.engine_stats("search", half_life_hours=self.half_life_hours, db_path=db_path) if tel_active else {}
        if not stats:
            return sorted(cands, key=lambda e: (-priors[e], cands.index(e)))

        total_n = max(1.0, sum(float(s.get("decayed_n", 0.0)) for s in stats.values()))
        scored: list[tuple[float, int, str]] = []
        for idx, eng in enumerate(cands):
            st = stats.get(eng)
            if not st or float(st.get("decayed_n", 0.0)) < 0.25:
                # Optimistic initial bonus for under-explored engines
                sc = priors[eng] + 0.65
            else:
                dn = max(0.05, float(st["decayed_n"]))
                avg_r = float(st["avg_reward"])
                chal_pen = 0.8 * float(st.get("challenge_rate", 0.0))
                ucb = self.ucb_c * math.sqrt(math.log(total_n + 1.0) / dn)
                sc = avg_r + ucb + priors[eng] - chal_pen
            scored.append((sc, -idx, eng))

        scored.sort(reverse=True)
        ordered = [t[2] for t in scored]

        # Epsilon exploration: occasionally promote a healthy non-top candidate to second/first
        r_gen = rng or random
        if len(ordered) >= 2 and r_gen.random() < self.explore_eps:
            pick = r_gen.randrange(1, len(ordered))
            arm = ordered.pop(pick)
            ordered.insert(0, arm)
        return ordered

    def record_outcome(
        self,
        *,
        platform: str,
        engine: str,
        usable: bool,
        total_ms: float,
        returned: int = 0,
        blocked: bool = False,
        cache_hit: int = 0,
        policy: str = "ducb1",
        propensity: float = 1.0,
        db_path: str | None = None,
    ) -> None:
        tel = _load_telemetry()
        if tel is None:
            return
        eng_clean = str(engine or "unknown").split(" ", 1)[0]
        cost = 0.0 if cache_hit > 0 else DEFAULT_ENGINE_COSTS_USD.get(eng_clean, 0.0)
        q_score = min(1.0, 0.5 + 0.1 * returned) if usable else 0.0
        tel.record_event(
            op="search",
            domain_or_platform=platform,
            engine=eng_clean,
            policy=policy,
            propensity=propensity,
            cache_hit=cache_hit,
            challenge_detected=blocked,
            total_ms=total_ms,
            extracted_tokens=returned * 120,
            usable=usable,
            cost_usd=cost,
            quality_score=q_score,
            db_path=db_path,
        )
