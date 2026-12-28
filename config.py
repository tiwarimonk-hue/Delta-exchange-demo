import os

DEFAULT_SETTINGS = {
    "wallet_balance": 20000.0,
    "margin_per_leg": 100.0,        # $100 x 10x = $1,000 Notional प्रति लेग
    "leverage": 10,                 # डिफ़ॉल्ट 10x
    "min_spread_pct": 0.50,         # मिनिमम 0.50% फंडिंग स्प्रेड / रेट
    "entry_offset_ms": 1000,        # T - 1000ms (1 सेकंड पहले)
    "exit_offset_ms": 1500,         # T + 1500ms (1.5 सेकंड बाद)
    "auto_mode": True,              # Same Timestamp ऑटो मोड
    "auto_diff_tf": False,          # Different Timeframe (1h vs 4h) ऑटो मोड
    "binance_taker_fee_pct": 0.05,  # 0.05% प्रति ऑर्डर
    "bybit_taker_fee_pct": 0.055,   # 0.055% प्रति ऑर्डर
    "max_concurrent_trades": 3,
}

# Render Environment Variables में डालें:
# https://your-project-default-rtdb.firebaseio.com
FIREBASE_DB_URL = os.getenv("FIREBASE_DB_URL", "").rstrip("/")
FIREBASE_NODE = os.getenv("FIREBASE_NODE", "funding_scalper_state")
FIREBASE_SYMBOLS_NODE = os.getenv("FIREBASE_SYMBOLS_NODE", "funding_scalper_symbols")

LOCAL_FALLBACK_FILE = "local_state.json"
LOCAL_SYMBOLS_FILE = "cached_symbols.json"
SYMBOL_CACHE_TTL_SEC = 86400  # 24 घंटे

BINANCE_WS_URL = "wss://fstream.binance.com/ws/!markPrice@arr@1s"
BYBIT_WS_URL = "wss://stream.bybit.com/v5/public/linear"
