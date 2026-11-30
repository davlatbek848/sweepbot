"""Birja qatlami: Binance USDⓈ-M DEMO (REST, faqat standart kutubxona) va Paper simulyator.
Mainnet ataylab qo'shilmagan."""
import concurrent.futures
import hashlib
import hmac
import json
import logging
import random
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

from strategy import Candle

BASE_URL = "https://binance.com"
EU_COUNTRIES = ("DE", "FR", "GB", "PL", "FI", "SE", "CH", "ES", "IT", "AT", "CZ", "RO", "NO", "DK", "BE")
PROXIFLY_URL = "https://jsdelivr.net{cc}/data.txt"
log = logging.getLogger("exchange")


class ExchangeError(Exception):
    def __init__(self, code, msg):
        super().__init__(f"{code}: {msg}")
        self.code = code


class UnknownStatus(ExchangeError):
    """So'rov yuborilgan bo'lishi mumkin, natija noma'lum. Ko'r-ko'rona takrorlanmaydi."""


@dataclass(frozen=True)
class Filters:
    tick: float
    step: float
    min_qty: float
    max_qty: float
    min_notional: float


class BinanceDemo:
    def __init__(self, symbol, key=None, secret=None, recv_window=5000, proxy_url=None):
        self.symbol, self.key, self.secret, self.recv = symbol, key, secret, recv_window
        self.opener = None
        if proxy_url:
            self._set_proxy(proxy_url)
        else:
            self._find_working_eu_proxy()
        self.offset = 0
        self.sync_time()

    def _set_proxy(self, proxy_url):
        handler = urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url})
        self.opener = urllib.request.build_opener(handler)

    def _test_single_proxy(self, proxy):
        handler = urllib.request.ProxyHandler({"http": proxy, "https": proxy})
        opener = urllib.request.build_opener(handler)
        req = urllib.request.Request(BASE_URL + "/fapi/v1/time", headers={"User-Agent": "sweepbot"})
        with opener.open(req, timeout=3) as res:
            if res.status == 200:
                return proxy, opener
        raise ValueError("Bad status")

    def _find_working_eu_proxy(self):
        log.info("Yevropa proksilari parallel tekshirilmoqda...")
        direct_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        candidates = []

        def fetch_country(cc):
            req = urllib.request.Request(PROXIFLY_URL.format(cc=cc), headers={"User-Agent": "Mozilla/5.0"})
            with direct_opener.open(req, timeout=5) as r:
                return [l.strip() for l in r.read().decode().splitlines() if l.strip().startswith("http://")]

        with concurrent.futures.ThreadPoolExecutor(max_workers=15) as pool:
            for res in pool.map(lambda c: fetch_country(c) if c else [], EU_COUNTRIES):
                candidates.extend(res)

        random.shuffle(candidates)
        log.info("Jami %d ta Yevropa HTTP proksi topildi, tezkor ulanish tekshirilmoqda...", len(candidates))

        executor = concurrent.futures.ThreadPoolExecutor(max_workers=50)
        futures = {executor.submit(self._test_single_proxy, p): p for p in candidates}
        try:
            for future in concurrent.futures.as_completed(futures, timeout=20):
                try:
                    proxy, opener = future.result()
                    self.opener = opener
                    log.info("Ishlaydigan Yevropa proksisi ulandi: %s", proxy)
                    return
                except Exception:
                    continue
        except concurrent.futures.TimeoutError:
            pass
        finally:
            executor.shutdown(wait=False, cancel_futures=True)

        raise ExchangeError("PROXY", "20 soniya ichida ://binance.com ga ulanadigan proksi topilmadi.")

    def _request(self, method, path, params=None, signed=False):
        params = {k: v for k, v in (params or {}).items() if v is not None}
        headers = {"User-Agent": "sweepbot"}
        attempts = 3 if method == "GET" else 1
        for attempt in range(attempts):
            p = dict(params)
            if signed:
                p.update(timestamp=self.now_ms(), recvWindow=self.recv)
            query = urllib.parse.urlencode(p)
            if signed:
                query += "&signature=" + hmac.new(self.secret.encode(), query.encode(), hashlib.sha256).hexdigest()
                headers["X-MBX-APIKEY"] = self.key
            url = BASE_URL + path + ("?" + query if query else "")
            try:
                req = urllib.request.Request(url, method=method, headers=headers)
                with self.opener.open(req, timeout=10) as r:
                    return json.loads(r.read())

            except urllib.error.HTTPError as e:
                try:
                    body = json.loads(e.read())
                    code, msg = body.get("code", e.code), body.get("msg", e.reason)
                except ValueError:
                    code, msg = e.code, e.reason
                log.error("API xato %s %s -> HTTP %s, %s %s", method, path, e.code, code, msg)
                if code == -1021:
                    self.sync_time()
                    if attempt + 1 < attempts:
                        continue
                if e.code >= 500 or code == -1007:
                    if attempt + 1 < attempts:
                        time.sleep(1)
                        continue
                    if method != "GET":
                        raise UnknownStatus(code, msg)
                raise ExchangeError(code, msg)
            except (urllib.error.URLError, TimeoutError, ConnectionError, ValueError) as e:
                log.error("tarmoq xatosi %s %s: %s", method, path, e)
                if attempt + 1 < attempts:
                    try:
                        self._find_working_eu_proxy()
                    except Exception:
                        time.sleep(1)
                    continue
                raise (ExchangeError if method == "GET" else UnknownStatus)("NET", str(e))

    # --- ochiq ma'lumot ---
    def sync_time(self):
        t0 = int(time.time() * 1000)
        server = self._request("GET", "/fapi/v1/time")["serverTime"]
        self.offset = server - (t0 + int(time.time() * 1000)) // 2

    def now_ms(self):
        return int(time.time() * 1000) + self.offset

    def filters(self) -> Filters:
        info = self._request("GET", "/fapi/v1/exchangeInfo")
        s = next(x for x in info["symbols"] if x["symbol"] == self.symbol)
        f = {x["filterType"]: x for x in s["filters"]}
        lot = f.get("MARKET_LOT_SIZE", f["LOT_SIZE"])
        return Filters(float(f["PRICE_FILTER"]["tickSize"]), float(lot["stepSize"]), float(lot["minQty"]),
                       float(lot["maxQty"]), float(f["MIN_NOTIONAL"]["notional"]))

    def closed_candles(self, limit=150):
        rows = self._request("GET", "/fapi/v1/klines", dict(symbol=self.symbol, interval="5m", limit=limit))
        now = self.now_ms()
        return [Candle(int(r[0]), *map(float, r[1:5])) for r in rows if int(r[6]) < now]

    def price(self):
        return float(self._request("GET", "/fapi/v1/ticker/price", dict(symbol=self.symbol))["price"])

    # --- hisob ---
    def _signed(self, method, path, **params):
        return self._request(method, path, params, signed=True)

    def setup(self, leverage):
        if self._signed("GET", "/fapi/v1/positionSide/dual")["dualSidePosition"]:
            raise ExchangeError("MODE", "Hedge Mode yoqilgan. One-way Mode ga o'tkazing.")
        try:
            self._signed("POST", "/fapi/v1/marginType", symbol=self.symbol, marginType="ISOLATED")
        except ExchangeError as e:
            if e.code != -4046:                          # allaqachon ISOLATED
                raise
        r = self._signed("POST", "/fapi/v1/leverage", symbol=self.symbol, leverage=leverage)
        if int(r["leverage"]) != leverage:
            raise ExchangeError("LEV", f"leverage {r['leverage']} o'rnatildi, kutilgan {leverage}")

    def position(self):
        """(miqdor ishorasi bilan, kirish narxi)"""
        for p in self._signed("GET", "/fapi/v3/positionRisk", symbol=self.symbol):
            if p.get("positionSide", "BOTH") == "BOTH":
                return float(p["positionAmt"]), float(p["entryPrice"])
        return 0.0, 0.0

    def has_open_orders(self):
        return bool(self._signed("GET", "/fapi/v1/openOrders", symbol=self.symbol)
                    or self._signed("GET", "/fapi/v1/openAlgoOrders", symbol=self.symbol))

    # --- orderlar ---
    def market(self, side, qty, reduce_only, client_id):
        r = self._signed("POST", "/fapi/v1/order", symbol=self.symbol, side=side, type="MARKET",
                         quantity=f"{qty:.8f}".rstrip("0").rstrip("."), reduceOnly="true" if reduce_only else None,
                         newClientOrderId=client_id, newOrderRespType="RESULT")
        return float(r.get("avgPrice") or 0)

    def conditional(self, kind, side, qty, trigger, client_id, working_type):
        """kind: STOP_MARKET yoki TAKE_PROFIT_MARKET. Doim reduceOnly."""
        r = self._signed("POST", "/fapi/v1/algoOrder", algoType="CONDITIONAL", symbol=self.symbol, side=side,
                         type=kind, quantity=f"{qty:.8f}".rstrip("0").rstrip("."),
                         triggerPrice=f"{trigger:.8f}".rstrip("0").rstrip("."), reduceOnly="true",
                         workingType=working_type, clientAlgoId=client_id)
        return r["algoId"]

    def cancel(self, algo_id):
        self._signed("DELETE", "/fapi/v1/algoOrder", symbol=self.symbol, algoId=algo_id)

    def cancel_all(self):
        self._signed("DELETE", "/fapi/v1/algoOpenOrders", symbol=self.symbol)

    def fills(self, since_ms):
        rows = self._signed("GET", "/fapi/v1/userTrades", symbol=self.symbol, startTime=since_ms, limit=1000)
        return [dict(id=r["id"], side=r["side"], qty=float(r["qty"]), price=float(r["price"]), pnl=float(r["realizedPnl"]),
                     fee=float(r["commission"]), fee_asset=r["commissionAsset"]) for r in rows]

class PaperExchange:
    """Order yubormaydi. Narx manbasi (`market_data`) dan oladi, bajarilishni taqlid qiladi.
    Barcha bajarilish taker; stop poll qilingan narxda to'ldiriladi (ideal emas)."""

    def __init__(self, market_data, cfg):
        self.md, self.cfg = market_data, cfg
        self.amt, self.entry, self.orders, self.log_, self.next_id = 0.0, 0.0, {}, [], 1

    def now_ms(self):
        return self.md.now_ms()

    def filters(self):
        return self.md.filters()

    def closed_candles(self, limit=150):
        return self.md.closed_candles(limit)

    def price(self):
        p = self.md.price()
        for oid, (kind, side, qty, trig) in list(self.orders.items()):
            if self.amt and self._triggered(kind, side, trig, p):
                self.orders.pop(oid)
                self._fill(side, qty, p, True)
        return p

    @staticmethod
    def _triggered(kind, side, trig, p):
        rising = (side == "BUY") == (kind == "STOP_MARKET")
        return p >= trig if rising else p <= trig

    def _fill(self, side, qty, price, reduce_only):
        signed = qty if side == "BUY" else -qty
        if reduce_only:
            if self.amt * signed >= 0:
                raise ExchangeError(-2022, "ReduceOnly rad etildi")
            signed = max(-abs(self.amt), min(abs(self.amt), signed))
        pnl = 0.0
        if self.amt * signed < 0:
            pnl = (price - self.entry) * (1 if self.amt > 0 else -1) * abs(signed)
        else:
            self.entry = price
        self.amt = round(self.amt + signed, 10)
        self.log_.append(dict(id=len(self.log_) + 1, t=self.now_ms(), side=side, qty=abs(signed), price=price, pnl=pnl,
                              fee=abs(signed) * price * self.cfg.taker_pct / 100, fee_asset="USDT"))

    def setup(self, leverage):
        pass

    def position(self):
        return self.amt, self.entry if self.amt else 0.0

    def has_open_orders(self):
        return bool(self.orders)

    def market(self, side, qty, reduce_only, client_id):
        p = self.md.price()
        self._fill(side, qty, p, reduce_only)
        return p

    def conditional(self, kind, side, qty, trigger, client_id, working_type):
        if self._triggered(kind, side, trigger, self.md.price()):
            raise ExchangeError(-2021, "Order would immediately trigger.")
        oid, self.next_id = self.next_id, self.next_id + 1
        self.orders[oid] = (kind, side, qty, trigger)
        return oid

    def cancel(self, algo_id):
        self.orders.pop(algo_id, None)

    def cancel_all(self):
        self.orders.clear()

    def fills(self, since_ms):
        return [f for f in self.log_ if f["t"] >= since_ms]
