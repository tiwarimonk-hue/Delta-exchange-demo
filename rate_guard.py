import time
import random
import logging

logger = logging.getLogger("rate_guard")


class ExchangeRateGuard:
    def __init__(self, name: str):
        self.name = name
        self.paused_until = 0.0
        self.last_error = ""
        self.ws_attempts = 0
        self.http_attempts = 0
        self.ws_connected = False
        self.last_msg_ts = 0.0

    def is_paused(self) -> bool:
        return time.time() < self.paused_until

    def pause_seconds_left(self) -> int:
        return max(0, int(self.paused_until - time.time()))

    def register_http_success(self):
        self.http_attempts = 0

    def register_http_status(self, status: int, retry_after_header: str = ""):
        if status == 200:
            self.http_attempts = 0
            return
        if status in (418, 429):
            schedule = [60, 90, 120, 180]
            wait = schedule[min(self.http_attempts, len(schedule) - 1)]
            self.http_attempts += 1
            if retry_after_header and retry_after_header.isdigit():
                wait = max(wait, int(retry_after_header))
            self.paused_until = time.time() + wait
            self.last_error = f"HTTP {status} throttle - paused {wait}s"
            logger.warning(f"[{self.name}] {self.last_error}")

    def mark_connected(self):
        self.ws_connected = True
        self.ws_attempts = 0
        self.last_error = ""

    def mark_disconnected(self, err: str = ""):
        self.ws_connected = False
        if err:
            self.last_error = err

    def next_backoff(self) -> float:
        schedule = [2, 5, 10, 20, 40]
        base = schedule[min(self.ws_attempts, len(schedule) - 1)]
        self.ws_attempts += 1
        return base + random.uniform(0.3, 1.2)

    def status_dict(self) -> dict:
        return {
            "name": self.name,
            "connected": self.ws_connected,
            "paused": self.is_paused(),
            "pause_seconds_left": self.pause_seconds_left(),
            "last_msg_age_s": round(time.time() - self.last_msg_ts, 1) if self.last_msg_ts else None,
            "last_error": self.last_error,
        }
