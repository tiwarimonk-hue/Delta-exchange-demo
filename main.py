import asyncio
import logging
from contextlib import asynccontextmanager
from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from ws_feeds import (
    MarketCache,
    load_or_refresh_tradable_symbols,
    sync_server_times_once,
    run_binance_ws,
    run_bybit_ws,
)
from paper_engine import PaperEngine

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

cache = MarketCache()
engine = PaperEngine(cache)


@asynccontextmanager
async def lifespan(app: FastAPI):
    await engine.init_from_storage()
    await load_or_refresh_tradable_symbols(cache)
    await sync_server_times_once(cache)
    tasks = [
        asyncio.create_task(run_binance_ws(cache)),
        asyncio.create_task(run_bybit_ws(cache)),
        asyncio.create_task(engine.loop()),
    ]
    yield
    for t in tasks:
        t.cancel()


app = FastAPI(title="Binance-Bybit Funding Scalper", lifespan=lifespan)
app.mount("/static", StaticFiles(directory="static"), name="static")


class SettingsUpdate(BaseModel):
    margin_per_leg: float | None = None
    leverage: int | None = None
    min_spread_pct: float | None = None
    entry_offset_ms: int | None = None
    exit_offset_ms: int | None = None
    auto_mode: bool | None = None
    auto_diff_tf: bool | None = None
    max_concurrent_trades: int | None = None


class ManualEntry(BaseModel):
    symbol: str


@app.get("/")
async def index():
    return FileResponse("static/index.html")


@app.get("/api/state")
async def get_state():
    opps = cache.get_opportunities()
    return {
        "wallet_balance": round(engine.wallet_balance, 4),
        "settings": engine.settings,
        "status": {
            "binance": cache.binance_guard.status_dict(),
            "bybit": cache.bybit_guard.status_dict(),
            "binance_symbols": len(cache.binance),
            "bybit_symbols": len(cache.bybit),
            "binance_tradable": len(cache.binance_tradable),
            "bybit_tradable": len(cache.bybit_tradable),
        },
        "top_binance": cache.get_top_exchange_coins("Binance", 10),
        "top_bybit": cache.get_top_exchange_coins("Bybit", 10),
        "same_ts_opps": opps["same_ts"][:20],
        "diff_tf_opps": opps["diff_tf"][:20],
        "active_positions": engine.live_positions_view(),
        "closed_trades": engine.closed_trades,
    }


@app.post("/api/settings")
async def update_settings(body: SettingsUpdate):
    engine.update_settings(body.model_dump())
    await engine.persist()
    return {"ok": True, "settings": engine.settings}


@app.post("/api/manual/enter")
async def manual_enter(body: ManualEntry):
    sym = body.symbol.upper().strip()
    row = cache.find_opportunity(sym)
    if not row:
        return {"ok": False, "message": f"{sym} लाइव ट्रेडेबल डेटा में नहीं मिला।"}
    ok, msg = engine.open_position(row, mode="MANUAL")
    if ok:
        await engine.persist()
    return {"ok": ok, "message": msg}


@app.post("/api/manual/close/{symbol}")
async def manual_close(symbol: str):
    ok, msg = engine.close_position(symbol.upper(), reason="MANUAL_CLOSE")
    if ok:
        await engine.persist()
    return {"ok": ok, "message": msg}


@app.post("/api/reset")
async def reset_all():
    await engine.reset_wallet()
    return {"ok": True, "message": "वॉलेट $20,000 पर रीसेट हो गया।"}
