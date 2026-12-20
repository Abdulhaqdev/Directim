"""Claude sarfi va qolgan kredit.

Anthropic API hisobdagi qoldiqni bermaydi, shuning uchun har so'rov narxi token sonidan hisoblanadi va
egasi kiritgan qoldiqdan ayriladi. Narxlar: platform.claude.com/docs/en/about-claude/pricing (2026-12)."""
from __future__ import annotations

import json
import logging
import math
from datetime import timedelta

from .db import DB, iso, now
from .panel_view import TASHKENT

log = logging.getLogger("spend")

# 1 mln token narxi, $: kirish, keshga yozish (5 daqiqa), keshdan o'qish, chiqish
PRICES = {
    "claude-fable-5-2": (8, 10, .20, 40), "claude-fable-5-1": (10, 12.5, .25, 50), "claude-fable-5": (10, 12.5, 1, 50),
    "claude-opus-5-5": (4, 5, .20, 20), "claude-opus-5": (5, 6.25, .50, 25), "claude-opus-4": (5, 6.25, .50, 25),
    "claude-sonnet-5-5": (2, 2.5, .10, 10), "claude-sonnet-5": (2, 2.5, .20, 10), "claude-sonnet-4": (3, 3.75, .30, 15),
    "claude-haiku-5-5": (.10, .125, .01, .50), "claude-haiku-4-5": (1, 1.25, .10, 5),
}
LONG_PROMPT = {"claude-haiku-5-5": (100_000, 5)}  # shundan uzun so'rovda hamma narx shuncha barobar
LOW_USD, LOW_DAYS = 1.0, 3                         # «kam qoldi» ogohlantirishi


def cost(model: str, usage) -> float | None:
    """Bitta so'rov narxi ($); narxi noma'lum model — None."""
    key = max((k for k in PRICES if (model or "").startswith(k)), key=len, default=None)
    if not key:
        return None
    n = [int(getattr(usage, f, 0) or 0) for f in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens")]
    limit, times = LONG_PROMPT.get(key, (0, 1))
    total = sum(a * b for a, b in zip(n, PRICES[key])) / 1_000_000
    return total * times if limit and sum(n[:3]) > limit else total


class Spend:
    def __init__(self, db: DB):
        self.db = db

    def note(self, model: str, usage) -> None:
        """Har bir Claude javobidan keyin chaqiriladi; hisobdagi xato mijozga javobni to'xtatmasin."""
        try:
            usd = cost(model, usage)
            self.db.add_ai_usage(now().astimezone(TASHKENT).date().isoformat(), model, usd)
        except Exception:  # noqa: BLE001
            log.exception("Claude sarfini yozib bo'lmadi")

    def set_balance(self, usd: float) -> None:
        self.db.kv_set("claude_credit", json.dumps({"amount": usd, "before": self.db.ai_spent(), "at": iso()}))

    def summary(self) -> dict:
        today = now().astimezone(TASHKENT).date()
        since = lambda days: self.db.ai_spent((today - timedelta(days=days - 1)).isoformat())  # noqa: E731
        out = {"today": since(1), "week": since(7), "month": since(30), "left": None, "days": None, "low": False, "at": None,
               "unpriced": self.db.ai_unpriced()}
        saved = json.loads(self.db.kv_get("claude_credit") or "{}")
        if saved:
            left = max(0.0, saved["amount"] - (self.db.ai_spent() - saved["before"]))
            per_day = out["week"] / max(1, self.db.ai_usage_days((today - timedelta(days=6)).isoformat()))
            days = math.floor(left / per_day) if per_day > 0 else None
            out.update(left=left, at=saved["at"], days=days, low=left < LOW_USD or (days is not None and days < LOW_DAYS))
        return out
