import asyncio
import time
import uuid
from datetime import datetime, timezone, timedelta
from config import DEFAULT_SETTINGS
from storage import load_state, save_state
from ws_feeds import MarketCache

IST = timezone(timedelta(hours=5, minutes=30))


def fmt_ist(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000.0, tz=IST).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3] + " IST"


class PaperEngine:
    def __init__(self, cache: MarketCache):
        self.cache = cache
        self.settings = dict(DEFAULT_SETTINGS)
        self.wallet_balance = float(DEFAULT_SETTINGS["wallet_balance"])
        self.active_positions: dict[str, dict] = {}
        self.closed_trades: list[dict] = []
        self.entered_settlements: set[str] = set()
        self._dirty = False

    async def init_from_storage(self):
        data = await load_state()
        if not data:
            return
        self.settings = {**DEFAULT_SETTINGS, **data.get("settings", {})}
        self.wallet_balance = float(data.get("wallet_balance", self.settings["wallet_balance"]))
        self.active_positions = data.get("active_positions", {})
        self.closed_trades = data.get("closed_trades", [])

    def export_state(self) -> dict:
        return {
            "settings": self.settings,
            "wallet_balance": round(self.wallet_balance, 4),
            "active_positions": self.active_positions,
            "closed_trades": self.closed_trades[:150],
        }

    async def persist(self):
        self._dirty = False
        await save_state(self.export_state())

    def update_settings(self, updates: dict):
        allowed = {
            "margin_per_leg": float,
            "leverage": int,
            "min_spread_pct": float,
            "entry_offset_ms": int,
            "exit_offset_ms": int,
            "auto_mode": bool,
            "auto_diff_tf": bool,
            "max_concurrent_trades": int,
        }
        for k, caster in allowed.items():
            if k in updates and updates[k] is not None:
                self.settings[k] = caster(updates[k])
        self._dirty = True

    async def reset_wallet(self):
        self.wallet_balance = float(DEFAULT_SETTINGS["wallet_balance"])
        self.active_positions = {}
        self.closed_trades = []
        self.entered_settlements.clear()
        await self.persist()

    def _now_ms(self) -> int:
        return int(time.time() * 1000) + self.cache.bybit_time_offset_ms

    def _get_fee_pct(self, ex: str) -> float:
        return float(
            self.settings["hyperliquid_taker_fee_pct"]
            if ex == "Hyperliquid"
            else self.settings["bybit_taker_fee_pct"]
        )

    def open_position(self, row: dict, mode: str = "AUTO") -> tuple[bool, str]:
        sym = row["symbol"]
        if sym in self.active_positions:
            return False, f"{sym} पहले से ओपन है।"
        if len(self.active_positions) >= int(self.settings["max_concurrent_trades"]):
            return False, "Max concurrent trades सीमा पूरी है।"

        margin_leg = float(self.settings["margin_per_leg"])
        leverage = int(self.settings["leverage"])
        if self.wallet_balance < (margin_leg * 2):
            return False, "वॉलेट बैलेंस कम है।"

        notional = margin_leg * leverage
        now_ms = self._now_ms()
        long_ex = row["long_ex"]
        short_ex = row["short_ex"]
        long_entry = row["bybit_price"] if long_ex == "Bybit" else row["hl_price"]
        short_entry = row["hl_price"] if long_ex == "Bybit" else row["bybit_price"]

        entry_fee = notional * (self._get_fee_pct(long_ex) + self._get_fee_pct(short_ex)) / 100.0
        entry_gap_pct = ((row["bybit_price"] - row["hl_price"]) / row["hl_price"]) * 100.0

        self.active_positions[sym] = {
            "id": str(uuid.uuid4())[:8],
            "symbol": sym,
            "mode": mode,
            "tf_type": row.get("tf_type", "SAME_TS"),
            "target_exchange": row.get("target_exchange", "BOTH"),
            "long_ex": long_ex,
            "short_ex": short_ex,
            "long_entry": long_entry,
            "short_entry": short_entry,
            "hl_oracle_entry": row.get("hl_oracle", row["hl_price"]),
            "hl_funding_pct": row.get("hl_funding_pct", 0.0),
            "bybit_funding_pct": row.get("bybit_funding_pct", 0.0),
            "long_rate_pct": row["long_rate_pct"],
            "short_rate_pct": row["short_rate_pct"],
            "spread_pct": row["spread_pct"],
            "entry_gap_pct": round(entry_gap_pct, 4),
            "margin_per_leg": margin_leg,
            "leverage": leverage,
            "notional_per_leg": notional,
            "entry_fee": round(entry_fee, 4),
            "entry_time_ms": now_ms,
            "entry_time_ist": fmt_ist(now_ms),
            "target_settlement_ms": row["next_funding_ms"],
        }
        self._dirty = True
        return True, f"{sym} ({row.get('tf_type', 'SAME_TS')}) {mode} एंट्री हो गई।"

    def close_position(self, sym: str, reason: str = "MANUAL") -> tuple[bool, str]:
        pos = self.active_positions.pop(sym, None)
        if not pos:
            return False, f"{sym} एक्टिव पोजीशन में नहीं है।"

        hl = self.cache.hyperliquid.get(sym, {})
        by = self.cache.bybit.get(sym, {})
        hl_p = hl.get("mark_price", 0.0)
        hl_oracle = hl.get("oracle_price", hl_p)
        by_p = by.get("mark_price", 0.0)
        if hl_p <= 0 or by_p <= 0:
            self.active_positions[sym] = pos
            return False, "लाइव प्राइस उपलब्ध नहीं है।"

        now_ms = self._now_ms()
        long_ex = pos["long_ex"]
        short_ex = pos["short_ex"]
        long_exit = by_p if long_ex == "Bybit" else hl_p
        short_exit = hl_p if long_ex == "Bybit" else by_p
        notional = pos["notional_per_leg"]

        long_price_pnl = notional * ((long_exit - pos["long_entry"]) / pos["long_entry"])
        short_price_pnl = notional * ((pos["short_entry"] - short_exit) / pos["short_entry"])
        price_gap_pnl = long_price_pnl + short_price_pnl

        # Hyperliquid फंडिंग Oracle प्राइस पर कैलकुलेट होती है
        hl_qty = notional / pos["hl_oracle_entry"] if pos.get("hl_oracle_entry", 0) > 0 else 0
        hl_funding_notional = hl_qty * hl_oracle if hl_qty > 0 else notional

        long_fund_notional = hl_funding_notional if long_ex == "Hyperliquid" else notional
        short_fund_notional = hl_funding_notional if short_ex == "Hyperliquid" else notional

        funding_long_pnl = long_fund_notional * (-pos["long_rate_pct"] / 100.0)
        funding_short_pnl = short_fund_notional * (pos["short_rate_pct"] / 100.0)
        net_funding_pnl = funding_long_pnl + funding_short_pnl

        exit_fee = notional * (self._get_fee_pct(long_ex) + self._get_fee_pct(short_ex)) / 100.0
        total_fees = pos["entry_fee"] + exit_fee

        net_pnl = net_funding_pnl + price_gap_pnl - total_fees
        self.wallet_balance += net_pnl
        exit_gap_pct = ((by_p - hl_p) / hl_p) * 100.0

        trade = {
            **pos,
            "reason": reason,
            "long_exit": long_exit,
            "short_exit": short_exit,
            "exit_gap_pct": round(exit_gap_pct, 4),
            "exit_time_ms": now_ms,
            "exit_time_ist": fmt_ist(now_ms),
            "funding_long_pnl": round(funding_long_pnl, 4),
            "funding_short_pnl": round(funding_short_pnl, 4),
            "net_funding_pnl": round(net_funding_pnl, 4),
            "price_gap_pnl": round(price_gap_pnl, 4),
            "exit_fee": round(exit_fee, 4),
            "total_fees": round(total_fees, 4),
            "net_pnl": round(net_pnl, 4),
        }
        self.closed_trades.insert(0, trade)
        self.closed_trades = self.closed_trades[:150]
        self._dirty = True
        return True, f"{sym} क्लोज़ हो गया। Net PnL: ${net_pnl:.4f}"

    def live_positions_view(self) -> list[dict]:
        out = []
        for sym, pos in self.active_positions.items():
            hl_p = self.cache.hyperliquid.get(sym, {}).get("mark_price", 0.0)
            by_p = self.cache.bybit.get(sym, {}).get("mark_price", 0.0)
            if hl_p > 0 and by_p > 0:
                long_cur = by_p if pos["long_ex"] == "Bybit" else hl_p
                short_cur = hl_p if pos["long_ex"] == "Bybit" else by_p
                notional = pos["notional_per_leg"]
                price_pnl = notional * ((long_cur - pos["long_entry"]) / pos["long_entry"]) + notional * ((pos["short_entry"] - short_cur) / pos["short_entry"])
                est_funding = notional * ((-pos["long_rate_pct"] + pos["short_rate_pct"]) / 100.0)
                cur_gap_pct = ((by_p - hl_p) / hl_p) * 100.0
            else:
                price_pnl = 0.0
                est_funding = 0.0
                cur_gap_pct = pos["entry_gap_pct"]
            out.append({
                **pos,
                "current_gap_pct": round(cur_gap_pct, 4),
                "unrealized_price_pnl": round(price_pnl, 4),
                "expected_funding_pnl": round(est_funding, 4),
                "est_net_pnl": round(est_funding + price_pnl - (pos["entry_fee"] * 2), 4),
            })
        return out

    async def loop(self):
        last_save = time.time()
        while True:
            now_ms = self._now_ms()
            entry_off = int(self.settings["entry_offset_ms"])
            exit_off = int(self.settings["exit_offset_ms"])
            min_spread = float(self.settings["min_spread_pct"])

            # 1) ऑटो एग्जिट: T + exit_offset_ms
            for sym, pos in list(self.active_positions.items()):
                if pos.get("mode") == "AUTO" and pos.get("target_settlement_ms", 0) > 0:
                    if now_ms >= pos["target_settlement_ms"] + exit_off:
                        self.close_position(sym, reason=f"AUTO_EXIT_{pos.get('tf_type', 'SAME_TS')}")

            # 2) ऑटो एंट्री: T - entry_offset_ms
            if self.settings.get("auto_mode", True) or self.settings.get("auto_diff_tf", True):
                opps = self.cache.get_opportunities()
                candidates = []
                if self.settings.get("auto_mode", True):
                    candidates.extend(opps["same_ts"])
                if self.settings.get("auto_diff_tf", True):
                    candidates.extend(opps["diff_tf"])

                for row in candidates:
                    if row["spread_pct"] < min_spread:
                        continue
                    t_settle = row["next_funding_ms"]
                    key = f"{row['symbol']}_{row['tf_type']}_{t_settle}"
                    if key in self.entered_settlements:
                        continue
                    ms_to_settle = t_settle - now_ms
                    if 0 <= ms_to_settle <= entry_off:
                        ok, _ = self.open_position(row, mode="AUTO")
                        if ok:
                            self.entered_settlements.add(key)

            if self._dirty and (time.time() - last_save >= 1.5):
                await self.persist()
                last_save = time.time()

            await asyncio.sleep(0.05)
