"""Bound retries across all keys, with no vendor diagnostics passed to the sandbox."""

import json
import time
from email.utils import parsedate_to_datetime

import urllib3

from . import brave, serper
from .diagnostics import response_reason, transport_reason

PROVIDERS = {"brave": brave, "serper": serper}


def retry_delay(value, attempt):
    if value:
        try:
            if value.isdigit():
                return int(value)
            return max(0, parsedate_to_datetime(value).timestamp() - time.time())
        except (ValueError, TypeError, OverflowError):
            pass
    return 2**attempt


def decode(provider, action, reply, event):
    try:
        data = json.loads(reply.data)
    except (ValueError, TypeError):
        data = None
    if not isinstance(data, dict):
        data = None
    status, body = outcome(provider, action, reply.status, data or {})
    if status != 200:
        event.setdefault("upstream_failures", []).append(
            {"status": reply.status, "reason": response_reason(data, body)}
        )
    return status, body


def outcome(provider, action, status, data):
    if status == 200:
        result = provider.result(action, data)
        if action == "search" and isinstance(result, list):
            rows = [
                {
                    k: row[k] if isinstance(row.get(k), str) else ""
                    for k in ("title", "url", "description")
                }
                for row in result
                if isinstance(row, dict) and isinstance(row.get("url"), str) and row["url"]
            ]
            if rows or not result:
                return 200, rows[:5]
        if action == "fetch" and result:
            return 200, result
        # A paid 200 with unusable content must not repeatedly consume credits.
        return 422, "unreadable"
    if status == 402:
        return 402, "quota"
    if status == 401:
        return 401, "auth"
    if status in (400, 403, 429) and (reason := provider.failure(data)):
        return (402 if reason == "quota" else 401), reason
    if status in (408, 409, 429) or 500 <= status < 600:
        return status, "rate_limit" if status == 429 else "transient"
    return (status if 400 <= status < 500 else 502), "rejected"


def forward(http, pool, action, value, event):
    provider = PROVIDERS[pool.provider]
    timeout = 10 if action == "search" else 30
    deadline = time.monotonic() + timeout * 4
    retries = 0
    while True:
        index, key = pool.current()
        if key is None:
            return 402, "no_available_keys"
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return 504, "deadline"
        event["attempts"] += 1
        try:
            reply = provider.request(
                http,
                action,
                value,
                key,
                retries=False,
                redirect=False,
                timeout=urllib3.Timeout(total=min(timeout, remaining)),
            )
            status, body = decode(provider, action, reply, event)
            wait = reply.headers.get("Retry-After")
        except urllib3.exceptions.HTTPError as exc:
            event.setdefault("upstream_failures", []).append(
                {"status": None, "reason": transport_reason(exc)}
            )
            status, body, wait = 502, "connection", None
        if status in (401, 402):
            event["key_rotations"] += int(pool.retire(index, body))
            if pool.current()[1] is None:
                return status, body
            continue
        if status == 200 or body not in ("connection", "rate_limit", "transient") or retries >= 2:
            return status, body
        if pool.current()[0] != index:
            continue
        delay = retry_delay(wait, retries)
        if delay >= deadline - time.monotonic():
            return status, body
        time.sleep(delay)
        retries += 1
        event["retries"] = retries
