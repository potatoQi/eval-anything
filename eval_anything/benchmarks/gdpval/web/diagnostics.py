"""Only fixed diagnostic labels may cross from upstream errors into the journal."""

import re

from urllib3 import exceptions

# These are hints reported by the provider, never inputs to the retry policy.
_HINTS = (
    ("captcha", r"captcha|recaptcha"),
    ("blocked", r"access denied|forbidden|blocked|robots\.txt|bot protection"),
    ("dns", r"enotfound|eai again|dns|name resolution"),
    ("tls", r"tls|ssl|certificate"),
    ("timeout", r"timeout|timed out|etimedout"),
    ("connection", r"econnreset|econnrefused|connection (?:refused|reset)"),
    ("invalid_url", r"invalid url|url is invalid|malformed url"),
    ("not_found", r"not found|page does not exist"),
    ("rate_limit", r"too many requests|rate limit(?:ed)?"),
)


def response_reason(data, error):
    if error in ("quota", "auth", "rate_limit"):
        return error
    if data is None:
        return "invalid_response"
    if error == "unreadable":
        return "unreadable"
    # Never copy even a short code or message. Both can echo arbitrary input.
    nested = data.get("error")
    fields = [data.get("code"), data.get("message")]
    if isinstance(nested, dict):
        fields = [nested.get("code"), nested.get("message"), *fields]
    else:
        fields.append(nested)
    for field in fields:
        if isinstance(field, str):
            text = re.sub(r"https?://\S+", " ", field[:512].lower())
            text = re.sub(r"[_\s-]+", " ", text)
            for label, pattern in _HINTS:
                if re.search(r"\b(?:" + pattern + r")\b", text):
                    return label
    return "unclassified"


def transport_reason(exc):
    for kind, label in (
        (exceptions.ProxyError, "proxy"),
        (exceptions.NameResolutionError, "dns"),
        (exceptions.NewConnectionError, "connect"),
        (exceptions.ReadTimeoutError, "read_timeout"),
        (exceptions.ConnectTimeoutError, "connect_timeout"),
        (exceptions.TimeoutError, "timeout"),
        (exceptions.SSLError, "tls"),
        (exceptions.ProtocolError, "protocol"),
    ):
        if isinstance(exc, kind):
            return label
    return "connection"
