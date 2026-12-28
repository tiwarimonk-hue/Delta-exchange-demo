import asyncio
import json
import time
import logging
import aiohttp
import websockets
from config import BINANCE_WS_URL, BYBIT_WS_URL, SYMBOL_CACHE_TTL_SEC
from rate_guard import ExchangeRateGuard
from storage import load_symbol_cache, save_symbol_cache

logger = logging.getLogger("ws_feeds")


class MarketCache:
    def __init__(self):
        self.binance: dict[str, dict] = {}
        self.bybit: dict[str, dict] = {}
        self.binance_tradable: set[str] = set()
        self.bybit_tradable: set[str] = set()
        self.binance_guard = ExchangeRateGuard("Binance")
        self.bybit_guard = ExchangeRateGuard("Bybit")
        self.binance_time_offset_ms = 0
        self.bybit_time_offset_ms = 0
        self.symbol_cache_updated_at = 0

    def _is_bn_tradable(self, sym: str) -> bool:
        return (not self.binance_tradable) or (sym in self.binance_tradable)

    def _is_by_tradable(self, sym: str) -> bool:
        return (not self.bybit_tradable) or (sym in self.bybit_tradable)

    def get_top_exchange_coins(self, exchange: str, limit: int = 10) -> list[dict]:
        src = self.binance if exchange == "Binance" else self.bybit
        rows = []
        now_ms = int(time.time() * 1000)
        for sym, d in src.items():
            if exchange == "Binance" and not self._is_bn_tradable(sym):
                continue
            if exchange == "Bybit" and not self._is_by_tradable(sym):
                continue
            mp = d.get("mark_price", 0.0)
            if mp <= 0:
                continue
            fr = d.get("funding_rate_pct", 0.0)
            nxt = d.get("next_funding_ms", 0)
            sec_left = max(0, (nxt - now_ms) // 1000) if nxt > 0 else 0
            rows.append({
                "symbol": sym,
                "exchange": exchange,
                "mark_price": mp,
                "funding_rate_pct": round(fr, 4),
                "next_funding_ms": nxt,
                "seconds_left": sec_left,
                "side": "LONG" if fr < 0 else "SHORT",
            })
        rows.sort(key=lambda x: abs(x["funding_rate_pct"]), reverse=True)
        return rows[:limit]

    def get_opportunities(self) -> dict:
        same_ts = []
        diff_tf = []
        now_ms = int(time.time() * 1000)

        for sym, bn in self.binance.items():
            if not self._is_bn_tradable(sym) or not self._is_by_tradable(sym):
                continue
            by = self.bybit.get(sym)
            if not by:
                continue
            bn_p = bn.get("mark_price", 0.0)
            by_p = by.get("mark_price", 0.0)
            if bn_p <= 0 or by_p <= 0:
                continue

            bn_f = bn.get("funding_rate_pct", 0.0)
            by_f = by.get("funding_rate_pct", 0.0)
            bn_next = bn.get("next_funding_ms", 0)
            by_next = by.get("next_funding_ms", 0)
            price_gap_pct = ((by_p - bn_p) / bn_p) * 100.0

            if bn_next > 0 and by_next > 0 and abs(bn_next - by_next) <= 5000:
                # Same Timestamp: दोनों एक साथ सेटल होंगे
                spread = abs(bn_f - by_f)
                if by_f < bn_f:
                    long_ex, short_ex = "Bybit", "Binance"
                    long_rate, short_rate = by_f, bn_f
                else:
                    long_ex, short_ex = "Binance", "Bybit"
                    long_rate, short_rate = bn_f, by_f
                target_ms = max(bn_next, by_next)
                same_ts.append({
                    "symbol": sym,
                    "tf_type": "SAME_TS",
                    "target_exchange": "BOTH",
                    "binance_price": bn_p,
                    "bybit_price": by_p,
                    "binance_funding_pct": round(bn_f, 4),
                    "bybit_funding_pct": round(by_f, 4),
                    "spread_pct": round(spread, 4),
                    "price_gap_pct": round(price_gap_pct, 4),
                    "long_ex": long_ex,
                    "short_ex": short_ex,
                    "long_rate_pct": round(long_rate, 4),
                    "short_rate_pct": round(short_rate, 4),
                    "next_funding_ms": target_ms,
                    "seconds_left": max(0, (target_ms - now_ms) // 1000),
                })
            elif bn_next > 0 and by_next > 0:
                # Different Timeframe (जैसे 1h बनाम 4h): जो पहले सेटल होगा उसी को टारगेट करें
                if bn_next < by_next:
                    target_ex, target_rate, target_ms = "Binance", bn_f, bn_next
                    hedge_ex = "Bybit"
                else:
                    target_ex, target_rate, target_ms = "Bybit", by_f, by_next
                    hedge_ex = "Binance"

                if target_rate < 0:
                    long_ex, short_ex = target_ex, hedge_ex
                else:
                    long_ex, short_ex = hedge_ex, target_ex

                diff_tf.append({
                    "symbol": sym,
                    "tf_type": "DIFF_TF",
                    "target_exchange": target_ex,
                    "binance_price": bn_p,
                    "bybit_price": by_p,
                    "binance_funding_pct": round(bn_f, 4),
                    "bybit_funding_pct": round(by_f, 4),
                    "spread_pct": round(abs(target_rate), 4),
                    "target_rate_pct": round(target_rate, 4),
                    "price_gap_pct": round(price_gap_pct, 4),
                    "long_ex": long_ex,
                    "short_ex": short_ex,
                    "long_rate_pct": round(target_rate if long_ex == target_ex else 0.0, 4),
                    "short_rate_pct": round(target_rate if short_ex == target_ex else 0.0, 4),
                    "next_funding_ms": target_ms,
                    "seconds_left": max(0, (target_ms - now_ms) // 1000),
                    "bn_seconds_left": max(0, (bn_next - now_ms) // 1000),
                    "by_seconds_left": max(0, (by_next - now_ms) // 1000),
                })

        same_ts.sort(key=lambda x: x["spread_pct"], reverse=True)
        diff_tf.sort(key=lambda x: x["spread_pct"], reverse=True)
        return {"same_ts": same_ts, "diff_tf": diff_tf}

    def find_opportunity(self, symbol: str) -> dict | None:
        opps = self.get_opportunities()
        for row in opps["same_ts"]:
            if row["symbol"] == symbol:
                return row
        for row in opps["diff_tf"]:
            if row["symbol"] == symbol:
                return row
        return None


async def load_or_refresh_tradable_symbols(cache: MarketCache):
    """24 घंटे कैश: REST ब्लॉक होने पर भी पुरानी लिस्ट से WS चालू रहेगा।"""
    cached = await load_symbol_cache()
    now = int(time.time())
    if cached:
        bn_list = cached.get("binance_tradable", [])
        by_list = cached.get("bybit_tradable", [])
        ts = int(cached.get("updated_at", 0))
        if bn_list:
            cache.binance_tradable = set(bn_list)
        if by_list:
            cache.bybit_tradable = set(by_list)
        cache.symbol_cache_updated_at = ts
        if bn_list and by_list and (now - ts) < SYMBOL_CACHE_TTL_SEC:
            logger.info(f"Using cached tradable symbols (Binance={len(bn_list)}, Bybit={len(by_list)})")
            return

    updated = False
    async with aiohttp.ClientSession() as session:
        # Binance TRADING-only USDT Perpetuals (1 बार)
        if not cache.binance_guard.is_paused():
            try:
                url = "https://fapi.binance.com/fapi/v1/exchangeInfo"
                async with session.get(url, timeout=aiohttp.ClientTimeout(total=10)) as resp:
                    cache.binance_guard.register_http_status(resp.status, resp.headers.get("Retry-After", ""))
                    if resp.status == 200:
                        data = await resp.json()
                        syms = [
                            s["symbol"]
                            for s in data.get("symbols", [])
                            if s.get("status") == "TRADING"
                            and s.get("quoteAsset") == "USDT"
                            and s.get("contractType") == "PERPETUAL"
                        ]
                        if syms:
                            cache.binance_tradable = set(syms)
                            updated = True
                            logger.info(f"Fetched {len(syms)} Binance TRADING symbols.")
            except Exception as e:
                logger.warning(f"Binance exchangeInfo skipped: {e}")

        await asyncio.sleep(0.4)

        # Bybit Trading-only Linear USDT Perpetuals (1 बार)
        if not cache.bybit_guard.is_paused():
            try:
                url = "https://api.bybit.com/v5/market/instruments-info?category=linear&limit=1000"
                async with session.get(url, timeout=aiohttp.ClientTimeout(total=10)) as resp:
                    cache.bybit_guard.register_http_status(resp.status, resp.headers.get("Retry-After", ""))
                    if resp.status == 200:
                        data = await resp.json()
                        syms = [
                            x["symbol"]
                            for x in data.get("result", {}).get("list", [])
                            if x.get("status") == "Trading"
                            and x.get("quoteCoin") == "USDT"
                            and x.get("contractType") == "LinearPerpetual"
                        ]
                        if syms:
                            cache.bybit_tradable = set(syms)
                            updated = True
                            logger.info(f"Fetched {len(syms)} Bybit Trading symbols.")
            except Exception as e:
                logger.warning(f"Bybit instruments-info skipped: {e}")

    if updated:
        cache.symbol_cache_updated_at = now
        await save_symbol_cache({
            "updated_at": now,
            "binance_tradable": sorted(cache.binance_tradable),
            "bybit_tradable": sorted(cache.bybit_tradable),
        })


async def sync_server_times_once(cache: MarketCache):
    async with aiohttp.ClientSession() as session:
        if not cache.binance_guard.is_paused():
            try:
                t0 = int(time.time() * 1000)
                async with session.get("https://fapi.binance.com/fapi/v1/time", timeout=aiohttp.ClientTimeout(total=6)) as resp:
                    cache.binance_guard.register_http_status(resp.status, resp.headers.get("Retry-After", ""))
                    if resp.status == 200:
                        data = await resp.json()
                        t1 = int(time.time() * 1000)
                        cache.binance_time_offset_ms = int(data["serverTime"]) - ((t0 + t1) // 2)
            except Exception as e:
                logger.warning(f"Binance time sync skipped: {e}")

        await asyncio.sleep(0.3)

        if not cache.bybit_guard.is_paused():
            try:
                t0 = int(time.time() * 1000)
                async with session.get("https://api.bybit.com/v5/market/time", timeout=aiohttp.ClientTimeout(total=6)) as resp:
                    cache.bybit_guard.register_http_status(resp.status, resp.headers.get("Retry-After", ""))
                    if resp.status == 200:
                        data = await resp.json()
                        t1 = int(time.time() * 1000)
                        server_ms = int(data["result"]["timeSecond"]) * 1000
                        cache.bybit_time_offset_ms = server_ms - ((t0 + t1) // 2)
            except Exception as e:
                logger.warning(f"Bybit time sync skipped: {e}")


async def run_binance_ws(cache: MarketCache):
    guard = cache.binance_guard
    while True:
        try:
            async with websockets.connect(BINANCE_WS_URL, ping_interval=20, ping_timeout=20) as ws:
                guard.mark_ws_connected()
                logger.info("Binance markPrice WS connected.")
                async for raw in ws:
                    guard.last_ws_msg_ts = time.time()
                    items = json.loads(raw)
                    for item in items:
                        sym = item.get("s", "")
                        if not sym.endswith("USDT"):
                            continue
                        if not cache._is_bn_tradable(sym):
                            continue
                        cache.binance[sym] = {
                            "mark_price": float(item.get("p", 0) or 0),
                            "funding_rate_pct": float(item.get("r", 0) or 0) * 100.0,
                            "next_funding_ms": int(item.get("T", 0) or 0),
                        }
        except Exception as e:
            guard.mark_ws_disconnected(str(e))
            wait = guard.next_backoff()
            logger.warning(f"Binance WS disconnected ({e}). Retry in {wait:.1f}s (old coins preserved)")
            await asyncio.sleep(wait)


async def run_bybit_ws(cache: MarketCache):
    guard = cache.bybit_guard
    while True:
        symbols = sorted(cache.bybit_tradable) if cache.bybit_tradable else ["BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "DOGEUSDT"]
        args = [f"tickers.{s}" for s in symbols]
        try:
            async with websockets.connect(BYBIT_WS_URL, ping_interval=20, ping_timeout=20) as ws:
                guard.mark_ws_connected()
                for i in range(0, len(args), 100):
                    await ws.send(json.dumps({"op": "subscribe", "args": args[i:i + 100]}))
                    await asyncio.sleep(0.2)
                logger.info(f"Bybit linear WS connected ({len(symbols)} tradable symbols).")

                async for raw in ws:
                    guard.last_ws_msg_ts = time.time()
                    msg = json.loads(raw)
                    data = msg.get("data")
                    if not isinstance(data, dict):
                        continue
                    sym = data.get("symbol")
                    if not sym or not cache._is_by_tradable(sym):
                        continue
                    prev = cache.bybit.get(sym, {})
                    mark_p = float(data["markPrice"]) if "markPrice" in data and data["markPrice"] != "" else prev.get("mark_price", 0.0)
                    fund_r = float(data["fundingRate"]) * 100.0 if "fundingRate" in data and data["fundingRate"] != "" else prev.get("funding_rate_pct", 0.0)
                    next_ms = int(data["nextFundingTime"]) if "nextFundingTime" in data and data["nextFundingTime"] != "" else prev.get("next_funding_ms", 0)
                    cache.bybit[sym] = {
                        "mark_price": mark_p,
                        "funding_rate_pct": fund_r,
                        "next_funding_ms": next_ms,
                    }
        except Exception as e:
            guard.mark_ws_disconnected(str(e))
            wait = guard.next_backoff()
            logger.warning(f"Bybit WS disconnected ({e}). Retry in {wait:.1f}s (old coins preserved)")
            await asyncio.sleep(wait)
