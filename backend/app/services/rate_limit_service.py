"""Requests an agent token may make per minute: a fixed one-minute window per token, in memory.

The app runs as one process, so a dict is the store. The clock and the limit
are attributes, so a test can run with its own clock and a limit of two; the
limit is read per request, from `AGENT_RATE_LIMIT_PER_MINUTE`.
"""
import math
import time
from collections.abc import Callable

from app import config

WINDOW_SECONDS = 60


class RateLimiter:
    def __init__(self, clock: Callable[[], float] = time.monotonic, limit: Callable[[], int] | None = None) -> None:
        self.clock = clock
        self.limit = limit if limit is not None else (lambda: config.AGENT_RATE_LIMIT_PER_MINUTE)
        self._windows: dict[int, tuple[float, int]] = {}  # token id -> (window end, admitted requests)

    def check(self, token_id: int) -> int | None:
        """Admit one request of the token (None), or refuse it with the whole seconds until its window ends.

        The window starts with the token's first request and lasts a minute;
        the next request after it starts a new one. Only admitted requests
        count: a refusal leaves the budget as it is, so hammering does not
        extend the window.
        """
        now = self.clock()
        end, count = self._windows.get(token_id, (now, 0))
        if now >= end:
            if token_id not in self._windows:
                self._forget_ended_windows(now)
            end, count = now + WINDOW_SECONDS, 0
        if count >= self.limit():
            return max(1, math.ceil(end - now))
        self._windows[token_id] = (end, count + 1)
        return None

    def _forget_ended_windows(self, now: float) -> None:
        """Drop the tokens whose window is over, so the store holds what was active in the last minute and nothing older.

        Runs when a token is seen for the first time, which is rare next to the requests themselves.
        """
        self._windows = {token_id: window for token_id, window in self._windows.items() if window[0] > now}


rate_limiter = RateLimiter()
