import os

DEFAULT_SETTINGS = {
    "wallet_balance": 20000.0,
    "margin_per_leg": 100.0,            # $100 x 10x = $1,000 Notional प्रति लेग
    "leverage": 10,                     # डिफ़ॉल्ट 10x
    "min_spread_pct": 0.25,             # 1-घंटे के रेट के लिए 0.25% (डैशबोर्ड से बदलें)
    "entry_offset_ms": 1000,            # T - 1000ms (1 सेकंड पहले)
    "exit_offset_ms": 1500,             # T + 1500ms (1.5 सेकंड बाद)
    "auto_mode": True,                  # Same Timestamp ऑटो मोड
    "auto_diff_tf": True,               # Different Timeframe (1h vs 4h/8h) ऑटो मोड
    "hyperliquid_taker_fee_pct": 0.045, # ~0.045% अनुमानित Taker फीस (VIP 0)
    "bybit_taker_fee_pct": 0.055,       # ~0.055% अनुमानित Taker फीस (VIP 0)
    "max_concurrent_trades": 3,
}

# Render Environment Variables में डालें:
# https://your-project-default-rtdb.firebaseio.com
FIREBASE_DB_URL = os.getenv("FIREBASE_DB_URL", "").rstrip("/")
FIREBASE_NODE = os.getenv("FIREBASE_NODE", "hl_bybit_scalper_state")
FIREBASE_SYMBOLS_NODE = os.getenv("FIREBASE_SYMBOLS_NODE", "hl_bybit_symbols")

LOCAL_FALLBACK_FILE = "local_state.json"
LOCAL_SYMBOLS_FILE = "cached_symbols.json"
SYMBOL_CACHE_TTL_SEC = 86400  # 24 घंटे

HYPERLIQUID_INFO_URL = "https://api.hyperliquid.xyz/info"
BYBIT_WS_URL = "wss://stream.bybit.com/v5/public/linear"
