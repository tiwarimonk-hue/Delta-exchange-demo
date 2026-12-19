import os
from fastapi import FastAPI
from fastapi.responses import FileResponse
from pydantic import BaseModel
from bot_engine import DeltaCoveredCallBot

app = FastAPI(title="Delta Covered Call Demo Bot")

FIREBASE_URL = os.getenv("FIREBASE_URL", "") or os.getenv("FIREBASE_DB_URL", "")
bot = DeltaCoveredCallBot(firebase_url=FIREBASE_URL)

@app.on_event("startup")
def startup_event():
    bot.start_background()

class SettingsPayload(BaseModel):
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
    return bot.get_dashboard_data()

@app.post("/api/start")
def start_bot():
    bot.set_running(True)
    return {"ok": True, "bot_running": True}

@app.post("/api/stop")
def stop_bot():
    bot.set_running(False)
    return {"ok": True, "bot_running": False}

@app.post("/api/roll_call")
def roll_call():
    ok = bot.manual_roll_call()
    return {"ok": ok}

@app.post("/api/close_future")
def close_future():
    ok = bot.manual_close_future()
    return {"ok": ok}

@app.post("/api/close_all")
def close_all():
    ok = bot.manual_close_all()
    return {"ok": ok}

@app.post("/api/settings")
def save_settings(payload: SettingsPayload):
    bot.update_settings(payload.dict())
    return {"ok": True}

@app.post("/api/reset")
def reset_bot():
    bot.reset_demo()
    return {"ok": True}
