import time
import threading
import requests
from datetime import datetime, timezone

DELTA_TICKERS_URL = "https://api.india.delta.exchange/v2/tickers"
CONTRACT_SIZE = 0.001  # Delta BTC: 1 contract = 0.001 BTC

class DeltaCoveredCallBot:
    def __init__(self, firebase_url: str = ""):
        self.firebase_url = firebase_url.rstrip("/") if firebase_url else ""
        self.lock = threading.Lock()
        self.running = False
        self.thread = None

        self.state = {
            "bot_running": False,
            "last_update": "Never",
            "db_synced": False,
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
            "realized_opt_pnl": 0.0,
            "total_fees": 0.0,
            "history": [],
        }

        self.load_from_firebase()

    def _now_str(self):
        return datetime.now().strftime("%d %b %H:%M:%S")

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
                    for k in ["settings", "future_pos", "active_option", "realized_opt_pnl", "total_fees", "history", "bot_running"]:
                        if k in saved:
                            self.state[k] = saved[k]
                self.state["db_synced"] = True
        except Exception:
            self.state["db_synced"] = False

    def _estimate_option_fee(self, spot_price: float, premium: float, qty: int) -> float:
        # Delta Exchange approximate option fee: min(0.03% of notional, 3.5% of premium) + 18% GST
        notional = spot_price * qty * CONTRACT_SIZE
        prem_val = premium * qty * CONTRACT_SIZE
        base_fee = min(notional * 0.0003, prem_val * 0.035)
        return round(base_fee * 1.18, 4)

    def _fetch_delta_data(self):
        res = requests.get(DELTA_TICKERS_URL, timeout=8)
        res.raise_for_status()
        return res.json().get("result", [])

    def _parse_market(self, tickers):
        btc_price = 0.0
        calls = []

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
                    exp_str = parts[3]  # DDMMYY
                    exp_dt = datetime.strptime(exp_str, "%d%m%y").replace(tzinfo=timezone.utc)
                    now_utc = datetime.now(timezone.utc)
                    dte = (exp_dt - now_utc).total_seconds() / 86400.0
                    mark_price = float(t.get("mark_price") or 0)
                    if dte > 0.2 and mark_price > 0:
                        calls.append({
                            "symbol": sym,
                            "strike": strike,
                            "expiry": exp_str,
                            "dte": dte,
                            "mark_price": mark_price,
                        })
                except Exception:
                    continue

        return btc_price, calls

    def _select_call(self, calls, btc_price, dist_pct, target_dte, custom_strike=0.0):
        if not calls or btc_price <= 0:
            return None
        target_strike = custom_strike if custom_strike > 0 else btc_price * (1 + dist_pct / 100.0)
        # Filter calls closest to target_dte first
        best_call = min(
            calls,
            key=lambda c: (abs(c["dte"] - target_dte) * 2000) + abs(c["strike"] - target_strike)
        )
        return best_call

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
        self.state["history"] = self.state["history"][:50]  # Keep last 50 logs

    def _open_new_option(self, chosen, opt_qty, spot_price, reason="Auto Entry"):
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

    def step(self):
        try:
            tickers = self._fetch_delta_data()
            btc_price, calls = self._parse_market(tickers)
            if btc_price <= 0:
                return

            with self.lock:
                s = self.state["settings"]
                suggested = self._select_call(calls, btc_price, s["strike_distance_pct"], s["expiry_dte"])
                self.state["market"] = {
                    "btc_price": round(btc_price, 2),
                    "suggested_strike": suggested["strike"] if suggested else 0.0,
                    "suggested_symbol": suggested["symbol"] if suggested else "",
                    "suggested_premium": round(suggested["mark_price"], 2) if suggested else 0.0,
                    "suggested_expiry": suggested["expiry"] if suggested else "",
                }
                self.state["last_update"] = self._now_str()

                if not self.state["bot_running"]:
                    return

                # 1. Open Future Position if not active
                if self.state["future_pos"] is None:
                    entry_p = s["custom_fut_entry"] if s["custom_fut_entry"] > 0 else btc_price
                    self.state["future_pos"] = {
                        "entry_price": round(entry_p, 2),
                        "qty": int(s["fut_qty"]),
                        "opened_at": self._now_str(),
                    }
                    self._log_history("Opened Future (1x)", "-", entry_p, None, "Initial Entry", None)
                    self.save_to_firebase()

                # 2. Open Option Position if not active
                if self.state["active_option"] is None:
                    chosen = self._select_call(calls, btc_price, s["strike_distance_pct"], s["expiry_dte"], s["custom_opt_strike"])
                    if chosen:
                        self._open_new_option(chosen, int(s["opt_qty"]), btc_price, "Initial Call Short")
                        self.save_to_firebase()
                    return

                # 3. Update Active Option Live Price
                opt = self.state["active_option"]
                live_opt = next((c for c in calls if c["symbol"] == opt["symbol"]), None)
                if live_opt:
                    opt["current_price"] = live_opt["mark_price"]

                cur_p = opt["current_price"]
                ent_p = opt["entry_price"]
                if ent_p <= 0:
                    return

                profit_pct = ((ent_p - cur_p) / ent_p) * 100.0
                target_pct = float(s["profit_target_pct"])

                # Condition A: Profit Booking (Theta Decay)
                if profit_pct >= target_pct:
                    gross_pnl = (ent_p - cur_p) * opt["qty"] * CONTRACT_SIZE
                    exit_fee = self._estimate_option_fee(btc_price, cur_p, opt["qty"])
                    self.state["total_fees"] = round(self.state["total_fees"] + exit_fee, 4)
                    self.state["realized_opt_pnl"] = round(self.state["realized_opt_pnl"] + gross_pnl, 4)
                    self._log_history("Closed Call", opt["strike"], ent_p, cur_p, f"{target_pct:.0f}% Profit Booked", gross_pnl)
                    self.state["active_option"] = None

                    # Auto Re-entry
                    new_call = self._select_call(calls, btc_price, s["strike_distance_pct"], s["expiry_dte"])
                    if new_call:
                        self._open_new_option(new_call, int(s["opt_qty"]), btc_price, f"Auto Re-entry ({s['strike_distance_pct']}%)")
                    self.save_to_firebase()

                # Condition B: Upside Defense (Spot hits Strike)
                elif btc_price >= opt["strike"]:
                    gross_pnl = (ent_p - cur_p) * opt["qty"] * CONTRACT_SIZE
                    exit_fee = self._estimate_option_fee(btc_price, cur_p, opt["qty"])
                    self.state["total_fees"] = round(self.state["total_fees"] + exit_fee, 4)
                    self.state["realized_opt_pnl"] = round(self.state["realized_opt_pnl"] + gross_pnl, 4)
                    self._log_history("Closed Call", opt["strike"], ent_p, cur_p, "Spot Hit Strike", gross_pnl)
                    self.state["active_option"] = None

                    # Auto Re-entry higher
                    new_call = self._select_call(calls, btc_price, s["strike_distance_pct"], s["expiry_dte"])
                    if new_call:
                        self._open_new_option(new_call, int(s["opt_qty"]), btc_price, "Auto Roll Up")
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

            fut_pnl = 0.0
            if fut and btc > 0:
                fut_pnl = (btc - fut["entry_price"]) * fut["qty"] * CONTRACT_SIZE

            opt_unr_pnl = 0.0
            opt_profit_pct = 0.0
            if opt:
                opt_unr_pnl = (opt["entry_price"] - opt["current_price"]) * opt["qty"] * CONTRACT_SIZE
                if opt["entry_price"] > 0:
                    opt_profit_pct = ((opt["entry_price"] - opt["current_price"]) / opt["entry_price"]) * 100.0

            net_pnl = fut_pnl + self.state["realized_opt_pnl"] + opt_unr_pnl - self.state["total_fees"]

            breakeven = 0.0
            if fut and fut["qty"] > 0:
                opt_credit_per_btc = self.state["realized_opt_pnl"] / (fut["qty"] * CONTRACT_SIZE)
                breakeven = fut["entry_price"] - opt_credit_per_btc

            return {
                **self.state,
                "computed": {
                    "fut_pnl": round(fut_pnl, 4),
                    "opt_unr_pnl": round(opt_unr_pnl, 4),
                    "opt_profit_pct": round(opt_profit_pct, 2),
                    "net_pnl": round(net_pnl, 4),
                    "breakeven": round(breakeven, 2),
                },
            }

    def set_running(self, status: bool):
        with self.lock:
            self.state["bot_running"] = status
            self.save_to_firebase()

    def update_settings(self, new_settings: dict):
        with self.lock:
            for k in ["fut_qty", "opt_qty", "strike_distance_pct", "expiry_dte", "profit_target_pct", "custom_fut_entry", "custom_opt_strike"]:
                if k in new_settings and new_settings[k] is not None:
                    self.state["settings"][k] = float(new_settings[k])
            self.save_to_firebase()

    def reset_demo(self):
        with self.lock:
            self.state["bot_running"] = False
            self.state["future_pos"] = None
            self.state["active_option"] = None
            self.state["realized_opt_pnl"] = 0.0
            self.state["total_fees"] = 0.0
            self.state["history"] = []
            self.save_to_firebase()
