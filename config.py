"""Barcha sozlamalar. O'zgartirish: shu yerda yoki --config my.json orqali."""
import json
from dataclasses import dataclass, fields


@dataclass(frozen=True)
class Config:
    symbol: str = "BTCUSDT"
    # --- signal ---
    min_overshoot_r: float = 0.50        # zonadan tashqariga chiqish >= 50% zona balandligi
    min_zone_pct: float = 0.0            # masalan 1.00
    max_mins_into_4h: int | None = None
    allow_buy: bool = True
    allow_sell: bool = True
    # --- hajm ---
    margin_usd: float = 20.0
    leverage: int = 50                   # notional = margin * leverage = $1000
    # --- chiqish (kirish narxidan %, $1000 da: 0.40% = $4) ---
    sl_pct: float = 0.40
    tp_pct: float = 0.50
    be_trigger_pct: float = 0.25
    # BE stop uchun qoplanadigan aylanma komissiya. Kirish ham, stop ham market (taker)
    # bo'lgani uchun 0.10. Faqat maker bo'lsa 0.04 (market orderda bu yetmaydi!).
    be_fee_pct: float = 0.10
    max_hold_min: int = 10               # 10 yoki 15
    # --- komissiya (paper hisobi va backtest), bir tomon % ---
    maker_pct: float = 0.02
    taker_pct: float = 0.05
    # --- xavfsizlik ---
    max_signal_age_s: int = 20           # sham yopilganidan shuncha soniyadan keyin kirilmaydi
    max_entry_drift_pct: float = 0.10    # narx signal yopilishidan shuncha uzoqlashsa kirilmaydi
    max_daily_loss_usd: float = 20.0     # kunlik sof zarar chegarasi (UTC)
    max_trades_per_day: int = 20
    poll_s: float = 1.0
    stop_working_type: str = "CONTRACT_PRICE"
    # --- Telegram (ixtiyoriy, env var TG_BOT_TOKEN / TG_CHAT_ID ham ishlaydi) ---
    tg_bot_token: str = ""
    tg_chat_id: str = ""

    @property
    def notional(self) -> float:
        return self.margin_usd * self.leverage

    def validate(self):
        assert self.sl_pct > 0 and self.tp_pct > self.be_trigger_pct > self.be_fee_pct >= 0,             "tp > be_trigger > be_fee shart"
        assert self.max_hold_min > 0 and 1 <= self.leverage <= 125
        assert self.sl_pct < 0.7 * 100 / self.leverage, "SL likvidatsiyaga juda yaqin"
        return self

    @classmethod
    def load(cls, path=None, **overrides):
        data = {}
        if path:
            with open(path) as f:
                data = json.load(f)
        data.update({k: v for k, v in overrides.items() if v is not None})
        unknown = set(data) - {f.name for f in fields(cls)}
        assert not unknown, f"noma'lum sozlama: {unknown}"
        return cls(**data).validate()
