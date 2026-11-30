#!/usr/bin/env python3
"""Botdagi o'sha signal (strategy.py) va darajalar (position.py) bilan tarixiy test.
  python backtest.py DATA/BTCUSDT-5m-*.csv
5m shamlarda ichki tartib noma'lum: stop bilan TP bir shamda tegsa STOP olinadi."""
import argparse
import csv
from dataclasses import replace

from config import Config
from position import open_trade
from strategy import Candle, SweepDetector, passes_filters

# bir tomon komissiyasi %: (kirish, TP, stop, vaqt)
MODELS = {"taker": (.05, .05, .05, .05),   # bot hozir shunday: hammasi market
          "aralash": (.05, .02, .05, .05),
          "maker": (.02, .02, .02, .02)}


def load(paths):
    out = []
    for p in sorted(paths):
        with open(p) as f:
            for r in csv.reader(f):
                if not r[0][0].isdigit():
                    continue
                t = int(r[0])
                out.append(Candle(t // 1000 if t > 10**14 else t, *map(float, r[1:5])))
    return out


def all_signals(candles):
    det = SweepDetector()
    return [(i, s) for i, c in enumerate(candles) for s in det.on_candle(c)]


def simulate(candles, i, s, cfg):
    t = open_trade(s.side, 1.0, s.price, s.time, cfg)
    n = max(1, cfg.max_hold_min // 5)
    j = i
    for j in range(i + 1, min(i + n, len(candles) - 1) + 1):
        c, d = candles[j], t.d
        worst, best = (c.low, c.high) if d == 1 else (c.high, c.low)
        stop = t.be if t.protected else t.sl
        if d * (worst - stop) <= 0:
            px = stop if d * (c.open - stop) > 0 else c.open
            return j, px, "BE" if t.protected else "SL"
        if d * (best - t.tp) >= 0:
            return j, t.tp, "TP"
        if t.should_protect(best):
            t.protected = True
            if d * (c.close - t.be) <= 0:       # shu shamda orqaga qaytgan
                return j, t.be, "BE"
    return j, candles[j].close, "TIME"


def run(candles, signals, cfg, model):
    fe, ftp, fst, ftm = MODELS[model]
    busy, rows = -1, []
    for i, s in signals:
        if i < busy or i + 1 >= len(candles) or not passes_filters(s, cfg):
            continue
        j, px, why = simulate(candles, i, s, cfg)
        busy = j
        d = 1 if s.side == "BUY" else -1
        gross = d * (px / s.price - 1) * cfg.notional
        fx = {"TP": ftp, "SL": fst, "BE": fst, "TIME": ftm}[why]
        fee = cfg.notional * (fe + fx * px / s.price) / 100
        rows.append(dict(time=s.time, side=s.side, entry=s.price, exit=px, reason=why,
                         gross_usd=gross, fee_usd=fee, net_usd=gross - fee))
    return rows


def summary(rows):
    n = len(rows)
    share = lambda k: 100 * sum(r["reason"] == k for r in rows) / n if n else 0
    return dict(trades=n, TP=share("TP"), BE=share("BE"), SL=share("SL"), TIME=share("TIME"),
                gross=sum(r["gross_usd"] for r in rows), fee=sum(r["fee_usd"] for r in rows),
                net=sum(r["net_usd"] for r in rows))


def main():
    from datetime import datetime, timezone
    ap = argparse.ArgumentParser()
    ap.add_argument("files", nargs="+")
    ap.add_argument("--out", default=".")
    a = ap.parse_args()
    candles = load(a.files)
    signals = all_signals(candles)
    base = Config()
    print(f"{len(candles)} sham, {len(signals)} xom signal, notional ${base.notional:.0f}")
    table, monthly = [], []
    for hold in (10, 15):
        for zone, mins in ((0, None), (1.0, None), (0, 150), (1.0, 150)):
            for be in (0.10, 0.04):
                cfg = replace(base, max_hold_min=hold, min_zone_pct=zone, max_mins_into_4h=mins,
                              be_fee_pct=be).validate()
                for m in MODELS:
                    rows = run(candles, signals, cfg, m)
                    by = {}
                    for r in rows:
                        k = datetime.fromtimestamp(r["time"] / 1000, timezone.utc).strftime("%Y-%m")
                        by[k] = by.get(k, 0) + r["net_usd"]
                    table.append(dict(hold=hold, zone=zone, max_mins=mins or 240, be_fee=be, model=m,
                                      **summary(rows), months_pos=sum(v > 0 for v in by.values()), months=len(by)))
                    if zone == 0 and mins is None and be == 0.10 and m == "taker":
                        monthly += [dict(hold=hold, month=k, net_usd=round(v, 2)) for k, v in sorted(by.items())]
                        with open(f"{a.out}/bt_trades_{hold}m.csv", "w", newline="") as f:
                            w = csv.DictWriter(f, fieldnames=rows[0]); w.writeheader(); w.writerows(rows)
    for name, data in (("bt_summary.csv", table), ("bt_monthly.csv", monthly)):
        with open(f"{a.out}/{name}", "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=data[0]); w.writeheader()
            w.writerows({k: round(v, 3) if isinstance(v, float) else v for k, v in r.items()} for r in data)
    print(" ".join(f"{k:>8}" for k in table[0]))
    for r in table:
        print(" ".join(f"{v:8.2f}" if isinstance(v, float) else f"{v!s:>8}" for v in r.values()))


if __name__ == "__main__":
    main()
