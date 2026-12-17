import logging
from hashlib import sha256
from ipaddress import ip_address

from redis.asyncio import Redis

from app.core.errors import ApiError

logger = logging.getLogger(__name__)

# Record the first excess request for observation without extending the window.
# Redis runs the entire operation atomically.
_INCREMENT = """
local value = tonumber(redis.call("GET", KEYS[1]) or "0")
local limit = tonumber(ARGV[1])
if value >= limit then
  if ARGV[3] == "observe" and value == limit then
    redis.call("INCR", KEYS[1])
    return -1
  end
  return math.max(redis.call("TTL", KEYS[1]), 1)
end
if redis.call("INCR", KEYS[1]) == 1 then
  redis.call("EXPIRE", KEYS[1], ARGV[2])
end
return 0
"""

IP_LIMITS = {
    "/v1/auth/kakao": ("login", 30),
    "/v1/auth/apple": ("login", 30),
    "/v1/auth/refresh": ("refresh", 90),
    "/v1/photos": ("photo", 40),
    "/v1/reports": ("report", 60),
}


def client_ip_limit(host: str | None, scope: str, limit: int) -> tuple[str, str, int]:
    if host:
        try:
            address = ip_address(host)
        except ValueError:
            pass
        else:
            if address.is_global:
                return f"ip:{scope}", str(address), limit
    # An unresolved reverse proxy must not share a single end-user quota.
    return f"proxy:{scope}", "unresolved", limit * 20


class RateLimiter:
    def __init__(self, client: Redis) -> None:
        self._increment = client.register_script(_INCREMENT)

    async def check(
        self, scope: str, identity: str, *, limit: int, window: int = 60, enforce: bool = True
    ) -> None:
        digest = sha256(identity.encode()).hexdigest()
        retry_after = await self._increment(
            keys=[f"dalm:rate-limit:v1:{scope}:{digest}"],
            args=[limit, window, "enforce" if enforce else "observe"],
        )
        if retry_after == -1:
            logger.warning("Observed rate limit exceeded for %s (limit=%d, window=%ds)", scope, limit, window)
        if enforce and retry_after > 0:
            raise ApiError(
                429, "RATE_LIMIT_EXCEEDED", "요청이 너무 많아요. 잠시 후 다시 시도해주세요.",
                headers={"Retry-After": str(retry_after)},
            )
