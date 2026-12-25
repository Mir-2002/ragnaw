import ipaddress
import logging
import math
import threading
import time

from limits import parse_many
from limits.storage import MemoryStorage
from limits.strategies import MovingWindowRateLimiter
from starlette.requests import Request

logger = logging.getLogger(__name__)

GLOBAL_KEY = "everyone"
IPV6_PREFIX = 64  # the block one subscriber usually gets, and can pick addresses from


def client_key(request: Request, ip_header: str = "") -> str:
    """Who a request counts against: an IPv4 address or an IPv6 /64.

    X-Forwarded-For is never read implicitly, since visitors can send their own.
    """
    peer = request.client.host if request.client else "unknown"
    # A proxy that overwrites the header sends it once; several values can't be trusted.
    values = request.headers.getlist(ip_header) if ip_header else []
    for candidate in (values[0].strip() if len(values) == 1 else "", peer):
        try:
            address = ipaddress.ip_address(candidate)
        except ValueError:
            continue
        if isinstance(address, ipaddress.IPv6Address):
            if address.ipv4_mapped:
                return str(address.ipv4_mapped)
            return str(ipaddress.ip_network((int(address), IPV6_PREFIX), strict=False))
        return str(address)
    return peer


class RateLimiter:
    """Per-client and global request limits, kept in memory (the server is one process)."""

    def __init__(self, per_client: str, overall: str):
        self.strategy = MovingWindowRateLimiter(MemoryStorage())
        self.per_client = parse_many(per_client)
        self.overall = parse_many(overall)
        # Requests are checked on worker threads; without this, simultaneous ones all pass
        # the check before any is counted.
        self.lock = threading.Lock()

    def hit(self, client: str) -> int | None:
        """Count a request. Returns seconds to wait if it's over a limit (and not counted)."""
        checks = [(limit, client) for limit in self.per_client]
        checks += [(limit, GLOBAL_KEY) for limit in self.overall]
        with self.lock:
            # Test everything before counting anything, so a rejected request uses no quota.
            for limit, key in checks:
                if not self.strategy.test(limit, key):
                    if key == GLOBAL_KEY:
                        logger.warning("Shared rate limit reached (%s)", limit)
                    reset = self.strategy.get_window_stats(limit, key).reset_time
                    return max(1, math.ceil(reset - time.time()))
            for limit, key in checks:
                self.strategy.hit(limit, key)
        return None
