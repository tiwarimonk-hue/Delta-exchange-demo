import asyncio
import json
import threading
import time
from datetime import datetime, timezone, timedelta
import requests
import websockets

BYBIT_TIME_URL = "https://api.bybit.com/v5/market/time"
BYBIT_TICKERS_URL = "https://api.bybit.com/v5/market/tickers?category=linear"
BYBIT_WS_URL = "wss://stream.bybit.com/v5/public/linear"
IST = timezone(timedelta(hours=5, minutes=30))
STARTING_BALANCE = 20000.0
TAKER_FEE_RATE = 0.00055  # 0.055% per leg (Bybit Futures taker fee)


class BybitMsScalperBot:
    def __init__(self, firebase_url: str = ""):
        self.firebase_url = firebase_url.rstrip("/") if firebase_url else ""
        self.lock = threading.Lock()
        self.running = False
        self.thread = None

        # Live RAM cache fed by WebSocket & REST
        self.prices = {}          # symbol -> float
        self.price_ts = {}        # symbol -> bybit ms timestamp
        self.all_symbols = []
        self.top_volatile = []    # top 10 by 24h abs price change %
        self.clock_offset_ms = 0  # bybit_time - local_time
        self.ws_connected = False
        self.last_clock_sync = 0.0
        self.last_tickers_fetch = 0.0
        self.active_ws_symbol = None

        self.state = {
            "bot_running": False,
            "countdown_left": 0,
            "db_synced": False,
            "starting_balance": STARTING_BALANCE,
            "wallet_balance": STARTING_BALANCE,
            "total_realized_pnl": 0.0,
            "total_gross_pnl": 0.0,
            "total_fees": 0.0,
            "total_trades": 0,
            "wins": 0,
            "losses": 0,
            "settings": {
                "symbol": "BTCUSDT",
                "direction": "LONG",      # LONG or SHORT
                "margin_usd": 10.0,
                "leverage": 10.0,
                "interval_sec": 5,        # 5, 10, 15 or custom
                "start_delay_sec": 30,
                "entry_ms": 5,            # Enter at +5ms
                "exit_ms": 800,           # Exit at +800ms
            },
            "active_trade": None,
            "history": [],
        }

        self.load_from_firebase()

    def _bybit_now_ms(self) -> int:
        return int(time.time() * 1000) + int(self.clock_offset_ms)

    def _fmt_ist_ms(self, epoch_ms: int) -> str:
        dt = datetime.fromtimestamp(epoch_ms / 1000.0, tz=IST)
        return dt.strftime("%H:%M:%S.") + f"{int(epoch_ms % 1000):03d}"

    def _sync_clock(self):
        try:
            t0 = time.time() * 1000
            res = requests.get(BYBIT_TIME_URL, timeout=5)
            t1 = time.time() * 1000
            if res.status_code == 200:
                data = res.json().get("result", {})
                # timeNano or timeSecond
                if "timeNano" in data:
                    server_ms = int(data["timeNano"]) / 1_000_000.0
                else:
                    server_ms = float(data.get("timeSecond", 0)) * 1000.0
                rtt = t1 - t0
                local_mid = t0 + (rtt / 2.0)
                self.clock_offset_ms = round(server_ms - local_mid, 1)
                self.last_clock_sync = time.time()
        except Exception as e:
            print(f"[Bybit Clock Sync Error] {e}")

    def _fetch_tickers_rest(self):
        try:
            res = requests.get(BYBIT_TICKERS_URL, timeout=8)
            if res.status_code != 200:
                return
            items = res.json().get("result", {}).get("list", [])
            usdt_items = []
            syms = []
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
                        # Filter decent liquidity so volatile coins are tradable
                        if turnover > 5_000_000:
                            usdt_items.append({
                                "symbol": sym,
                                "price": last_p,
                                "change_24h_pct": round(pct_24h, 2),
                                "abs_change": abs(pct_24h),
                                "turnover_24h": round(turnover / 1_000_000, 1),
                            })
                except Exception:
                    continue

            usdt_items.sort(key=lambda x: x["abs_change"], reverse=True)
            with self.lock:
                self.all_symbols = sorted(syms)
                self.top_volatile = usdt_items[:10]
            self.last_tickers_fetch = time.time()
        except Exception as e:
            print(f"[Bybit Ticker Fetch Error] {e}")

    def save_to_firebase(self):
        if not self.firebase_url:
            self.state["db_synced"] = False
            return
        try:
            url = f"{self.firebase_url}/bybit_scalper.json"
            res = requests.put(url, json=self.state, timeout=5)
            self.state["db_synced"] = (res.status_code == 200)
        except Exception:
            self.state["db_synced"] = False

    def load_from_firebase(self):
        if not self.firebase_url:
            return
        try:
            url = f"{self.firebase_url}/bybit_scalper.json"
            res = requests.get(url, timeout=5)
            if res.status_code == 200 and res.json():
                saved = res.json()
                with self.lock:
                    for k in [
                        "starting_balance", "wallet_balance", "total_realized_pnl",
                        "total_gross_pnl", "total_fees", "total_trades",
                        "wins", "losses", "settings", "history"
                    ]:
                        if k in saved:
                            self.state[k] = saved[k]
                    # Always start paused on cold boot for safety
                    self.state["bot_running"] = False
                    self.state["countdown_left"] = 0
                    self.state["active_trade"] = None
                self.state["db_synced"] = True
        except Exception:
            self.state["db_synced"] = False

    async def _ws_loop(self):
        while self.running:
            with self.lock:
                sym = self.state["settings"]["symbol"]
            self.active_ws_symbol = sym
            try:
                async with websockets.connect(BYBIT_WS_URL, ping_interval=20, ping_timeout=10) as ws:
                    self.ws_connected = True
                    sub_msg = {"op": "subscribe", "args": [f"tickers.{sym}"]}
                    await ws.send(json.dumps(sub_msg))

                    while self.running:
                        with self.lock:
                            desired_sym = self.state["settings"]["symbol"]
                        if desired_sym != sym:
                            # Resubscribe immediately when user changes coin
                            unsub = {"op": "unsubscribe", "args": [f"tickers.{sym}"]}
                            await ws.send(json.dumps(unsub))
                            sym = desired_sym
                            self.active_ws_symbol = sym
                            sub = {"op": "subscribe", "args": [f"tickers.{sym}"]}
                            await ws.send(json.dumps(sub))

                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=1.0)
                            msg = json.loads(raw)
                            data = msg.get("data")
                            if isinstance(data, dict) and data.get("symbol") == sym:
                                p_str = data.get("lastPrice") or data.get("markPrice")
                                if p_str:
                                    self.prices[sym] = float(p_str)
                                    self.price_ts[sym] = int(msg.get("ts") or self._bybit_now_ms())
                        except asyncio.TimeoutError:
                            continue
            except Exception as e:
                self.ws_connected = False
                print(f"[Bybit WS Reconnect] {e}")
                await asyncio.sleep(2)

    async def _trade_loop(self):
        # Initial sync
        self._sync_clock()
        self._fetch_tickers_rest()

        last_executed_bucket = -1
        start_target_ms = 0

        while self.running:
            now_sec = time.time()
            if now_sec - self.last_clock_sync > 60:
                await asyncio.to_thread(self._sync_clock)
            if now_sec - self.last_tickers_fetch > 15:
                await asyncio.to_thread(self._fetch_tickers_rest)

            with self.lock:
                is_run = self.state["bot_running"]
                s = dict(self.state["settings"])

            if not is_run:
                start_target_ms = 0
                last_executed_bucket = -1
                with self.lock:
                    self.state["countdown_left"] = 0
                await asyncio.sleep(0.1)
                continue

            now_ms = self._bybit_now_ms()

            # 30-second initial warm-up countdown
            if start_target_ms == 0:
                delay_ms = int(max(0, s.get("start_delay_sec", 30)) * 1000)
                start_target_ms = now_ms + delay_ms

            if now_ms < start_target_ms:
                rem = int((start_target_ms - now_ms + 999) / 1000)
                with self.lock:
                    self.state["countdown_left"] = rem
                await asyncio.sleep(0.1)
                continue
            else:
                with self.lock:
                    self.state["countdown_left"] = 0

            interval_sec = max(2, int(s.get("interval_sec", 5)))
            interval_ms = interval_sec * 1000
            entry_ms = int(s.get("entry_ms", 5))
            exit_ms = int(s.get("exit_ms", 800))

            current_bucket = now_ms // interval_ms
            bucket_start_ms = current_bucket * interval_ms
            target_entry_ms = bucket_start_ms + entry_ms
            target_exit_ms = bucket_start_ms + exit_ms

            if current_bucket != last_executed_bucket and now_ms <= target_entry_ms + 120:
                # Sleep accurately until target_entry_ms
                wait_s = (target_entry_ms - self._bybit_now_ms()) / 1000.0
                if wait_s > 0:
                    await asyncio.sleep(wait_s)

                # Execute Entry
                sym = s["symbol"]
                direction = s["direction"]
                margin = float(s["margin_usd"])
                lev = float(s["leverage"])
                notional = margin * lev
                entry_price = self.prices.get(sym, 0.0)
                actual_entry_ms = self._bybit_now_ms()

                if entry_price > 0:
                    qty = notional / entry_price
                    entry_fee = notional * TAKER_FEE_RATE
                    trade = {
                        "symbol": sym,
                        "direction": direction,
                        "margin": margin,
                        "leverage": lev,
                        "notional": round(notional, 2),
                        "qty": qty,
                        "entry_price": entry_price,
                        "entry_ms": actual_entry_ms,
                        "entry_time": self._fmt_ist_ms(actual_entry_ms),
                        "entry_offset_ms": actual_entry_ms - bucket_start_ms,
                        "target_exit_ms": target_exit_ms,
                    }
                    with self.lock:
                        self.state["active_trade"] = trade

                    # Sleep accurately until target_exit_ms (800ms)
                    exit_wait_s = (target_exit_ms - self._bybit_now_ms()) / 1000.0
                    if exit_wait_s > 0:
                        await asyncio.sleep(exit_wait_s)

                    # Execute Exit
                    exit_price = self.prices.get(sym, entry_price)
                    actual_exit_ms = self._bybit_now_ms()
                    exit_notional = qty * exit_price
                    exit_fee = exit_notional * TAKER_FEE_RATE
                    total_fee = entry_fee + exit_fee

                    if direction == "LONG":
                        gross_pnl = (exit_price - entry_price) * qty
                    else:
                        gross_pnl = (entry_price - exit_price) * qty

                    net_pnl = gross_pnl - total_fee
                    hold_ms = actual_exit_ms - actual_entry_ms

                    record = {
                        "symbol": sym,
                        "direction": direction,
                        "entry_time": self._fmt_ist_ms(actual_entry_ms),
                        "exit_time": self._fmt_ist_ms(actual_exit_ms),
                        "entry_offset": f"+{actual_entry_ms - bucket_start_ms}ms",
                        "exit_offset": f"+{actual_exit_ms - bucket_start_ms}ms",
                        "hold_ms": hold_ms,
                        "entry_price": round(entry_price, 6),
                        "exit_price": round(exit_price, 6),
                        "notional": round(notional, 2),
                        "gross_pnl": round(gross_pnl, 5),
                        "fees": round(total_fee, 5),
                        "net_pnl": round(net_pnl, 5),
                    }

                    with self.lock:
                        self.state["active_trade"] = None
                        self.state["total_trades"] += 1
                        self.state["total_gross_pnl"] = round(self.state["total_gross_pnl"] + gross_pnl, 5)
                        self.state["total_fees"] = round(self.state["total_fees"] + total_fee, 5)
                        self.state["total_realized_pnl"] = round(self.state["total_realized_pnl"] + net_pnl, 5)
                        self.state["wallet_balance"] = round(
                            self.state["starting_balance"] + self.state["total_realized_pnl"], 4
                        )
                        if net_pnl >= 0:
                            self.state["wins"] += 1
                        else:
                            self.state["losses"] += 1
                        self.state["history"].insert(0, record)
                        self.state["history"] = self.state["history"][:100]

                    # Save asynchronously so next candle isn't blocked
                    threading.Thread(target=self.save_to_firebase, daemon=True).start()

                last_executed_bucket = current_bucket
            else:
                await asyncio.sleep(0.01)

    def _run_async(self):
        async def runner():
            await asyncio.gather(self._ws_loop(), self._trade_loop())
        asyncio.run(runner())

    def start_background(self):
        if not self.running:
            self.running = True
            self.thread = threading.Thread(target=self._run_async, daemon=True)
            self.thread.start()

    def get_dashboard_data(self):
        with self.lock:
            now_ms = self._bybit_now_ms()
            sym = self.state["settings"]["symbol"]
            live_price = self.prices.get(sym, 0.0)
            return {
                **self.state,
                "live": {
                    "server_time_ist": self._fmt_ist_ms(now_ms),
                    "clock_offset_ms": self.clock_offset_ms,
                    "ws_connected": self.ws_connected,
                    "selected_symbol": sym,
                    "selected_price": live_price,
                    "top_volatile": self.top_volatile,
                    "all_symbols": self.all_symbols,
                },
            }

    def set_running(self, status: bool):
        with self.lock:
            self.state["bot_running"] = status
            if not status:
                self.state["countdown_left"] = 0
                self.state["active_trade"] = None
        threading.Thread(target=self.save_to_firebase, daemon=True).start()

    def update_settings(self, new_settings: dict):
        with self.lock:
            for k in ["symbol", "direction"]:
                if k in new_settings and new_settings[k]:
                    self.state["settings"][k] = str(new_settings[k]).upper()
            for k in ["margin_usd", "leverage", "interval_sec", "start_delay_sec", "entry_ms", "exit_ms"]:
                if k in new_settings and new_settings[k] is not None:
                    self.state["settings"][k] = float(new_settings[k])
        threading.Thread(target=self.save_to_firebase, daemon=True).start()

    def reset_demo(self):
        with self.lock:
            self.state["bot_running"] = False
            self.state["countdown_left"] = 0
            self.state["active_trade"] = None
            self.state["starting_balance"] = STARTING_BALANCE
            self.state["wallet_balance"] = STARTING_BALANCE
            self.state["total_realized_pnl"] = 0.0
            self.state["total_gross_pnl"] = 0.0
            self.state["total_fees"] = 0.0
            self.state["total_trades"] = 0
            self.state["wins"] = 0
            self.state["losses"] = 0
            self.state["history"] = []
        threading.Thread(target=self.save_to_firebase, daemon=True).start()
