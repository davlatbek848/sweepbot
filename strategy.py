"""4H tana zonasi + 5m sweep-qaytish signali. Bot va backtest shu kodni ishlatadi."""
from dataclasses import dataclass

M5 = 300_000
H4 = 14_400_000


@dataclass(frozen=True)
class Candle:
    t: int          # ochilish vaqti, ms UTC
    open: float
    high: float
    low: float
    close: float


@dataclass(frozen=True)
class Signal:
    side: str       # BUY / SELL
    time: int       # signal shami yopilgan vaqt, ms
    price: float    # signal shami close
    zone_high: float
    zone_low: float
    zone_pct: float
    overshoot_r: float
    mins_into_4h: int


class SweepDetector:
    """Yopilgan 5m shamlar ketma-ket beriladi. Zona faqat TO'LIQ oldingi 4H dan olinadi."""

    def __init__(self):
        self.window = None
        self.bars = []          # joriy 4H shamlari
        self.zone = None        # (high, low)
        self.ext = {}
        self.last_t = None

    def on_candle(self, c: Candle) -> list[Signal]:
        if self.last_t is not None and c.t <= self.last_t:
            return []
        self.last_t = c.t
        w = c.t - c.t % H4
        if w != self.window:
            self.zone = None
            if self.window == w - H4 and len(self.bars) == H4 // M5:
                a, b = self.bars[0].open, self.bars[-1].close
                if a != b:
                    self.zone = (max(a, b), min(a, b))
            self.window, self.bars, self.ext = w, [], {"BUY": None, "SELL": None}
        self.bars.append(c)
        if self.zone is None:
            return []
        zh, zl = self.zone
        out = []
        for side, d, line, extreme in (("BUY", 1, zl, c.low), ("SELL", -1, zh, c.high)):
            if d * (line - extreme) > 0:                 # chiziqdan tashqarida
                old = self.ext[side]
                self.ext[side] = extreme if old is None else (min if d == 1 else max)(old, extreme)
            if d * (c.close - line) > 0 and self.ext[side] is not None:
                if zl < c.close < zh:
                    close_t = c.t + M5
                    out.append(Signal(side, close_t, c.close, zh, zl, (zh - zl) / zl * 100,
                                      d * (line - self.ext[side]) / (zh - zl), (close_t - w) // 60_000))
                self.ext[side] = None
        return out


def passes_filters(s: Signal, cfg) -> bool:
    return (s.overshoot_r >= cfg.min_overshoot_r
            and s.zone_pct >= cfg.min_zone_pct
            and (cfg.max_mins_into_4h is None or s.mins_into_4h <= cfg.max_mins_into_4h)
            and (cfg.allow_buy if s.side == "BUY" else cfg.allow_sell))
