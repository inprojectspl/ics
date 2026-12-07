"""Token budget of the embedding provider, shared by every process (ADR-0036).

Indexing and queries draw from one pool that is kept below the provider's own
quota. Two fixed windows live in Redis, one per minute and one per UTC day; a
limit of 0 switches its window off. A request takes its estimated tokens from
both windows in one step or from neither, and gives them back with `refund`
when the provider never did the work. A fixed window can let through up to twice
its limit across a boundary, so set the limits with some margin. A request
larger than a whole window is let through alone, because it could never be sent
otherwise. A caller that must leave room for others (indexing, so that the
questions of people are not refused) reserves with `headroom_percent`: it is
held to what is left of each limit after that share, while the counters are
shared.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from redis.asyncio import Redis

from app.services.semantic.base import EmbeddingError

# KEYS: minute window, day window. ARGV: tokens, minute limit, day limit,
# minute TTL, day TTL. Returns 0 (taken), 1 (minute window spent) or 2 (day
# window spent). A window with no limit is not counted. An empty window always
# takes the request.
_RESERVE = """
local tokens = tonumber(ARGV[1])
local minute_limit = tonumber(ARGV[2])
local day_limit = tonumber(ARGV[3])
local minute = tonumber(redis.call('GET', KEYS[1]) or '0')
local day = tonumber(redis.call('GET', KEYS[2]) or '0')
if minute_limit > 0 and minute > 0 and minute + tokens > minute_limit then return 1 end
if day_limit > 0 and day > 0 and day + tokens > day_limit then return 2 end
if minute_limit > 0 then
  redis.call('INCRBY', KEYS[1], tokens)
  redis.call('EXPIRE', KEYS[1], ARGV[4])
end
if day_limit > 0 then
  redis.call('INCRBY', KEYS[2], tokens)
  redis.call('EXPIRE', KEYS[2], ARGV[5])
end
return 0
"""

# KEYS: the windows a reservation was counted in. ARGV: tokens. A window that
# has expired, or been refilled by others, is never driven below zero.
_REFUND = """
for _, key in ipairs(KEYS) do
  local used = tonumber(redis.call('GET', key) or '0')
  if used > 0 then redis.call('DECRBY', key, math.min(used, tonumber(ARGV[1]))) end
end
return 0
"""

_MINUTE = 60
_DAY = 86_400


def _held_to(limit: int, headroom_percent: int) -> int:
    """`limit` less the share kept for others; a limit of 0 stays "no cap" and a
    set limit never rounds down to it."""
    if limit <= 0 or headroom_percent <= 0:
        return limit
    return max(1, limit * (100 - headroom_percent) // 100)


@dataclass(frozen=True)
class Reservation:
    """What `reserve` took, and from which windows, for `refund`."""

    keys: tuple[str, ...]
    tokens: int


class TokenBudget:
    def __init__(
        self,
        redis: Redis,
        *,
        per_minute: int,
        per_day: int,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._reserve = redis.register_script(_RESERVE)
        self._refund = redis.register_script(_REFUND)
        self._per_minute = per_minute
        self._per_day = per_day
        self._clock = clock

    async def reserve(self, tokens: int, *, headroom_percent: int = 0) -> Reservation:
        """Take `tokens` from both windows or raise `EmbeddingError` with
        `retry_after` set to the seconds until the spent window starts over.
        The windows count as full `headroom_percent` earlier than their limits."""
        if self._per_minute <= 0 and self._per_day <= 0:
            return Reservation((), tokens)
        now = self._clock()
        minute_key = f"ics:semantic:tpm:{int(now // _MINUTE)}"
        day_key = f"ics:semantic:tpd:{datetime.fromtimestamp(now, UTC):%Y%m%d}"
        verdict = int(
            await self._reserve(
                keys=[minute_key, day_key],
                args=[
                    tokens,
                    _held_to(self._per_minute, headroom_percent),
                    _held_to(self._per_day, headroom_percent),
                    2 * _MINUTE,
                    2 * _DAY,
                ],
            )
        )
        if verdict == 1:
            raise EmbeddingError(
                "embedding_budget_minute",
                "the per-minute token budget is spent",
                retry_after=_MINUTE - now % _MINUTE + 1,
            )
        if verdict == 2:
            raise EmbeddingError(
                "embedding_budget_day",
                "the daily token budget is spent",
                retry_after=_DAY - now % _DAY + 1,
            )
        counted = ((minute_key, self._per_minute), (day_key, self._per_day))
        return Reservation(tuple(key for key, limit in counted if limit > 0), tokens)

    async def refund(self, reservation: Reservation) -> None:
        """Give back what a request took when the provider never processed it."""
        if reservation.keys:
            await self._refund(keys=list(reservation.keys), args=[reservation.tokens])
