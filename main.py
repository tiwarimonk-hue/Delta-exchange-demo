import os
from fastapi import FastAPI
from fastapi.responses import FileResponse
from pydantic import BaseModel
from bot_engine import DeltaCoveredCallBot
from bybit_engine import BybitSRBot

app = FastAPI(title="Delta & Bybit Multi-Bot Dashboard")

FIREBASE_URL = os.getenv("FIREBASE_URL", "") or os.getenv("FIREBASE_DB_URL", "")

delta_bot = DeltaCoveredCallBot(firebase_url=FIREBASE_URL)
bybit_bot = BybitSRBot(firebase_url=FIREBASE_URL)

@app.on_event("startup")
def startup_event():
    delta_bot.start_background()
    bybit_bot.start_background()

# ---------- DELTA BOT ROUTES ----------
class DeltaSettingsPayload(BaseModel):
    fut_qty: float = 5
    opt_qty: float = 5
    strike_distance_pct: float = 1.5
    expiry_dte: float = 3
    profit_target_pct: float = 75.0
    custom_fut_entry: float = 0.0
    custom_opt_strike: float = 0.0

@app.get("/")
def serve_index():
    return FileResponse("index.html")

@app.get("/api/status")
def get_status():
    return delta_bot.get_dashboard_data()

@app.post("/api/start")
def start_bot():
    delta_bot.set_running(True)
    return {"ok": True, "bot_running": True}

@app.post("/api/stop")
def stop_bot():
    delta_bot.set_running(False)
    return {"ok": True, "bot_running": False}

@app.post("/api/roll_call")
def roll_call():
    return {"ok": delta_bot.manual_roll_call()}

@app.post("/api/close_future")
def close_future():
    return {"ok": delta_bot.manual_close_future()}

@app.post("/api/close_all")
def close_all():
    return {"ok": delta_bot.manual_close_all()}

@app.post("/api/settings")
def save_settings(payload: DeltaSettingsPayload):
    delta_bot.update_settings(payload.dict())
    return {"ok": True}

@app.post("/api/reset")
def reset_bot():
    delta_bot.reset_demo()
    return {"ok": True}

# ---------- BYBIT S/R MULTI-LOT ROUTES ----------
class BybitSettingsPayload(BaseModel):
    lot_margin_usd: float = 10.0
    leverage: float = 1.0
    max_lots_per_coin: float = 5
    min_drop_step_pct: float = 0.8
    check_interval_sec: float = 6

class CoinPayload(BaseModel):
    symbol: str

class CloseLotPayload(BaseModel):
    symbol: str
    lot_id: str

@app.get("/bybit")
def serve_bybit():
    return FileResponse("bybit.html")

@app.get("/api/bybit/status")
def bybit_status():
    return bybit_bot.get_dashboard_data()

@app.post("/api/bybit/start")
def bybit_start():
    bybit_bot.set_running(True)
    return {"ok": True, "bot_running": True}

@app.post("/api/bybit/stop")
def bybit_stop():
    bybit_bot.set_running(False)
    return {"ok": True, "bot_running": False}

@app.post("/api/bybit/add_coin")
def bybit_add_coin(payload: CoinPayload):
    ok, msg = bybit_bot.add_coin(payload.symbol)
    return {"ok": ok, "msg": msg}

@app.post("/api/bybit/remove_coin")
def bybit_remove_coin(payload: CoinPayload):
    return {"ok": bybit_bot.remove_coin(payload.symbol)}

@app.post("/api/bybit/buy_lot")
def bybit_buy_lot(payload: CoinPayload):
    return {"ok": bybit_bot.manual_buy_lot(payload.symbol)}

@app.post("/api/bybit/close_lot")
def bybit_close_lot(payload: CloseLotPayload):
    return {"ok": bybit_bot.manual_close_lot(payload.symbol, payload.lot_id)}

@app.post("/api/bybit/settings")
def bybit_settings(payload: BybitSettingsPayload):
    bybit_bot.update_settings(payload.dict())
    return {"ok": True}

@app.post("/api/bybit/reset")
def bybit_reset():
    bybit_bot.reset_demo()
    return {"ok": True}
