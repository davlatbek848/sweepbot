"""Bitim holati: OCHIQ -> (+0.25%) HIMOYALANGAN (BE+fee) -> YOPILGAN. Birjadan mustaqil."""
import math
from dataclasses import dataclass


def round_to(x: float, step: float, mode=round) -> float:
    n = x / step
    n = mode(n + (1e-9 if mode is math.floor else -1e-9 if mode is math.ceil else 0))
    return round(n * step, 10)


@dataclass
class Trade:
    side: str
    qty: float
    entry: float
    opened_ms: int
    sl: float
    tp: float
    trigger: float
    be: float
    deadline_ms: int
    protected: bool = False

    @property
    def d(self) -> int:
        return 1 if self.side == "BUY" else -1

    @property
    def exit_side(self) -> str:
        return "SELL" if self.side == "BUY" else "BUY"

    def should_protect(self, price: float) -> bool:
        return not self.protected and self.d * (price - self.trigger) >= 0

    def expired(self, now_ms: int) -> bool:
        return now_ms >= self.deadline_ms


def open_trade(side, qty, entry, now_ms, cfg, tick=None) -> Trade:
    d = 1 if side == "BUY" else -1

    def level(pct, mode):
        x = entry * (1 + d * pct / 100)
        return x if tick is None else round_to(x, tick, mode)

    # BE foydali tomonga yaxlitlanadi (komissiya to'liq qoplansin)
    up, down = (math.ceil, math.floor) if d == 1 else (math.floor, math.ceil)
    return Trade(side, qty, entry, now_ms,
                 sl=level(-cfg.sl_pct, round), tp=level(cfg.tp_pct, round),
                 trigger=level(cfg.be_trigger_pct, up), be=level(cfg.be_fee_pct, up),
                 deadline_ms=now_ms + cfg.max_hold_min * 60_000)
