import os
from fastapi import FastAPI
from fastapi.responses import FileResponse
from pydantic import BaseModel
from bot_engine import DeltaCoveredCallBot
from bybit_engine import BybitMsScalperBot

app = FastAPI(title="Delta & Bybit Multi-Bot Dashboard")

FIREBASE_URL = os.getenv("FIREBASE_URL", "") or os.getenv("FIREBASE_DB_URL", "")

delta_bot = DeltaCoveredCallBot(firebase_url=FIREBASE_URL)
bybit_bot = BybitMsScalperBot(firebase_url=FIREBASE_URL)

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

# ---------- BYBIT MS SCALPER ROUTES ----------
class BybitSettingsPayload(BaseModel):
    symbol: str = "BTCUSDT"
    direction: str = "LONG"
    margin_usd: float = 10.0
    leverage: float = 10.0
    interval_sec: float = 5
    start_delay_sec: float = 30
    entry_ms: float = 5
    exit_ms: float = 800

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

@app.post("/api/bybit/settings")
def bybit_settings(payload: BybitSettingsPayload):
    bybit_bot.update_settings(payload.dict())
    return {"ok": True}

@app.post("/api/bybit/reset")
def bybit_reset():
    bybit_bot.reset_demo()
    return {"ok": True}
