"""Error, trace and log reporting to Sentry.

Off unless SENTRY_DSN is set, so local runs send nothing.
recall holds personal notes, so nothing from them is collected: no request or
response bodies, no query strings, no headers or cookies, no MCP tool or model
inputs and outputs, no database query data and no local variables in stack
frames. Errors, span names and timings, and WARNING+ log lines are sent.
"""

from __future__ import annotations

import logging
import os

_OFF = {"mode": "off"}


def init_sentry() -> bool:
    """Start Sentry if SENTRY_DSN is set. Returns whether it started."""
    dsn = os.environ.get("SENTRY_DSN", "").strip()
    if not dsn:
        return False
    import sentry_sdk
    from sentry_sdk.integrations.logging import LoggingIntegration

    sentry_sdk.init(
        dsn=dsn,
        release=os.environ.get("RELEASE") or None,
        environment="production",
        traces_sample_rate=1.0,
        max_request_body_size="never",
        data_collection={
            "user_info": False,
            "cookies": _OFF,
            "http_headers": {"request": _OFF},
            "http_bodies": [],
            "url_query_params": _OFF,
            "gen_ai": {"inputs": False, "outputs": False},
            "mcp": {"inputs": False, "outputs": False},
            "database_query_data": False,
            "stack_frame_variables": False,
        },
        integrations=[LoggingIntegration(level=logging.WARNING, event_level=logging.ERROR)],
    )
    return True
