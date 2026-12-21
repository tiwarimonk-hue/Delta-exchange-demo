import asyncio
import json
import threading
import time
from datetime import datetime, timezone, timedelta
import requests

BYBIT_TICKERS_URL = "https://api.bybit.com/v5/market/tickers?category=linear"
BYBIT_KLINE_URL = "https://api.bybit.com/v5/market/kline"
IST = timezone(timedelta(hours=5, minutes=30))
STARTING_BALANCE = 20000.0
TAKER_FEE_RATE = 0.00055  # ~0.055% per leg (Bybit USDT Perpetual)
MAX_COINS = 5

COIN_COLORS = ["#58a6ff", "#3fb950", "#d29922", "#bc8cff", "#ff7b72"]


def _ema(values, period):
    if not values or len(values) < period:
        return values[-1] if values else 0.0
    k = 2.0 / (period + 1)
    ema_val = sum(values[:period]) / period
    for v in values[period:]:
        ema_val = v * k + ema_val * (1 - k)
    return ema_val


def _rsi(closes, period=14):
    if len(closes) < period + 1:
        return 50.0
    gains, losses = [], []
    for i in range(1, len(closes)):
        diff = closes[i] - closes[i - 1]
        gains.append(max(diff, 0.0))
        losses.append(max(-diff, 0.0))
    avg_gain = sum(gains[-period:]) / period
    avg_loss = sum(losses[-period:]) / period
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return round(100.0 - (100.0 / (1.0 + rs)), 2)


def _atr(highs, lows, closes, period=14):
    if len(closes) < period + 1:
        return (highs[-1] - lows[-1]) if highs and lows else 0.0
    trs = []
    for i in range(1, len(closes)):
        tr = max(
            highs[i] - lows[i],
            abs(highs[i] - closes[i - 1]),
            abs(lows[i] - closes[i - 1]),
        )
        trs.append(tr)
    return sum(trs[-period:]) / period


def _bollinger(closes, period=20, mult=2.0):
    if len(closes) < period:
        p = closes[-1] if closes else 0.0
        return p, p, p
    window = closes[-period:]
    mid = sum(window) / period
    var = sum((x - mid) ** 2 for x in window) / period
    std = var ** 0.5
    return mid - mult * std, mid, mid + mult * std


class BybitSRBot:
    def __init__(self, firebase_url: str = ""):
        self.firebase_url = firebase_url.rstrip("/") if firebase_url else ""
        self.lock = threading.Lock()
        self.running = False
        self.thread = None

        self.prices = {}
        self.all_symbols = []
        self.top_volatile = []
        self.sr_cache = {}       # symbol -> indicator dict
        self.last_tickers_fetch = 0.0
        self.last_sr_fetch = {}  # symbol -> timestamp

        self.state = {
            "bot_running": False,
            "db_synced": False,
            "last_update": "Never",
            "starting_balance": STARTING_BALANCE,
            "realized_pnl": 0.0,
            "total_fees": 0.0,
            "total_trades": 0,
            "wins": 0,
            "losses": 0,
            "settings": {
                "lot_margin_usd": 10.0,
                "leverage": 1.0,
                "max_lots_per_coin": 5,
                "min_drop_step_pct": 0.8,  # Next lot needs price below last lot + support
                "check_interval_sec": 6,
            },
            # Each item: {"symbol": "BTCUSDT", "color": "#58a6ff"}
            "selected_coins": [
                {"symbol": "BTCUSDT", "color": COIN_COLORS[0]}
            ],
            # symbol -> list of open lots (NO averaging)
            "open_lots": {},
            # symbol -> realized pnl for that coin
            "coin_realized_pnl": {},
            "history": [],
        }

        self.load_from_firebase()

    def _now_str(self):
        return datetime.now(IST).strftime("%d %b %I:%M:%S %p IST")

    def save_to_firebase(self):
        if not self.firebase_url:
            self.state["db_synced"] = False
            return
        try:
            url = f"{self.firebase_url}/bybit_sr_bot.json"
            res = requests.put(url, json=self.state, timeout=6)
            self.state["db_synced"] = (res.status_code == 200)
        except Exception:
            self.state["db_synced"] = False

    def load_from_firebase(self):
        if not self.firebase_url:
            return
        try:
            url = f"{self.firebase_url}/bybit_sr_bot.json"
            res = requests.get(url, timeout=6)
            if res.status_code == 200 and res.json():
                saved = res.json()
                with self.lock:
                    for k in [
                        "starting_balance", "realized_pnl", "total_fees",
                        "total_trades", "wins", "losses", "settings",
                        "selected_coins", "open_lots", "coin_realized_pnl",
                        "history", "bot_running"
                    ]:
                        if k in saved and saved[k] is not None:
                            self.state[k] = saved[k]
                self.state["db_synced"] = True
        except Exception:
            self.state["db_synced"] = False

    def _fetch_tickers(self):
        try:
            res = requests.get(BYBIT_TICKERS_URL, timeout=8)
            if res.status_code != 200:
                return
            items = res.json().get("result", {}).get("list", [])
            usdt_items, syms = [], []
            for item in items:
                sym = item.get("symbol", "")
                if not sym.endswith("USDT"):
                    continue
                try:
                    last_p = float(item.get("lastPrice") or 0)
                    pct_24h = float(item.get("price24hPcnt") or 0) * 100.0
                    turnover = float(item.get("turnover24h") or 0)
                    if last_p > 0:
                        self.prices[sym] = last_p
                        syms.append(sym)
                        if turnover > 5_000_000:
                            usdt_items.append({
                                "symbol": sym,
                                "price": last_p,
                                "change_24h_pct": round(pct_24h, 2),
                                "abs_change": abs(pct_24h),
                            })
                except Exception:
                    continue
            usdt_items.sort(key=lambda x: x["abs_change"], reverse=True)
            with self.lock:
                self.all_symbols = sorted(syms)
                self.top_volatile = usdt_items[:10]
            self.last_tickers_fetch = time.time()
        except Exception as e:
            print(f"[Bybit SR Tickers Error] {e}")

    def _fetch_klines(self, symbol: str, interval: str = "60", limit: int = 80):
        """interval: '60'=1h, '120'=2h, '240'=4h"""
        try:
            params = {
                "category": "linear",
                "symbol": symbol,
                "interval": interval,
                "limit": limit,
            }
            res = requests.get(BYBIT_KLINE_URL, params=params, timeout=6)
            if res.status_code != 200:
                return []
            raw = res.json().get("result", {}).get("list", [])
            # Bybit returns newest first -> reverse to oldest first
            raw.reverse()
            candles = []
            for c in raw:
                candles.append({
                    "open": float(c[1]),
                    "high": float(c[2]),
                    "low": float(c[3]),
                    "close": float(c[4]),
                })
            return candles
        except Exception:
            return []

    def _calc_sr_for_symbol(self, symbol: str):
        cur_p = self.prices.get(symbol, 0.0)
        if cur_p <= 0:
            return None

        c1h = self._fetch_klines(symbol, "60", 60)
        c2h = self._fetch_klines(symbol, "120", 48)
        c4h = self._fetch_klines(symbol, "240", 36)
        if not c1h:
            return None

        supports = []
        resistances = []

        for candles in [c1h, c2h, c4h]:
            if len(candles) < 10:
                continue
            highs = [x["high"] for x in candles]
            lows = [x["low"] for x in candles]
            closes = [x["close"] for x in candles]

            # Classic Pivot Points from previous candle
            ph, pl, pc = highs[-2], lows[-2], closes[-2]
            pivot = (ph + pl + pc) / 3.0
            s1 = (2 * pivot) - ph
            r1 = (2 * pivot) - pl
            s2 = pivot - (ph - pl)
            r2 = pivot + (ph - pl)

            # Swing Low / High of recent window
            swing_low = min(lows[-12:])
            swing_high = max(highs[-12:])

            # Bollinger Bands
            bb_low, bb_mid, bb_high = _bollinger(closes, 20, 2.0)

            # EMA 20 / 50
            ema20 = _ema(closes, 20)
            ema50 = _ema(closes, min(50, len(closes)))

            for lvl in [s1, s2, swing_low, bb_low, ema20, ema50]:
                if 0 < lvl <= cur_p * 1.002:
                    supports.append(lvl)
            for lvl in [r1, r2, swing_high, bb_high, bb_mid, ema20, ema50]:
                if lvl >= cur_p * 1.004:
                    resistances.append(lvl)

        highs_1h = [x["high"] for x in c1h]
        lows_1h = [x["low"] for x in c1h]
        closes_1h = [x["close"] for x in c1h]
        rsi_1h = _rsi(closes_1h, 14)
        atr_1h = _atr(highs_1h, lows_1h, closes_1h, 14)

        # Fallback using ATR if needed
        if supports:
            supports.sort(reverse=True)  # Nearest support below current price
            nearest_support = supports[0]
            # Next lower support level for multi-lot entry
            lower_supports = [s for s in supports if s < nearest_support * 0.992]
            next_support = lower_supports[0] if lower_supports else max(0.0, nearest_support - atr_1h)
        else:
            nearest_support = max(0.0, cur_p - atr_1h * 0.8)
            next_support = max(0.0, cur_p - atr_1h * 1.6)

        if resistances:
            resistances.sort()  # Nearest resistance above current price
            nearest_resistance = resistances[0]
            # Ensure target gives reasonable reward above support/entry
            if nearest_resistance < cur_p * 1.008:
                far_res = [r for r in resistances if r >= cur_p * 1.008]
                nearest_resistance = far_res[0] if far_res else (cur_p + atr_1h * 1.2)
        else:
            nearest_resistance = cur_p + atr_1h * 1.2

        data = {
            "support": round(nearest_support, 6),
            "next_support": round(next_support, 6),
            "resistance": round(nearest_resistance, 6),
            "rsi_1h": rsi_1h,
            "atr_1h": round(atr_1h, 6),
            "updated_at": self._now_str(),
        }
        self.sr_cache[symbol] = data
        self.last_sr_fetch[symbol] = time.time()
        return data

    def _log_history(self, symbol, action, lot_id, entry_p, exit_p, target_p, reason, net_pnl):
        self.state["history"].insert(0, {
            "time": self._now_str(),
            "symbol": symbol,
            "action": action,
            "lot_id": lot_id,
            "entry": round(entry_p, 6) if entry_p else "-",
            "exit": round(exit_p, 6) if exit_p else "-",
            "target": round(target_p, 6) if target_p else "-",
            "reason": reason,
            "pnl": round(net_pnl, 5) if net_pnl is not None else "-",
        })
        self.state["history"] = self.state["history"][:100]

    def _open_lot_locked(self, symbol: str, cur_p: float, target_res: float, support_used: float, reason: str):
        s = self.state["settings"]
        margin = float(s.get("lot_margin_usd", 10.0))
        lev = float(s.get("leverage", 1.0))
        notional = margin * lev
        qty = notional / cur_p
        entry_fee = notional * TAKER_FEE_RATE

        # Ensure resistance target is strictly above entry price
        if target_res <= cur_p * 1.005:
            sr = self.sr_cache.get(symbol, {})
            atr = sr.get("atr_1h", cur_p * 0.015)
            target_res = cur_p + max(atr * 1.1, cur_p * 0.012)

        est_gross = (target_res - cur_p) * qty
        est_exit_fee = (target_res * qty) * TAKER_FEE_RATE
        est_profit = est_gross - entry_fee - est_exit_fee

        lots = self.state["open_lots"].setdefault(symbol, [])
        lot_num = len(lots) + 1
        lot = {
            "id": f"L{lot_num}-{int(time.time()) % 10000}",
            "symbol": symbol,
            "entry_price": round(cur_p, 6),
            "target_price": round(target_res, 6),
            "support_ref": round(support_used, 6),
            "margin": margin,
            "leverage": lev,
            "notional": round(notional, 2),
            "qty": qty,
            "entry_fee": round(entry_fee, 5),
            "est_profit": round(est_profit, 5),
            "opened_at": self._now_str(),
        }
        lots.append(lot)
        self.state["total_fees"] = round(self.state["total_fees"] + entry_fee, 5)
        self._log_history(symbol, "BUY LOT", lot["id"], cur_p, None, target_res, reason, None)

    def _close_lot_locked(self, symbol: str, lot_index: int, exit_p: float, reason: str):
        lots = self.state["open_lots"].get(symbol, [])
        if lot_index < 0 or lot_index >= len(lots):
            return
        lot = lots.pop(lot_index)
        qty = lot["qty"]
        entry_p = lot["entry_price"]
        gross_pnl = (exit_p - entry_p) * qty
        exit_fee = (exit_p * qty) * TAKER_FEE_RATE
        net_pnl = gross_pnl - exit_fee - lot.get("entry_fee", 0.0)

        self.state["total_fees"] = round(self.state["total_fees"] + exit_fee, 5)
        self.state["realized_pnl"] = round(self.state["realized_pnl"] + net_pnl, 5)
        self.state["coin_realized_pnl"][symbol] = round(
            self.state["coin_realized_pnl"].get(symbol, 0.0) + net_pnl, 5
        )
        self.state["total_trades"] += 1
        if net_pnl >= 0:
            self.state["wins"] += 1
        else:
            self.state["losses"] += 1

        self._log_history(symbol, "SELL LOT", lot["id"], entry_p, exit_p, lot["target_price"], reason, net_pnl)

    def step(self):
        now = time.time()
        if now - self.last_tickers_fetch > 10 or not self.prices:
            self._fetch_tickers()

        with self.lock:
            coins = [c["symbol"] for c in self.state["selected_coins"]]
            is_run = self.state["bot_running"]
            s = dict(self.state["settings"])

        for sym in coins:
            if now - self.last_sr_fetch.get(sym, 0) > 60 or sym not in self.sr_cache:
                self._calc_sr_for_symbol(sym)

        changed = False
        with self.lock:
            self.state["last_update"] = self._now_str()
            if not is_run:
                return

            max_lots = int(s.get("max_lots_per_coin", 5))
            min_drop_pct = float(s.get("min_drop_step_pct", 0.8))

            for sym in coins:
                cur_p = self.prices.get(sym, 0.0)
                sr = self.sr_cache.get(sym)
                if cur_p <= 0 or not sr:
                    continue

                lots = self.state["open_lots"].setdefault(sym, [])

                # 1. Check independent exit for EACH lot (No averaging)
                for idx in range(len(lots) - 1, -1, -1):
                    lot = lots[idx]
                    if cur_p >= lot["target_price"]:
                        self._close_lot_locked(sym, idx, cur_p, "Resistance Hit (TP)")
                        changed = True

                # 2. Check entry if under max lots
                if len(lots) < max_lots:
                    if len(lots) == 0:
                        # First lot: buy when price is near/at calculated support (within 0.6% buffer)
                        if cur_p <= sr["support"] * 1.006:
                            self._open_lot_locked(
                                sym, cur_p, sr["resistance"], sr["support"],
                                f"Support Entry (1h/2h/4h, RSI {sr['rsi_1h']})"
                            )
                            changed = True
                    else:
                        # Subsequent lot: do NOT close previous lot; buy at lower support
                        lowest_entry = min(l["entry_price"] for l in lots)
                        drop_ok = cur_p <= lowest_entry * (1.0 - min_drop_pct / 100.0)
                        at_lower_sup = cur_p <= sr["next_support"] * 1.005 or cur_p <= sr["support"] * 1.002
                        if drop_ok and at_lower_sup:
                            self._open_lot_locked(
                                sym, cur_p, sr["resistance"], sr["next_support"],
                                f"Lower Support Lot #{len(lots) + 1}"
                            )
                            changed = True

        if changed:
            self.save_to_firebase()

    def _loop(self):
        while self.running:
            try:
                self.step()
            except Exception as e:
                print(f"[Bybit SR Loop Error] {e}")
            with self.lock:
                wait_s = max(3, int(self.state["settings"].get("check_interval_sec", 6)))
            time.sleep(wait_s)

    def start_background(self):
        if not self.running:
            self.running = True
            self.thread = threading.Thread(target=self._loop, daemon=True)
            self.thread.start()

    def add_coin(self, symbol: str):
        sym = symbol.strip().upper()
        if not sym.endswith("USDT"):
            return False, "Only USDT Perpetual symbols supported."
        with self.lock:
            existing = [c["symbol"] for c in self.state["selected_coins"]]
            if sym in existing:
                return False, f"{sym} already added."
            if len(existing) >= MAX_COINS:
                return False, f"Maximum {MAX_COINS} coins allowed at a time."
            used_colors = {c["color"] for c in self.state["selected_coins"]}
            color = next((col for col in COIN_COLORS if col not in used_colors), COIN_COLORS[len(existing) % len(COIN_COLORS)])
            self.state["selected_coins"].append({"symbol": sym, "color": color})
            self.state["open_lots"].setdefault(sym, [])
            self.save_to_firebase()
        threading.Thread(target=self._calc_sr_for_symbol, args=(sym,), daemon=True).start()
        return True, "Added"

    def remove_coin(self, symbol: str):
        sym = symbol.strip().upper()
        with self.lock:
            # Close any open lots for this coin before removing
            cur_p = self.prices.get(sym, 0.0)
            lots = self.state["open_lots"].get(sym, [])
            for idx in range(len(lots) - 1, -1, -1):
                exit_p = cur_p if cur_p > 0 else lots[idx]["entry_price"]
                self._close_lot_locked(sym, idx, exit_p, "Coin Removed")
            self.state["selected_coins"] = [c for c in self.state["selected_coins"] if c["symbol"] != sym]
            self.save_to_firebase()
        return True

    def manual_buy_lot(self, symbol: str):
        sym = symbol.strip().upper()
        cur_p = self.prices.get(sym, 0.0)
        if cur_p <= 0:
            return False
        if sym not in self.sr_cache:
            self._calc_sr_for_symbol(sym)
        sr = self.sr_cache.get(sym, {"support": cur_p, "resistance": cur_p * 1.02})
        with self.lock:
            max_lots = int(self.state["settings"].get("max_lots_per_coin", 5))
            if len(self.state["open_lots"].get(sym, [])) >= max_lots:
                return False
            self._open_lot_locked(sym, cur_p, sr["resistance"], sr["support"], "Manual Support Buy")
            self.save_to_firebase()
        return True

    def manual_close_lot(self, symbol: str, lot_id: str):
        sym = symbol.strip().upper()
        cur_p = self.prices.get(sym, 0.0)
        with self.lock:
            lots = self.state["open_lots"].get(sym, [])
            for i, l in enumerate(lots):
                if l["id"] == lot_id:
                    self._close_lot_locked(sym, i, cur_p if cur_p > 0 else l["entry_price"], "Manual Close Lot")
                    self.save_to_firebase()
                    return True
        return False

    def set_running(self, status: bool):
        with self.lock:
            self.state["bot_running"] = status
            self.save_to_firebase()

    def update_settings(self, new_settings: dict):
        with self.lock:
            for k in ["lot_margin_usd", "leverage", "max_lots_per_coin", "min_drop_step_pct", "check_interval_sec"]:
                if k in new_settings and new_settings[k] is not None:
                    self.state["settings"][k] = float(new_settings[k])
            self.save_to_firebase()

    def reset_demo(self):
        with self.lock:
            self.state["bot_running"] = False
            self.state["starting_balance"] = STARTING_BALANCE
            self.state["realized_pnl"] = 0.0
            self.state["total_fees"] = 0.0
            self.state["total_trades"] = 0
            self.state["wins"] = 0
            self.state["losses"] = 0
            self.state["open_lots"] = {c["symbol"]: [] for c in self.state["selected_coins"]}
            self.state["coin_realized_pnl"] = {}
            self.state["history"] = []
            self.save_to_firebase()

    def get_dashboard_data(self):
        with self.lock:
            start_bal = float(self.state.get("starting_balance", STARTING_BALANCE))
            realized = float(self.state.get("realized_pnl", 0.0))
            total_unrealized = 0.0
            total_locked = 0.0
            coin_cards = []

            for c in self.state["selected_coins"]:
                sym = c["symbol"]
                cur_p = self.prices.get(sym, 0.0)
                sr = self.sr_cache.get(sym, {})
                lots_view = []
                coin_unr = 0.0
                coin_locked = 0.0

                for l in self.state["open_lots"].get(sym, []):
                    u_pnl = (cur_p - l["entry_price"]) * l["qty"] if cur_p > 0 else 0.0
                    coin_unr += u_pnl
                    coin_locked += l["margin"]
                    lots_view.append({
                        **l,
                        "live_price": round(cur_p, 6),
                        "unrealized_pnl": round(u_pnl, 5),
                        "distance_to_tp_pct": round(((l["target_price"] - cur_p) / cur_p) * 100.0, 2) if cur_p > 0 else 0.0,
                    })

                total_unrealized += coin_unr
                total_locked += coin_locked
                c_real = float(self.state["coin_realized_pnl"].get(sym, 0.0))

                coin_cards.append({
                    "symbol": sym,
                    "color": c["color"],
                    "live_price": round(cur_p, 6),
                    "sr": sr,
                    "lots": lots_view,
                    "coin_unrealized_pnl": round(coin_unr, 5),
                    "coin_realized_pnl": round(c_real, 5),
                    "coin_total_pnl": round(c_real + coin_unr, 5),
                    "coin_locked": round(coin_locked, 2),
                })

            current_balance = start_bal + realized + total_unrealized
            available_balance = max(0.0, current_balance - total_locked)

            return {
                "bot_running": self.state["bot_running"],
                "db_synced": self.state["db_synced"],
                "last_update": self.state["last_update"],
                "starting_balance": start_bal,
                "current_balance": round(current_balance, 4),
                "available_balance": round(available_balance, 2),
                "total_locked": round(total_locked, 2),
                "realized_pnl": round(realized, 5),
                "unrealized_pnl": round(total_unrealized, 5),
                "net_pnl": round(realized + total_unrealized, 5),
                "total_fees": round(self.state["total_fees"], 5),
                "total_trades": self.state["total_trades"],
                "wins": self.state["wins"],
                "losses": self.state["losses"],
                "settings": self.state["settings"],
                "coin_cards": coin_cards,
                "top_volatile": self.top_volatile,
                "all_symbols": self.all_symbols,
                "history": self.state["history"],
            }
