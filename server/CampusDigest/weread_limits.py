"""Observe the responses already received by the public-account collector."""

import json
import logging
import re
from email.utils import parsedate_to_datetime
from math import ceil
from threading import Lock
from time import time


WEREAD_ROUND_SECONDS = 60
WEREAD_REQUEST_GAP = 5
WEREAD_MAINTENANCE_SECONDS = 5 * 60
COLLECTION_CADENCE = {
    "collection_interval_seconds": WEREAD_ROUND_SECONDS,
    "collection_accounts_per_round": 2,
    "collection_request_gap_seconds": WEREAD_REQUEST_GAP,
}
_KEY = "weread:rate-limit"
_OPERATIONS = ("shelf", "articles", "reader_body", "public_body")
_CONFIRMED = {"http_429", "weread_2041", "upstream_limit"}
_SUSPECTED = {"frequency_hint", "service_retry", "repeated_403"}
_FREQUENCY_HINT = re.compile(r"(?:操作|访问|请求)(?:次数过多|太频繁|过于频繁|过频|频繁)|频率超限|请求限流|too many requests|rate[ -]limit(?:ed| exceeded)", re.I)


def frequency_hint(text):
    return isinstance(text, str) and bool(_FREQUENCY_HINT.search(text[:2048]))


def next_article_poll(state, source=None):
    deadline = state.get("next_at", 0)
    if source is not None and source == state.get("round_first_source"):
        return max(deadline, state["round_started_at"] + WEREAD_ROUND_SECONDS)
    return deadline


def record_article_request(state, source, now):
    """Reserve the slot before sending. Persisted deadlines also cover a restart between requests."""
    first = state.get("round_started_at")
    if first is None or now >= first + WEREAD_ROUND_SECONDS:
        state.update(round_started_at=now, round_first_source=source, next_at=now + WEREAD_REQUEST_GAP)
    else:
        state.pop("round_started_at")
        state.pop("round_first_source")
        # A slow second request shifts the next pair, so a rolling minute still holds at most two.
        state["next_at"] = now + WEREAD_ROUND_SECONDS - WEREAD_REQUEST_GAP


def http_error_payload(error):
    body = error.read(8192).decode("utf-8", errors="replace")
    try:
        decoded = json.loads(body)
    except ValueError:
        decoded = None
    result = {k: decoded[k] for k in ("errCode", "errMsg", "errmsg", "message")
              if isinstance(decoded, dict) and k in decoded}
    if decoded is None and frequency_hint(body):
        result["message"] = "请求频繁"
    header = (error.headers.get("Retry-After", "") if error.headers else "").strip()
    if header.isascii() and header.isdecimal() and len(header) <= 10:
        retry = int(header)
    else:
        try:
            retry = max(0, ceil(parsedate_to_datetime(header).timestamp() - time()))
        except (ValueError, TypeError, OSError, OverflowError):
            retry = 0
    if error.code == 401:
        result["errCode"] = -2012
    return {**result, "_http_status": error.code, "retryAfter": retry}


class WeReadLimits:
    def __init__(self, index):
        self.index = index
        self._lock = Lock()
        self._state = index.poll_state(_KEY)

    def retry_at(self, *, public=False):
        with self._lock:
            return max((s.get("retry_at", 0) for op, s in self._state.items() if (op == "public_body") == public), default=0)

    def observe(self, operation, payload, *, now=None, limited=False, upstream_until=0, body_ok=False):
        now = ceil(time() if now is None else now)
        interval = WEREAD_MAINTENANCE_SECONDS
        data = payload if isinstance(payload, dict) else {}
        status, code = data.get("_http_status"), str(data.get("errCode") or "")
        retry = data.get("retryAfter")
        retry = int(retry) if str(retry).isascii() and str(retry).isdecimal() and len(str(retry)) <= 10 else 0
        rows = "books" if operation == "shelf" else "reviews"
        with self._lock:
            old = self._state.get(operation, {})
            new = dict(old)
            denied = new.pop("last_denied", None)
            signal = ""
            if status == 429:
                signal = "http_429"
            elif code == "-2041" or limited:
                signal = "weread_2041" if code == "-2041" else "upstream_limit"
            elif code not in {"-2010", "-2012"} and status != 401:
                if any(frequency_hint(data.get(k)) for k in ("errMsg", "errmsg", "message")):
                    signal = "frequency_hint"
                elif status == 503 and retry:
                    signal = "service_retry"
                elif status == 403:
                    if denied is not None and interval <= now - denied <= 3 * interval:
                        signal = "repeated_403"
                    new["last_denied"] = denied if denied is not None and 0 <= now - denied < interval else now
            if signal:
                count = old["count"] if old.get("retry_at", 0) > now else min(old.get("count", 0) + 1, 5)
                delay = max(retry, min(3600, interval * 2 ** (count - 1)))
                new.update(signal=signal, count=count, observed_at=now,
                           retry_at=max(now + delay, old.get("retry_at", 0), ceil(upstream_until)))
                logging.getLogger(__name__).warning("微信读书采集退避 %s %s，最早重试时间 %s", operation, signal, new["retry_at"])
            elif (not status and code in {"", "0"} and (isinstance(data.get(rows), list) or body_ok)
                  and now >= old.get("retry_at", 0)):
                if old.get("signal"):
                    logging.getLogger(__name__).info("微信读书采集恢复 %s", operation)
                new = {"healthy": True}
            if new != old:
                state = {**self._state, operation: new}
                self.index.commit_poll(_KEY, state)
                self._state = state
            return new.get("retry_at", 0)

    def status(self):
        with self._lock:
            incidents = [(op, state) for op, state in self._state.items() if state.get("signal")]
            if not incidents:
                return {"state": "normal" if any(s.get("healthy") for s in self._state.values()) else "unobserved"}
            op, state = max(incidents, key=lambda item: (item[1]["retry_at"], item[1]["observed_at"]))
            return {"state": "limited" if state["signal"] in _CONFIRMED else "suspected", "operation": op,
                    "signal": state["signal"], "observed_at": state["observed_at"], "retry_at": state["retry_at"]}


def public_limit_status(value):
    """Bound the optional status forwarded by the admin gateway during rolling updates."""
    if not isinstance(value, dict):
        return None
    state = value.get("state")
    if state in ("normal", "unobserved"):
        return {"state": state}
    signals = _CONFIRMED if state == "limited" else _SUSPECTED if state == "suspected" else ()
    if (value.get("signal") not in tuple(signals) or value.get("operation") not in _OPERATIONS
            or any(type(value.get(k)) is not int or not 0 <= value[k] < 253402300800 for k in ("observed_at", "retry_at"))
            or value["retry_at"] < value["observed_at"]):
        return None
    return {key: value[key] for key in ("state", "operation", "signal", "observed_at", "retry_at")}
