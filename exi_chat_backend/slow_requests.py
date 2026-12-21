"""Logs every HTTP request that takes longer than SLOW_REQUEST_SECONDS.

daphne's access log has no durations, so a request the app gave up on
(its limit is 15 s) left no trace of which endpoint was slow. This writes
one WARNING line per slow request, e.g.

    SLOW 18.42s POST /api/chats/<id>/attachments/time-capsule/ -> 201 (user 12)

which shows up in `journalctl -u exi`. Nothing about the request or the
response is changed.
"""
import logging
import time

from django.conf import settings

logger = logging.getLogger("exi.slow_requests")


class SlowRequestLogMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response
        self.threshold = float(getattr(settings, "SLOW_REQUEST_SECONDS", 3.0))

    def __call__(self, request):
        started = time.monotonic()
        response = self.get_response(request)
        elapsed = time.monotonic() - started
        if elapsed >= self.threshold:
            user = getattr(request, "user", None)
            user_id = getattr(user, "id", None) if getattr(user, "is_authenticated", False) else None
            logger.warning(
                "SLOW %.2fs %s %s -> %s (user %s)",
                elapsed,
                request.method,
                request.path,
                getattr(response, "status_code", "?"),
                user_id,
            )
        return response
