#!/usr/bin/env python3
"""Sweep bot (skelet). Faqat PAPER yoki Binance DEMO + Telegram boshqaruvi.
  python bot.py --mode paper
  BINANCE_DEMO_API_KEY=... BINANCE_DEMO_API_SECRET=... TG_BOT_TOKEN=... TG_CHAT_ID=... python bot.py --mode demo

Telegram buyruqlari (faqat TG_CHAT_ID uchun):
  /status - joriy holat, ochiq pozitsiya, 4H zona va kunlik PnL
  /stop   - yangi savdolarni vaqtincha to'xtatish
  /resume - savdolarni qayta yoqish
  /close  - ochiq pozitsiyani darhol bozor narxida yopish

To'xtatish: Ctrl+C yoki papkada STOP nomli fayl yaratish (ochiq pozitsiya yopiladi).
Demo hisobida shu juftlikda faqat bot savdo qilsin: u barcha algo orderlarni bekor qiladi."""

import os
if os.path.exists(".env"):
    for line in open(".env", encoding="utf-8"):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip())



import argparse
import csv
import json
import logging
import math
import os
import queue
import sys
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from config import Config
from exchange import BinanceDemo, ExchangeError, PaperExchange
from position import open_trade, round_to
from strategy import M5, SweepDetector, passes_filters

log = logging.getLogger("bot")


import os
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

def start_health_server():
    port = int(os.environ.get("PORT", 10000))
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"OK")
        def log_message(self, format, *args):
            pass
    HTTPServer(("0.0.0.0", port), Handler).serve_forever()

threading.Thread(target=start_health_server, daemon=True).start()



class TelegramBridge:
    """Qo'shimcha kutubxonasiz (urllib + daemon thread) Telegram xabar va buyruqlar ko'prigi."""

    ALLOWED_COMMANDS = ("/status", "/stop", "/resume", "/close")

    def __init__(self, token: str, chat_id: str, cmd_queue: queue.Queue):
        self.token = (token or "").strip()
        self.chat_id = str(chat_id or "").strip()
        self.enabled = bool(self.token and self.chat_id)
        self.cmd_queue = cmd_queue
        self.offset = 0
        self._stop_evt = threading.Event()
        self._thread: threading.Thread | None = None

    def _api(self, method: str, payload: dict | None = None, timeout: int = 15) -> dict | None:
        if not self.enabled:
            return None
        url = f"https://api.telegram.org/bot{self.token}/{method}"
        data = urllib.parse.urlencode(payload or {}).encode("utf-8")
        req = urllib.request.Request(url, data=data, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:
            log.debug("Telegram %s xato: %s", method, e)
            return None

    def send(self, text: str) -> None:
        if not self.enabled:
            return
        threading.Thread(
            target=self._api,
            args=("sendMessage", {"chat_id": self.chat_id, "text": text}),
            daemon=True,
        ).start()

    def start(self) -> None:
        if not self.enabled:
            return
        # Bot qayta ishga tushganda eski o'qilmagan buyruqlarni o'tkazib yuborish
        res = self._api("getUpdates", {"offset": -1, "timeout": 0}, timeout=5)
        if res and res.get("ok") and res.get("result"):
            self.offset = res["result"][-1]["update_id"] + 1
        self._thread = threading.Thread(target=self._poll_loop, name="tg-poller", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_evt.set()

    def _poll_loop(self) -> None:
        while not self._stop_evt.is_set():
            res = self._api("getUpdates", {"offset": self.offset, "timeout": 10}, timeout=15)
            if not res or not res.get("ok"):
                self._stop_evt.wait(2.0)
                continue
            for upd in res.get("result", []):
                self.offset = upd["update_id"] + 1
                msg = upd.get("message") or {}
                cid = str((msg.get("chat") or {}).get("id", ""))
                text = (msg.get("text") or "").strip()
                if cid != self.chat_id or not text.startswith("/"):
                    continue
                cmd = text.split()[0].split("@")[0].lower()
                if cmd in self.ALLOWED_COMMANDS:
                    self.cmd_queue.put(cmd)


class Bot:
    def __init__(self, ex, cfg, journal="trades.csv", sleep=time.sleep, tg: TelegramBridge | None = None):
        self.ex, self.cfg, self.sleep = ex, cfg, sleep
        self.journal = Path(journal)
        self.det = SweepDetector()
        self.trade, self.stop_id, self.tp_id = None, None, None
        self.next_candle_ms = 0
        self.old_fills = set()
        self.day, self.day_net, self.day_n = None, 0.0, 0
        self.seq = 0
        self.halted = False
        self.cmd_queue: queue.Queue[str] = queue.Queue()
        token = getattr(cfg, "tg_bot_token", "") or os.getenv("TG_BOT_TOKEN", "")
        chat_id = getattr(cfg, "tg_chat_id", "") or os.getenv("TG_CHAT_ID", "")
        self.tg = tg if tg is not None else TelegramBridge(token, chat_id, self.cmd_queue)

    def _cid(self, tag):
        self.seq += 1
        return f"swp-{tag}-{self.ex.now_ms()}-{self.seq}"[:36]

    def _notify(self, text: str) -> None:
        self.tg.send(text)

    def start(self):
        self.filters = self.ex.filters()
        amt, _ = self.ex.position()
        if amt or self.ex.has_open_orders():
            raise RuntimeError(f"{self.cfg.symbol} da ochiq pozitsiya/order bor ({amt}). "
                               "Qo'lda tekshirib yoping, keyin botni ishga tushiring.")
        self.ex.setup(self.cfg.leverage)
        for c in self.ex.closed_candles():          # tarix: faqat holatni tiklash, savdo yo'q
            self.det.on_candle(c)
        self.next_candle_ms = (self.det.last_t or 0) + 2 * M5
        self.tg.start()
        zone_txt = f"{self.det.zone[1]:.1f} - {self.det.zone[0]:.1f}" if self.det.zone else "shakllanmoqda"
        log.info("tayyor | notional $%.0f (%sx) | SL %.2f%% TP %.2f%% trigger %.2f%% BE %.2f%% | %d daq | filtr %s",
                 self.cfg.notional, self.cfg.leverage, self.cfg.sl_pct, self.cfg.tp_pct,
                 self.cfg.be_trigger_pct, self.cfg.be_fee_pct, self.cfg.max_hold_min, self.filters)
        log.info("zona: %s", self.det.zone)
        self._notify(
            f"🟢 SweepBot ishga tushdi ({self.cfg.symbol})\n"
            f"Notional: ${self.cfg.notional:.0f} ({self.cfg.leverage}x) | Max hold: {self.cfg.max_hold_min} daq\n"
            f"Joriy 4H zona: {zone_txt}\n"
            f"Buyruqlar: /status /stop /resume /close"
        )

    def process_commands(self):
        """Navbatdagi Telegram buyruqlarini asosiy savdo oqimida xavfsiz bajaradi."""
        while True:
            try:
                cmd = self.cmd_queue.get_nowait()
            except queue.Empty:
                break

            if cmd == "/stop":
                self.halted = True
                log.warning("Telegram buyrug'i: /stop -> yangi savdolar to'xtatildi")
                self._notify("⏸ Bot pauzaga qo'yildi (/stop). Yangi signallarga kirilmaydi.\nDavom ettirish: /resume")

            elif cmd == "/resume":
                self.halted = False
                log.info("Telegram buyrug'i: /resume -> savdolar qayta yoqildi")
                self._notify("▶️ Bot qayta faollashtirildi (/resume).")

            elif cmd == "/close":
                if not self.trade:
                    self._notify("ℹ️ Hozir ochiq pozitsiya yo'q.")
                else:
                    log.warning("Telegram buyrug'i: /close -> pozitsiya qo'lda yopilmoqda")
                    self._notify("⚠️ /close buyrug'i qabul qilindi. Pozitsiya yopilmoqda...")
                    self.close("MANUAL")

            elif cmd == "/status":
                self._send_status()

    def _send_status(self):
        state = "⏸ PAUZA (halted)" if self.halted else "🟢 FAOL"
        zone_txt = f"{self.det.zone[1]:.1f} - {self.det.zone[0]:.1f}" if self.det.zone else "yo'q"
        lines = [
            f"📊 {self.cfg.symbol} | Holat: {state}",
            f"4H Zona: {zone_txt}",
            f"Bugungi natija: ${self.day_net:+.2f} ({self.day_n}/{self.cfg.max_trades_per_day} savdo)",
        ]
        if self.trade:
            t = self.trade
            try:
                cur_px = self.ex.price()
                upnl = t.d * (cur_px - t.entry) * t.qty
                px_txt = f"{cur_px:.1f} (uPnL: ${upnl:+.2f})"
            except ExchangeError:
                px_txt = "noma'lum"
            rem_min = max(0, (t.deadline_ms - self.ex.now_ms()) // 60_000)
            stop_lbl = f"{t.be:.1f} (BE+fee)" if t.protected else f"{t.sl:.1f} (SL)"
            lines.extend([
                f"📌 Ochiq pozitsiya: {t.side} {t.qty} @ {t.entry:.1f}",
                f"Joriy narx: {px_txt}",
                f"Stop: {stop_lbl} | TP: {t.tp:.1f}",
                f"Qolgan vaqt: ~{rem_min} daq",
            ])
        else:
            lines.append("📌 Ochiq pozitsiya: yo'q")
        self._notify("\n".join(lines))

    # --- asosiy qadam ---
    def step(self):
        self.process_commands()
        if self.trade:
            self.manage()
        now = self.ex.now_ms()
        if now < self.next_candle_ms:
            return
        fresh = [c for c in self.ex.closed_candles() if self.det.last_t is None or c.t > self.det.last_t]
        for c in fresh:
            signals = self.det.on_candle(c)
            log.info("sham %s O=%.1f H=%.1f L=%.1f C=%.1f | zona %s", utc(c.t), c.open, c.high, c.low,
                     c.close, self.det.zone)
            for s in signals:
                self.on_signal(s)
        if self.det.last_t is not None:
            self.next_candle_ms = self.det.last_t + 2 * M5

    def on_signal(self, s):
        c, now = self.cfg, self.ex.now_ms()
        log.info("SIGNAL %s @%.1f overshoot=%.2fR zona=%.2f%% 4H ichida %d daq", s.side, s.price,
                 s.overshoot_r, s.zone_pct, s.mins_into_4h)
        day = datetime.fromtimestamp(now / 1000, timezone.utc).date()
        if day != self.day:
            self.day, self.day_net, self.day_n = day, 0.0, 0
        why = None
        if not passes_filters(s, c):
            why = "filtr"
        elif self.halted:
            why = "bot to'xtatilgan"
        elif self.trade:
            why = "pozitsiya ochiq"
        elif (now - s.time) / 1000 > c.max_signal_age_s:
            why = "signal eskirgan"
        elif self.day_net <= -c.max_daily_loss_usd or self.day_n >= c.max_trades_per_day:
            why = "kunlik chegara"
        if why:
            log.info("kirilmadi: %s", why)
            return
        price = self.ex.price()
        if abs(price / s.price - 1) * 100 > c.max_entry_drift_pct:
            log.info("kirilmadi: narx uzoqlashdi (%.1f)", price)
            return
        self.enter(s.side, price)

    def enter(self, side, price):
        f, c = self.filters, self.cfg
        qty = round_to(c.notional / price, f.step, math.floor)
        if qty < f.min_qty or qty > f.max_qty or qty * price < f.min_notional:
            log.error("kirilmadi: qty=%s (%.2f$) birja chegarasiga mos emas %s", qty, qty * price, f)
            return
        if self.ex.position()[0] or self.ex.has_open_orders():
            log.error("kirilmadi: hisobda kutilmagan pozitsiya/order bor")
            self.halted = True
            self._notify("🚨 XATO: Hisobda kutilmagan ochiq pozitsiya/order bor. Bot to'xtatildi.")
            return
        t0 = self.ex.now_ms()
        try:
            # oldingi bitim fill'lari yangi bitim hisobiga qo'shilmasin
            self.old_fills = {x["id"] for x in self.ex.fills(t0 - 60_000)}
        except ExchangeError as e:
            log.error("kirilmadi: fill tarixi o'qilmadi (%s)", e)
            return
        try:
            avg = self.ex.market(side, qty, False, self._cid("in"))
            amt, entry = self.ex.position()
            if not amt:
                raise ExchangeError("FILL", "market orderdan keyin pozitsiya ko'rinmadi")
            self.trade = open_trade(side, abs(amt), avg or entry, t0, c, f.tick)
            t = self.trade
            log.info("KIRISH %s qty=%s @%.1f ($%.2f) SL=%.1f TP=%.1f trigger=%.1f BE=%.1f", side, t.qty,
                     t.entry, t.qty * t.entry, t.sl, t.tp, t.trigger, t.be)
            # avval stop, keyin TP: pozitsiya himoyasiz qolmasin
            self.stop_id = self.ex.conditional("STOP_MARKET", t.exit_side, t.qty, t.sl, self._cid("sl"),
                                               c.stop_working_type)
            self.tp_id = self.ex.conditional("TAKE_PROFIT_MARKET", t.exit_side, t.qty, t.tp, self._cid("tp"),
                                             c.stop_working_type)
            self.day_n += 1
            icon = "📈" if t.side == "BUY" else "📉"
            self._notify(
                f"{icon} KIRISH {t.side} {self.cfg.symbol}\n"
                f"Hajm: {t.qty} BTC (${t.qty * t.entry:.2f})\n"
                f"Kirish: {t.entry:.1f}\n"
                f"SL: {t.sl:.1f} | TP: {t.tp:.1f}\n"
                f"BE trigger: {t.trigger:.1f} -> BE: {t.be:.1f}"
            )
        except Exception as e:
            log.critical("kirish/himoya muvaffaqiyatsiz: %s -> pozitsiya yopiladi", e)
            if not self.trade:
                self.trade = open_trade(side, qty, price, t0, c, f.tick)
            self.halted = True                          # sabab tekshirilmaguncha yangi savdo yo'q
            self._notify(f"🚨 FAVQULODDA: Himoya orderi qo'yilmadi ({e}). Pozitsiya yopilmoqda!")
            self.sleep(2)                               # noma'lum holatdagi order ko'rinishi uchun
            self.close("EMERGENCY")

    def manage(self):
        t = self.trade
        amt, _ = self.ex.position()
        if not amt:                                     # SL / BE / TP birjada bajarildi
            self.finish(None)
            return
        price = self.ex.price()
        if t.expired(self.ex.now_ms()):
            self.close("TIME")
        elif t.should_protect(price):
            try:
                # yangi stop qo'yilgandan KEYIN eskisi bekor qilinadi
                new_id = self.ex.conditional("STOP_MARKET", t.exit_side, t.qty, t.be, self._cid("be"),
                                             self.cfg.stop_working_type)
            except ExchangeError as e:
                if e.code == -2021:                     # narx allaqachon BE dan orqaga qaytgan
                    self.close("BE")
                else:
                    log.error("BE stop qo'yilmadi (%s); eski SL turibdi, qayta urinamiz", e)
                return
            old, self.stop_id, t.protected = self.stop_id, new_id, True
            log.info("HIMOYA: narx %.1f >= trigger; stop %.1f -> BE+fee %.1f", price, t.sl, t.be)
            self._notify(f"🛡 HIMOYA (BE+fee) yoqildi ({t.side})\nYangi stop: {t.be:.1f}")
            try:
                self.ex.cancel(old)
            except ExchangeError as e:
                log.warning("eski SL bekor qilinmadi (%s); yopilishda tozalanadi", e)

    def close(self, reason):
        """Market + reduceOnly bilan yopish. Pozitsiya 0 bo'lmaguncha urinadi."""
        sent = False
        for attempt in range(5):
            try:
                amt, _ = self.ex.position()
                if not amt:
                    # biz order yubormagan bo'lsak, uni birja (SL/BE/TP) yopgan
                    return self.finish(reason if sent or reason == "EMERGENCY" else None)
                sent = True
                self.ex.market("SELL" if amt > 0 else "BUY", abs(amt), True, self._cid("out"))
            except ExchangeError as e:
                log.error("yopishda xato (%d-urinish): %s", attempt + 1, e)
                self.sleep(1)
        try:
            if not self.ex.position()[0]:
                return self.finish(reason)
        except ExchangeError as e:
            log.error("pozitsiyani tekshirib bo'lmadi: %s", e)
        self.halted = True
        log.critical("POZITSIYA YOPILMADI! Binance demo oynasida qo'lda yoping. Birjadagi orderlar qoldirildi.")
        self._notify("🚨 KRITIK: Pozitsiya yopilmadi! Binance demo oynasida qo'lda yoping!")

    def finish(self, reason):
        t = self.trade
        try:
            self.ex.cancel_all()
        except ExchangeError as e:
            log.error("orderlarni bekor qilishda xato: %s", e)
            self.halted = True
        fills = []
        for _ in range(10):                             # userTrades kechikishi mumkin
            try:
                fills = [x for x in self.ex.fills(t.opened_ms - 2000) if x["id"] not in self.old_fills]
            except ExchangeError as e:
                log.error("fill o'qilmadi: %s", e)
            if sum(x["qty"] for x in fills if x["side"] == t.exit_side) >= t.qty - 1e-9:
                break
            self.sleep(0.5)
        exits = [x for x in fills if x["side"] == t.exit_side]
        q = sum(x["qty"] for x in exits)
        exit_px = sum(x["qty"] * x["price"] for x in exits) / q if q else float("nan")
        gross = sum(x["pnl"] for x in fills)
        fee = sum(x["fee"] for x in fills if x["fee_asset"] == "USDT")
        net = gross - fee
        complete = q >= t.qty - 1e-9 and all(x["fee_asset"] == "USDT" for x in fills)
        if reason is None:
            mid = (t.tp + (t.be if t.protected else t.sl)) / 2
            reason = "TP" if t.d * (exit_px - mid) > 0 else ("BE" if t.protected else "SL")
        row = dict(time=utc(t.opened_ms), side=t.side, qty=t.qty, entry=t.entry, exit=round(exit_px, 2),
                   reason=reason, protected=t.protected, gross_usd=round(gross, 4), fee_usd=round(fee, 4),
                   net_usd=round(net, 4), complete=complete)
        new = not self.journal.exists()
        with self.journal.open("a", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=row)
            if new:
                w.writeheader()
            w.writerow(row)
        self.day_net += net
        log.info("YOPILDI %s | gross $%.2f | komissiya $%.2f | NET $%.2f | kunlik $%.2f%s", reason, gross, fee,
                 net, self.day_net, "" if complete else " | DIQQAT: hisob to'liq emas")
        badge = "✅" if net >= 0 else "❌"
        self._notify(
            f"{badge} YOPILDI [{reason}] {t.side}\n"
            f"Narx: {t.entry:.1f} → {exit_px:.1f}\n"
            f"Gross: ${gross:+.2f} | Fee: ${fee:.2f}\n"
            f"Sof PnL: ${net:+.2f}\n"
            f"Kunlik PnL: ${self.day_net:+.2f}"
        )
        self.trade = self.stop_id = self.tp_id = None

    def _smart_sleep(self, total_sec: float):
        """Kutish vaqtida Telegram buyruqlarini darhol (0.5s ichida) ushlab qoladi."""
        if total_sec <= 0.5:
            self.sleep(total_sec)
            return
        end = time.monotonic() + total_sec
        while time.monotonic() < end:
            if not self.cmd_queue.empty():
                self.process_commands()
            rem = end - time.monotonic()
            if rem <= 0:
                break
            self.sleep(min(0.5, rem))

    def run(self):
        self.start()
        try:
            while not Path("STOP").exists():
                try:
                    self.step()
                except ExchangeError as e:
                    log.error("qadam xatosi: %s (davom etamiz)", e)
                    if self.trade and self.trade.expired(self.ex.now_ms()):
                        self.close("TIME")
                if self.halted and not self.trade:
                    log.warning("bot pauzada (/resume yoki jarayonni to'xtatish kutilmoqda)")
                self._smart_sleep(self.cfg.poll_s)
        except KeyboardInterrupt:
            log.warning("Ctrl+C")
        finally:
            self.tg.stop()
            if self.trade:
                self.close("SHUTDOWN")


def utc(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--mode", choices=["paper", "demo"], default="paper")
    ap.add_argument("--config")
    ap.add_argument("--max-hold-min", type=int)
    ap.add_argument("--min-zone-pct", type=float)
    ap.add_argument("--max-mins-into-4h", type=int)
    a = ap.parse_args()
    cfg = Config.load(a.config, max_hold_min=a.max_hold_min, min_zone_pct=a.min_zone_pct,
                      max_mins_into_4h=a.max_mins_into_4h)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s",
                        handlers=[logging.StreamHandler(), logging.FileHandler(f"bot_{a.mode}.log")])
    if a.mode == "demo":
        key, secret = os.getenv("BINANCE_DEMO_API_KEY"), os.getenv("BINANCE_DEMO_API_SECRET")
        if not key or not secret:
            sys.exit("BINANCE_DEMO_API_KEY va BINANCE_DEMO_API_SECRET muhit o'zgaruvchilarini kiriting")
        ex = BinanceDemo(cfg.symbol, key, secret)
    else:
        ex = PaperExchange(BinanceDemo(cfg.symbol), cfg)
    Bot(ex, cfg, journal=f"trades_{a.mode}.csv").run()


if __name__ == "__main__":
    main()
