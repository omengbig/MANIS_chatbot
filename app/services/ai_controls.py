from collections import defaultdict, deque
from datetime import datetime
from threading import Lock
from time import monotonic
from typing import Optional

import pytz

from app.core.config import settings


class AILimitExceeded(Exception):
    """Raised when an AI request exceeds a daily usage limit (the chat goes to the owner)."""


class AIBusy(AILimitExceeded):
    """Raised when too many AI requests arrive within a minute (the customer just tries again)."""


class AIUsageLimiter:
    """Process-local limiter for development and single-worker deployments.

    Limits come from .env (AI_GLOBAL_PER_MINUTE, AI_GLOBAL_PER_DAY, AI_CUSTOMER_PER_DAY);
    days are counted on the salon's clock, so they reset at local midnight."""

    def __init__(
        self,
        global_per_minute: Optional[int] = None,  # all customers together, per minute
        global_per_day: Optional[int] = None,  # all customers together, per salon day
        customer_per_day: Optional[int] = None,  # one customer, per salon day
    ):
        self.global_per_minute = settings.AI_GLOBAL_PER_MINUTE if global_per_minute is None else global_per_minute
        self.global_per_day = settings.AI_GLOBAL_PER_DAY if global_per_day is None else global_per_day
        self.customer_per_day = settings.AI_CUSTOMER_PER_DAY if customer_per_day is None else customer_per_day
        self._global_requests = deque()
        self._day_key: Optional[str] = None
        self._global_today = 0
        self._customer_today = defaultdict(int)
        self._lock = Lock()

    @staticmethod
    def _salon_day() -> str:
        try:
            tz = pytz.timezone(settings.DEFAULT_TIMEZONE)
        except Exception:
            tz = pytz.UTC
        return datetime.now(tz).strftime("%Y-%m-%d")

    def check(self, customer_key: str) -> None:
        now = monotonic()
        day = self._salon_day()
        with self._lock:
            if day != self._day_key:  # a new salon day: daily counts start again
                self._day_key, self._global_today = day, 0
                self._customer_today.clear()
            while self._global_requests and now - self._global_requests[0] >= 60:
                self._global_requests.popleft()

            if self._customer_today[customer_key] >= self.customer_per_day:
                raise AILimitExceeded("Today's automated message limit for this customer has been reached.")
            if self._global_today >= self.global_per_day:
                raise AILimitExceeded("Today's automated message limit for the salon has been reached.")
            if len(self._global_requests) >= self.global_per_minute:
                raise AIBusy("Too many messages this minute.")

            self._global_requests.append(now)
            self._global_today += 1
            self._customer_today[customer_key] += 1


usage_limiter = AIUsageLimiter()
