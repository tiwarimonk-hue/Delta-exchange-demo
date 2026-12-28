import json
import os
import logging
import aiohttp
from config import (
    FIREBASE_DB_URL,
    FIREBASE_NODE,
    FIREBASE_SYMBOLS_NODE,
    LOCAL_FALLBACK_FILE,
    LOCAL_SYMBOLS_FILE,
)

logger = logging.getLogger("storage")


async def _load_json(fb_node: str, local_file: str) -> dict | None:
    if FIREBASE_DB_URL:
        url = f"{FIREBASE_DB_URL}/{fb_node}.json"
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(url, timeout=aiohttp.ClientTimeout(total=8)) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        if isinstance(data, dict):
                            return data
        except Exception as e:
            logger.warning(f"Firebase load ({fb_node}) failed: {e}")

    if os.path.exists(local_file):
        try:
            with open(local_file, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return data
        except Exception as e:
            logger.warning(f"Local load ({local_file}) failed: {e}")
    return None


async def _save_json(fb_node: str, local_file: str, payload: dict):
    try:
        with open(local_file, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
    except Exception as e:
        logger.warning(f"Local save ({local_file}) failed: {e}")

    if FIREBASE_DB_URL:
        url = f"{FIREBASE_DB_URL}/{fb_node}.json"
        try:
            async with aiohttp.ClientSession() as session:
                async with session.put(url, json=payload, timeout=aiohttp.ClientTimeout(total=8)) as resp:
                    if resp.status != 200:
                        logger.warning(f"Firebase save ({fb_node}) HTTP {resp.status}")
        except Exception as e:
            logger.warning(f"Firebase save ({fb_node}) failed: {e}")


async def load_state() -> dict | None:
    return await _load_json(FIREBASE_NODE, LOCAL_FALLBACK_FILE)


async def save_state(state: dict):
    await _save_json(FIREBASE_NODE, LOCAL_FALLBACK_FILE, state)


async def load_symbol_cache() -> dict | None:
    return await _load_json(FIREBASE_SYMBOLS_NODE, LOCAL_SYMBOLS_FILE)


async def save_symbol_cache(cache_data: dict):
    await _save_json(FIREBASE_SYMBOLS_NODE, LOCAL_SYMBOLS_FILE, cache_data)
