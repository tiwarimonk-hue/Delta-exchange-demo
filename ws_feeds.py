import asyncio
import json
import time
import logging
import aiohttp
import websockets
from config import HYPERLIQUID_INFO_URL, BYBIT_WS_URL, SYMBOL_CACHE_TTL_SEC
from rate_guard import ExchangeRateGuard
from storage import load_symbol_cache, save_symbol_cache

logger = logging.getLogger("ws_feeds")


def next_hour_ms(now_ms: int | None = None) -> int:
    """Hyperliquid पर फंडिंग हर 1 घंटे (:00 UTC) पर सेटल होती है।"""
    if now_ms is None:
        now_ms = int(time.time() * 1000)
    hour_ms = 3600 * 1000
    return ((now_ms // hour_ms) + 1) * hour_ms


class MarketCache:
    def __init__(self):
        self.hyperliquid: dict[str, dict] = {}
        self.bybit: dict[str, dict] = {}
        self.bybit_tradable: set[str] = set()
        self.hl_guard = ExchangeRateGuard("Hyperliquid")
        self.bybit_guard = ExchangeRateGuard("Bybit")
        self.bybit_time_offset_ms = 0

    def _is_by_tradable(self, sym: str) -> bool:
        return (not self.bybit_tradable) or (sym in self.bybit_tradable)

    def get_top_exchange_coins(self, exchange: str, limit: int = 10) -> list[dict]:
        src = self.hyperliquid if exchange == "Hyperliquid" else self.bybit
        rows = []
        now_ms = int(time.time() * 1000)
        for sym, d in src.items():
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
                "oracle_price": d.get("oracle_price", mp),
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

        for sym, hl in self.hyperliquid.items():
            if not self._is_by_tradable(sym):
                continue
            by = self.bybit.get(sym)
            if not by:
                continue
            hl_p = hl.get("mark_price", 0.0)
            hl_oracle = hl.get("oracle_price", hl_p)
            by_p = by.get("mark_price", 0.0)
            if hl_p <= 0 or by_p <= 0:
                continue

            hl_f = hl.get("funding_rate_pct", 0.0)
            by_f = by.get("funding_rate_pct", 0.0)
            hl_next = hl.get("next_funding_ms", next_hour_ms(now_ms))
            by_next = by.get("next_funding_ms", 0)
            price_gap_pct = ((by_p - hl_p) / hl_p) * 100.0

            if by_next > 0 and abs(hl_next - by_next) <= 5000:
                spread = abs(hl_f - by_f)
                if by_f < hl_f:
                    long_ex, short_ex = "Bybit", "Hyperliquid"
                    long_rate, short_rate = by_f, hl_f
                else:
                    long_ex, short_ex = "Hyperliquid", "Bybit"
                    long_rate, short_rate = hl_f, by_f
                target_ms = max(hl_next, by_next)
                same_ts.append({
                    "symbol": sym,
                    "tf_type": "SAME_TS",
                    "target_exchange": "BOTH",
                    "hl_price": hl_p,
                    "hl_oracle": hl_oracle,
                    "bybit_price": by_p,
                    "hl_funding_pct": round(hl_f, 4),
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
            elif by_next > 0:
                if hl_next < by_next:
                    target_ex, target_rate, target_ms = "Hyperliquid", hl_f, hl_next
                    hedge_ex = "Bybit"
                else:
                    target_ex, target_rate, target_ms = "Bybit", by_f, by_next
                    hedge_ex = "Hyperliquid"

                if target_rate < 0:
                    long_ex, short_ex = target_ex, hedge_ex
                else:
                    long_ex, short_ex = hedge_ex, target_ex

                diff_tf.append({
                    "symbol": sym,
                    "tf_type": "DIFF_TF",
                    "target_exchange": target_ex,
                    "hl_price": hl_p,
                    "hl_oracle": hl_oracle,
                    "bybit_price": by_p,
                    "hl_funding_pct": round(hl_f, 4),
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
                    "hl_seconds_left": max(0, (hl_next - now_ms) // 1000),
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


async def load_or_refresh_bybit_symbols(cache: MarketCache):
    cached = await load_symbol_cache()
    now = int(time.time())
    if cached:
        by_list = cached.get("bybit_tradable", [])
        ts = int(cached.get("updated_at", 0))
        if by_list:
            cache.bybit_tradable = set(by_list)
        if by_list and (now - ts) < SYMBOL_CACHE_TTL_SEC:
            logger.info(f"Using cached Bybit tradable symbols ({len(by_list)})")
            return

    if not cache.bybit_guard.is_paused():
        try:
            url = "https://api.bybit.com/v5/market/instruments-info?category=linear&limit=1000"
            async with aiohttp.ClientSession() as session:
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
                            await save_symbol_cache({"updated_at": now, "bybit_tradable": sorted(syms)})
                            logger.info(f"Fetched {len(syms)} Bybit Trading symbols.")
        except Exception as e:
            logger.warning(f"Bybit instruments-info skipped: {e}")


async def sync_bybit_time_once(cache: MarketCache):
    if cache.bybit_guard.is_paused():
        return
    try:
        t0 = int(time.time() * 1000)
        async with aiohttp.ClientSession() as session:
            async with session.get("https://api.bybit.com/v5/market/time", timeout=aiohttp.ClientTimeout(total=6)) as resp:
                cache.bybit_guard.register_http_status(resp.status, resp.headers.get("Retry-After", ""))
                if resp.status == 200:
                    data = await resp.json()
                    t1 = int(time.time() * 1000)
                    server_ms = int(data["result"]["timeSecond"]) * 1000
                    cache.bybit_time_offset_ms = server_ms - ((t0 + t1) // 2)
    except Exception as e:
        logger.warning(f"Bybit time sync skipped: {e}")


async def run_hyperliquid_feed(cache: MarketCache):
    """Smart polling: सामान्य समय में हर 12 सेकंड, सेटलमेंट से आखिरी 15 सेकंड में हर 4 सेकंड।"""
    guard = cache.hl_guard
    async with aiohttp.ClientSession() as session:
        while True:
            if guard.is_paused():
                await asyncio.sleep(5)
                continue
            try:
                async with session.post(
                    HYPERLIQUID_INFO_URL,
                    json={"type": "metaAndAssetCtxs"},
                    timeout=aiohttp.ClientTimeout(total=10),
                ) as resp:
                    guard.register_http_status(resp.status, resp.headers.get("Retry-After", ""))
                    if resp.status == 200:
                        data = await resp.json()
                        if isinstance(data, list) and len(data) == 2:
                            universe = data[0].get("universe", [])
                            ctxs = data[1]
                            t_next = next_hour_ms()
                            for meta, ctx in zip(universe, ctxs):
                                if meta.get("isDelisted"):
                                    continue
                                coin = meta.get("name", "")
                                if not coin:
                                    continue
                                mark_p = float(ctx.get("markPx", 0) or 0)
                                oracle_p = float(ctx.get("oraclePx", mark_p) or mark_p)
                                funding_pct = float(ctx.get("funding", 0) or 0) * 100.0
                                norm_sym = f"{coin}USDT"
                                cache.hyperliquid[norm_sym] = {
                                    "hl_coin": coin,
                                    "mark_price": mark_p,
                                    "oracle_price": oracle_p,
                                    "funding_rate_pct": funding_pct,
                                    "next_funding_ms": t_next,
                                }
                            guard.mark_connected()
                            guard.register_http_success()
                            guard.last_msg_ts = time.time()
                    elif resp.status not in (418, 429):
                        guard.mark_disconnected(f"HTTP {resp.status}")
            except Exception as e:
                guard.mark_disconnected(str(e))
                logger.warning(f"Hyperliquid feed error: {e}")

            # सेटलमेंट (:00 UTC) के करीब होने पर थोड़ा तेज़ अपडेट, बाकी समय शांत
            now_ms = int(time.time() * 1000)
            sec_to_settle = max(0, (next_hour_ms(now_ms) - now_ms) // 1000)
            sleep_sec = 4.0 if sec_to_settle <= 15 else 12.0
            await asyncio.sleep(sleep_sec)


async def run_bybit_ws(cache: MarketCache):
    guard = cache.bybit_guard
    while True:
        symbols = sorted(cache.bybit_tradable) if cache.bybit_tradable else ["BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "DOGEUSDT"]
        args = [f"tickers.{s}" for s in symbols]
        try:
            async with websockets.connect(BYBIT_WS_URL, ping_interval=20, ping_timeout=20) as ws:
                guard.mark_connected()
                for i in range(0, len(args), 100):
                    await ws.send(json.dumps({"op": "subscribe", "args": args[i:i + 100]}))
                    await asyncio.sleep(0.2)
                logger.info(f"Bybit linear WS connected ({len(symbols)} tradable symbols).")

                async for raw in ws:
                    guard.last_msg_ts = time.time()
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
            guard.mark_disconnected(str(e))
            wait = guard.next_backoff()
            logger.warning(f"Bybit WS disconnected ({e}). Retry in {wait:.1f}s")
            await asyncio.sleep(wait)
