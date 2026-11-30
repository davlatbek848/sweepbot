"""python -m unittest test_bot -v   (internet va API kalit kerak emas)"""
import csv
import logging
import tempfile
import unittest
from pathlib import Path

from bot import Bot
from config import Config
from exchange import ExchangeError, Filters, PaperExchange, UnknownStatus
from position import open_trade
from strategy import H4, M5, Candle, Signal, SweepDetector

logging.disable(logging.CRITICAL)


class Market:
    def __init__(self):
        self.t, self.p = 1_700_000_000_000, 80_000.0

    def now_ms(self): return self.t
    def price(self): return self.p
    def filters(self): return Filters(0.1, 0.001, 0.001, 100, 50)
    def closed_candles(self, limit=150): return []


class T(unittest.TestCase):
    def setUp(self, cls=PaperExchange):
        self.dir = tempfile.TemporaryDirectory()
        self.m, self.cfg = Market(), Config()
        self.ex = cls(self.m, self.cfg)
        self.bot = Bot(self.ex, self.cfg, Path(self.dir.name) / "t.csv", sleep=lambda s: None)
        self.bot.start()

    def tearDown(self): self.dir.cleanup()

    def go(self, side="BUY"):
        self.bot.on_signal(Signal(side, self.m.t, self.m.p, 81000, 79000, 2.5, 0.8, 30))

    def tick(self, price, sec=1):
        self.m.p, self.m.t = price, self.m.t + sec * 1000
        for _ in range(2):
            if self.bot.trade:
                self.bot.manage()

    def row(self):
        return list(csv.DictReader(open(self.bot.journal)))[-1]

    def assert_flat(self):
        self.assertEqual(self.ex.amt, 0)
        self.assertFalse(self.ex.orders)
        self.assertIsNone(self.bot.trade)

    def test_levels(self):
        t = open_trade("BUY", .012, 80000, 0, self.cfg, .1)
        self.assertEqual((t.sl, t.trigger, t.tp, t.be), (79680, 80200, 80400, 80080))
        s = open_trade("SELL", .012, 80000, 0, self.cfg, .1)
        self.assertEqual((s.sl, s.trigger, s.tp, s.be), (80320, 79800, 79600, 79920))

    def test_entry_places_both_orders(self):
        self.go()
        self.assertEqual(self.ex.amt, .012)
        self.assertEqual(sorted(o[0] for o in self.ex.orders.values()), ["STOP_MARKET", "TAKE_PROFIT_MARKET"])

    def test_sl(self):
        for side, px in (("BUY", 79670), ("SELL", 80330)):
            self.m.p = 80000
            self.go(side); self.tick(px)
            self.assertEqual(self.row()["reason"], "SL"); self.assertLess(float(self.row()["net_usd"]), 0)
            self.assert_flat()

    def test_tp(self):
        for side, px in (("BUY", 80410), ("SELL", 79590)):
            self.m.p = 80000
            self.go(side); self.tick(px)
            self.assertEqual(self.row()["reason"], "TP"); self.assertGreater(float(self.row()["net_usd"]), 0)
            self.assert_flat()

    def test_protect_then_breakeven_covers_fee(self):
        for side, trig, back in (("BUY", 80210, 80079), ("SELL", 79790, 79921)):
            self.m.p = 80000
            self.go(side); self.tick(trig)
            self.assertTrue(self.bot.trade.protected)
            self.assertEqual(len(self.ex.orders), 2)             # eski SL bekor qilingan
            self.tick(back)
            r = self.row()
            self.assertEqual(r["reason"], "BE")
            self.assertAlmostEqual(float(r["net_usd"]), 0, delta=0.05)
            self.assert_flat()

    def test_price_back_before_be_stop_placed(self):
        self.go()
        real = self.ex.conditional
        def late(*a):
            self.m.p = 80050
            return real(*a)
        self.ex.conditional = late
        self.tick(80210)
        self.assertEqual(self.row()["reason"], "BE"); self.assert_flat()

    def test_be_failure_keeps_old_stop(self):
        self.go()
        def boom(*a): raise ExchangeError(-1000, "x")
        self.ex.conditional = boom
        self.tick(80210)
        self.assertFalse(self.bot.trade.protected)
        self.assertEqual(len(self.ex.orders), 2)

    def test_time_exit(self):
        self.go(); self.tick(80050, 9 * 60)
        self.assertIsNotNone(self.bot.trade)
        self.tick(80050, 60)
        self.assertEqual(self.row()["reason"], "TIME"); self.assert_flat()

    def test_stop_failure_flattens_and_halts(self):
        def boom(*a): raise ExchangeError(-4045, "limit")
        self.ex.conditional = boom
        self.go()
        self.assertEqual(self.row()["reason"], "EMERGENCY"); self.assert_flat(); self.assertTrue(self.bot.halted)

    def test_unknown_entry_status_flattens(self):
        real = self.ex.market
        def lost(side, qty, reduce_only, cid):
            real(side, qty, reduce_only, cid)
            if not reduce_only:
                raise UnknownStatus("NET", "timeout")
        self.ex.market = lost
        self.go(); self.assert_flat(); self.assertTrue(self.bot.halted)

    def test_guards(self):
        self.bot.on_signal(Signal("BUY", self.m.t - 60_000, 80000, 81000, 79000, 2.5, .8, 30))   # eskirgan
        self.bot.on_signal(Signal("BUY", self.m.t, 80000, 81000, 79000, 2.5, .3, 30))            # sayoz sweep
        self.bot.on_signal(Signal("BUY", self.m.t, 79000, 81000, 79000, 2.5, .8, 30))            # narx uzoqlashgan
        self.assert_flat()
        self.bot.day, self.bot.day_net = __import__("datetime").datetime.utcfromtimestamp(self.m.t/1000).date(), -20
        self.go(); self.assert_flat()

    def test_refuses_to_start_with_position(self):
        self.ex.amt = 0.01
        with self.assertRaises(RuntimeError):
            self.bot.start()

    def test_detector(self):
        d = SweepDetector(); out = []
        for i in range(48):                                       # zona 100..110
            o = 100 if i == 0 else 105; c = 110 if i == 47 else 105
            out += d.on_candle(Candle(i * M5, o, 111, 99, c))
        self.assertFalse(out)
        self.assertFalse(d.on_candle(Candle(H4, 105, 106, 94, 98)))          # tashqarida
        s = d.on_candle(Candle(H4 + M5, 98, 103, 97, 102))[0]                # qaytdi
        self.assertEqual((s.side, s.zone_low, s.zone_high), ("BUY", 100, 110))
        self.assertAlmostEqual(s.overshoot_r, 0.6)
        d2 = SweepDetector()                                       # to'liq bo'lmagan 4H -> zona yo'q
        for i in range(10, 48):
            d2.on_candle(Candle(i * M5, 100, 111, 99, 110))
        self.assertFalse(d2.on_candle(Candle(H4, 105, 106, 94, 102)))



    def test_telegram_commands_and_notifications(self):
        sent = []
        self.bot.tg.send = lambda txt: sent.append(txt)

        # /stop -> halted = True
        self.bot.cmd_queue.put("/stop")
        self.bot.process_commands()
        self.assertTrue(self.bot.halted)
        self.assertIn("/stop", sent[-1])

        # Pauza paytida yangi signalga kirmaydi
        self.go("BUY")
        self.assert_flat()

        # /resume -> halted = False
        self.bot.cmd_queue.put("/resume")
        self.bot.process_commands()
        self.assertFalse(self.bot.halted)

        # Pozitsiya ochamiz -> bildirishnoma keladi
        self.go("BUY")
        self.assertIn("KIRISH BUY", sent[-1])

        # /status -> ochiq pozitsiyani ko'rsatadi
        self.bot.cmd_queue.put("/status")
        self.bot.process_commands()
        self.assertIn("Ochiq pozitsiya: BUY", sent[-1])

        # /close -> MANUAL bilan yopiladi
        self.bot.cmd_queue.put("/close")
        self.bot.process_commands()
        self.assertEqual(self.row()["reason"], "MANUAL")
        self.assertIn("YOPILDI [MANUAL]", sent[-1])
        self.assert_flat()


if __name__ == "__main__":
    unittest.main()
