import time
import threading
import requests
from datetime import datetime, timezone, timedelta

DELTA_TICKERS_URL = "https://api.india.delta.exchange/v2/tickers"
CONTRACT_SIZE = 0.001  # Delta BTC: 1 contract = 0.001 BTC
IST = timezone(timedelta(hours=5, minutes=30))
STARTING_BALANCE = 20000.0


class DeltaCoveredCallBot:
    def __init__(self, firebase_url: str = ""):
        self.firebase_url = firebase_url.rstrip("/") if firebase_url else ""
        self.lock = threading.Lock()
        self.running = False
        self.thread = None
        self.cached_calls = []

        self.state = {
            "bot_running": False,
            "last_update": "Never",
            "db_synced": False,
            "starting_balance": STARTING_BALANCE,
            "settings": {
                "fut_qty": 5,
                "opt_qty": 5,
                "strike_distance_pct": 1.5,
                "expiry_dte": 3,
                "profit_target_pct": 75.0,
                "custom_fut_entry": 0.0,
                "custom_opt_strike": 0.0,
            },
            "market": {
                "btc_price": 0.0,
                "suggested_strike": 0.0,
                "suggested_symbol": "",
                "suggested_premium": 0.0,
                "suggested_expiry": "",
            },
            "future_pos": None,
            "active_option": None,
            "realized_fut_pnl": 0.0,
            "realized_opt_pnl": 0.0,
            "total_fees": 0.0,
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
            url = f"{self.firebase_url}/delta_covered_call.json"
            res = requests.put(url, json=self.state, timeout=5)
            self.state["db_synced"] = (res.status_code == 200)
        except Exception:
            self.state["db_synced"] = False

    def load_from_firebase(self):
        if not self.firebase_url:
            return
        try:
            url = f"{self.firebase_url}/delta_covered_call.json"
            res = requests.get(url, timeout=5)
            if res.status_code == 200 and res.json():
                saved = res.json()
                with self.lock:
                    for k in [
                        "starting_balance", "settings", "future_pos",
                        "active_option", "realized_fut_pnl", "realized_opt_pnl",
                        "total_fees", "history", "bot_running"
                    ]:
                        if k in saved:
                            self.state[k] = saved[k]
                self.state["db_synced"] = True
        except Exception:
            self.state["db_synced"] = False

    def _estimate_option_fee(self, spot_price: float, premium: float, qty: int) -> float:
        notional = spot_price * qty * CONTRACT_SIZE
        prem_val = premium * qty * CONTRACT_SIZE
        base_fee = min(notional * 0.0003, prem_val * 0.035)
        return round(base_fee * 1.18, 4)

    def _fetch_delta_data(self):
        res = requests.get(DELTA_TICKERS_URL, timeout=8)
        res.raise_for_status()
        return res.json().get("result", [])

    def _get_symbol_dte(self, exp_str: str) -> float:
        try:
            # Delta BTC options expire at 12:00 UTC (5:30 PM IST)
            exp_dt = datetime.strptime(exp_str, "%d%m%y").replace(hour=12, minute=0, tzinfo=timezone.utc)
            now_utc = datetime.now(timezone.utc)
            return (exp_dt - now_utc).total_seconds() / 86400.0
        except Exception:
            return -1.0

    def _parse_market(self, tickers, active_symbol: str = ""):
        btc_price = 0.0
        selectable_calls = []
        active_ticker = None

        for t in tickers:
            sym = t.get("symbol", "")
            if sym == "BTCUSD" or sym == "BTCUSDT":
                mark = float(t.get("mark_price") or t.get("spot_price") or 0)
                if mark > 0:
                    btc_price = mark
            elif sym.startswith("C-BTC-"):
                try:
                    parts = sym.split("-")
                    strike = float(parts[2])
                    exp_str = parts[3]
                    dte = self._get_symbol_dte(exp_str)
                    mark_price = float(t.get("mark_price") or 0)

                    # Always capture active option live price regardless of DTE
                    if active_symbol and sym == active_symbol:
                        active_ticker = {
                            "symbol": sym,
                            "strike": strike,
                            "expiry": exp_str,
                            "dte": dte,
                            "mark_price": mark_price,
                        }

                    # For new entries, keep only options with > 0.5 day (12h) left
                    if dte > 0.5 and mark_price > 0:
                        selectable_calls.append({
                            "symbol": sym,
                            "strike": strike,
                            "expiry": exp_str,
                            "dte": dte,
                            "mark_price": mark_price,
                        })
                except Exception:
                    continue

        return btc_price, selectable_calls, active_ticker

    def _select_call(self, calls, btc_price, dist_pct, target_dte, custom_strike=0.0):
        if not calls or btc_price <= 0:
            return None
        target_strike = custom_strike if custom_strike > 0 else btc_price * (1 + dist_pct / 100.0)
        best_call = min(
            calls,
            key=lambda c: (abs(c["dte"] - target_dte) * 2000) + abs(c["strike"] - target_strike)
        )
        return best_call

    def _refresh_suggested_locked(self):
        btc_price = self.state["market"]["btc_price"]
        if btc_price <= 0 or not self.cached_calls:
            return
        s = self.state["settings"]
        suggested = self._select_call(
            self.cached_calls, btc_price,
            s["strike_distance_pct"], s["expiry_dte"], s["custom_opt_strike"]
        )
        if suggested:
            self.state["market"]["suggested_strike"] = suggested["strike"]
            self.state["market"]["suggested_symbol"] = suggested["symbol"]
            self.state["market"]["suggested_premium"] = round(suggested["mark_price"], 2)
            self.state["market"]["suggested_expiry"] = suggested["expiry"]

    def _log_history(self, action, strike, entry_p, exit_p, reason, pnl):
        entry = {
            "time": self._now_str(),
            "action": action,
            "strike": strike,
            "entry": round(entry_p, 2),
            "exit": round(exit_p, 2) if exit_p is not None else "-",
            "reason": reason,
            "pnl": round(pnl, 4) if pnl is not None else "-",
        }
        self.state["history"].insert(0, entry)
        self.state["history"] = self.state["history"][:60]

    def _open_new_option_locked(self, chosen, opt_qty, spot_price, reason="Auto Entry"):
        fee = self._estimate_option_fee(spot_price, chosen["mark_price"], opt_qty)
        self.state["total_fees"] = round(self.state["total_fees"] + fee, 4)
        self.state["active_option"] = {
            "symbol": chosen["symbol"],
            "strike": chosen["strike"],
            "expiry": chosen["expiry"],
            "entry_price": chosen["mark_price"],
            "current_price": chosen["mark_price"],
            "qty": opt_qty,
            "opened_at": self._now_str(),
        }
        self._log_history("Opened Call", chosen["strike"], chosen["mark_price"], None, reason, None)

    def _close_option_locked(self, spot_price, reason, override_exit_price=None):
        opt = self.state["active_option"]
        if not opt:
            return
        cur_p = opt["current_price"] if override_exit_price is None else override_exit_price
        ent_p = opt["entry_price"]
        gross_pnl = (ent_p - cur_p) * opt["qty"] * CONTRACT_SIZE
        exit_fee = self._estimate_option_fee(spot_price, cur_p, opt["qty"])
        self.state["total_fees"] = round(self.state["total_fees"] + exit_fee, 4)
        self.state["realized_opt_pnl"] = round(self.state["realized_opt_pnl"] + gross_pnl, 4)
        self._log_history("Closed Call", opt["strike"], ent_p, cur_p, reason, gross_pnl)
        self.state["active_option"] = None

    def _close_future_locked(self, spot_price, reason):
        fut = self.state["future_pos"]
        if not fut or spot_price <= 0:
            return
        ent_p = fut["entry_price"]
        gross_pnl = (spot_price - ent_p) * fut["qty"] * CONTRACT_SIZE
        self.state["realized_fut_pnl"] = round(self.state["realized_fut_pnl"] + gross_pnl, 4)
        self._log_history("Closed Future (1x)", "-", ent_p, spot_price, reason, gross_pnl)
        self.state["future_pos"] = None

    def step(self):
        try:
            with self.lock:
                active_sym = self.state["active_option"]["symbol"] if self.state["active_option"] else ""

            tickers = self._fetch_delta_data()
            btc_price, calls, active_ticker = self._parse_market(tickers, active_sym)
            if btc_price <= 0:
                return

            with self.lock:
                self.cached_calls = calls
                s = self.state["settings"]
                self.state["market"]["btc_price"] = round(btc_price, 2)
                self._refresh_suggested_locked()
                self.state["last_update"] = self._now_str()

                # Always update live mark price of active option even if paused
                opt = self.state["active_option"]
                if opt and active_ticker:
                    if active_ticker["mark_price"] >= 0:
                        opt["current_price"] = active_ticker["mark_price"]

                if not self.state["bot_running"]:
                    return

                if self.state["future_pos"] is None:
                    entry_p = s["custom_fut_entry"] if s["custom_fut_entry"] > 0 else btc_price
                    self.state["future_pos"] = {
                        "entry_price": round(entry_p, 2),
                        "qty": int(s["fut_qty"]),
                        "opened_at": self._now_str(),
                    }
                    self._log_history("Opened Future (1x)", "-", entry_p, None, "Initial Entry", None)
                    self.save_to_firebase()

                if self.state["active_option"] is None:
                    chosen = self._select_call(calls, btc_price, s["strike_distance_pct"], s["expiry_dte"], s["custom_opt_strike"])
                    if chosen:
                        self._open_new_option_locked(chosen, int(s["opt_qty"]), btc_price, "Initial Call Short")
                        self.save_to_firebase()
                    return

                opt = self.state["active_option"]
                cur_p = opt["current_price"]
                ent_p = opt["entry_price"]
                if ent_p <= 0:
                    return

                # Condition 0: Option expired or missing from API or <= 30 min left
                opt_dte = self._get_symbol_dte(opt["expiry"])
                if active_ticker is None or opt_dte <= 0.02:
                    intrinsic = max(0.0, btc_price - opt["strike"])
                    exit_p = cur_p if active_ticker is not None else intrinsic
                    reason = "Auto Roll (Near Expiry)" if active_ticker is not None else "Auto Roll (Expired)"
                    self._close_option_locked(btc_price, reason, override_exit_price=exit_p)
                    new_call = self._select_call(calls, btc_price, s["strike_distance_pct"], s["expiry_dte"])
                    if new_call:
                        self._open_new_option_locked(new_call, int(s["opt_qty"]), btc_price, "Auto Re-entry (New Expiry)")
                    self.save_to_firebase()
                    return

                profit_pct = ((ent_p - cur_p) / ent_p) * 100.0
                target_pct = float(s["profit_target_pct"])

                # Condition A: Profit Target hit
                if profit_pct >= target_pct:
                    self._close_option_locked(btc_price, f"{target_pct:.0f}% Profit Booked")
                    new_call = self._select_call(calls, btc_price, s["strike_distance_pct"], s["expiry_dte"])
                    if new_call:
                        self._open_new_option_locked(new_call, int(s["opt_qty"]), btc_price, f"Auto Re-entry ({s['strike_distance_pct']}%)")
                    self.save_to_firebase()

                # Condition B: Spot hit Strike
                elif btc_price >= opt["strike"]:
                    self._close_option_locked(btc_price, "Spot Hit Strike")
                    new_call = self._select_call(calls, btc_price, s["strike_distance_pct"], s["expiry_dte"])
                    if new_call:
                        self._open_new_option_locked(new_call, int(s["opt_qty"]), btc_price, "Auto Roll Up")
                    self.save_to_firebase()

        except Exception as e:
            print(f"[Bot Error] {e}")

    def _loop(self):
        while self.running:
            self.step()
            time.sleep(6)

    def start_background(self):
        if not self.running:
            self.running = True
            self.thread = threading.Thread(target=self._loop, daemon=True)
            self.thread.start()

    def get_dashboard_data(self):
        with self.lock:
            btc = self.state["market"]["btc_price"]
            fut = self.state["future_pos"]
            opt = self.state["active_option"]
            start_bal = float(self.state.get("starting_balance", STARTING_BALANCE))

            fut_pnl = 0.0
            fut_value = 0.0
            if fut and btc > 0:
                fut_value = fut["entry_price"] * fut["qty"] * CONTRACT_SIZE
                fut_pnl = (btc - fut["entry_price"]) * fut["qty"] * CONTRACT_SIZE

            opt_unr_pnl = 0.0
            opt_profit_pct = 0.0
            opt_margin_locked = 0.0
            if opt:
                opt_unr_pnl = (opt["entry_price"] - opt["current_price"]) * opt["qty"] * CONTRACT_SIZE
                opt_margin_locked = opt["strike"] * opt["qty"] * CONTRACT_SIZE * 0.20
                if opt["entry_price"] > 0:
                    opt_profit_pct = ((opt["entry_price"] - opt["current_price"]) / opt["entry_price"]) * 100.0

            total_locked = fut_value + opt_margin_locked
            realized_fut = float(self.state.get("realized_fut_pnl", 0.0))
            realized_opt = float(self.state.get("realized_opt_pnl", 0.0))
            net_pnl = realized_fut + fut_pnl + realized_opt + opt_unr_pnl - self.state["total_fees"]
            current_balance = start_bal + net_pnl
            available_balance = max(0.0, current_balance - total_locked)

            breakeven = 0.0
            if fut and fut["qty"] > 0:
                opt_credit_per_btc = realized_opt / (fut["qty"] * CONTRACT_SIZE)
                breakeven = fut["entry_price"] - opt_credit_per_btc

            return {
                **self.state,
                "computed": {
                    "fut_pnl": round(fut_pnl, 4),
                    "fut_value": round(fut_value, 2),
                    "opt_unr_pnl": round(opt_unr_pnl, 4),
                    "opt_margin_locked": round(opt_margin_locked, 2),
                    "total_locked": round(total_locked, 2),
                    "available_balance": round(available_balance, 2),
                    "opt_profit_pct": round(opt_profit_pct, 2),
                    "net_pnl": round(net_pnl, 4),
                    "current_balance": round(current_balance, 2),
                    "breakeven": round(breakeven, 2),
                },
            }

    def set_running(self, status: bool):
        with self.lock:
            self.state["bot_running"] = status
            self._refresh_suggested_locked()
            self.save_to_firebase()
        if status:
            self.step()

    def manual_roll_call(self):
        with self.lock:
            btc_price = self.state["market"]["btc_price"]
            if btc_price <= 0:
                return False
            if self.state["active_option"]:
                self._close_option_locked(btc_price, "Manual Roll Call")
            s = self.state["settings"]
            new_call = self._select_call(
                self.cached_calls, btc_price,
                s["strike_distance_pct"], s["expiry_dte"], s["custom_opt_strike"]
            )
            if new_call:
                self._open_new_option_locked(new_call, int(s["opt_qty"]), btc_price, "Manual Roll Re-entry")
            self.save_to_firebase()
            return True

    def manual_close_future(self):
        with self.lock:
            btc_price = self.state["market"]["btc_price"]
            if not self.state["future_pos"] or btc_price <= 0:
                return False
            self._close_future_locked(btc_price, "Manual Close Future")
            self.save_to_firebase()
            return True

    def manual_close_all(self):
        with self.lock:
            btc_price = self.state["market"]["btc_price"]
            self.state["bot_running"] = False
            if self.state["active_option"] and btc_price > 0:
                self._close_option_locked(btc_price, "Manual Close All")
            if self.state["future_pos"] and btc_price > 0:
                self._close_future_locked(btc_price, "Manual Close All")
            self.save_to_firebase()
            return True

    def update_settings(self, new_settings: dict):
        with self.lock:
            for k in ["fut_qty", "opt_qty", "strike_distance_pct", "expiry_dte", "profit_target_pct", "custom_fut_entry", "custom_opt_strike"]:
                if k in new_settings and new_settings[k] is not None:
                    self.state["settings"][k] = float(new_settings[k])
            self._refresh_suggested_locked()
            self.save_to_firebase()

    def reset_demo(self):
        with self.lock:
            self.state["bot_running"] = False
            self.state["starting_balance"] = STARTING_BALANCE
            self.state["future_pos"] = None
            self.state["active_option"] = None
            self.state["realized_fut_pnl"] = 0.0
            self.state["realized_opt_pnl"] = 0.0
            self.state["total_fees"] = 0.0
            self.state["history"] = []
            self._refresh_suggested_locked()
            self.save_to_firebase()
