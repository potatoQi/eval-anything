import re
from urllib.parse import urlsplit

SEARCH_URL = "https://google.serper.dev/search"
FETCH_URL = "https://scrape.serper.dev/"


def page_url(value):
    # The host connects only to Serper. Reject non-web and local-looking targets
    # before sharing the URL with an external service.
    if "\\" in value or any(ord(c) < 33 for c in value):
        raise ValueError("Invalid page URL")
    parts = urlsplit(value)
    host = (parts.hostname or "").encode("idna").decode("ascii").lower()
    if (
        parts.scheme not in ("http", "https")
        or parts.username is not None
        or parts.port not in (None, 443 if parts.scheme == "https" else 80)
        or not re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", host)
        or host.endswith(
            (".local", ".internal", ".localhost", ".invalid", ".test", ".lan", ".arpa")
        )
    ):
        raise ValueError("Expected a public web URL")
    return parts._replace(netloc=host, fragment="").geturl()


def request(http, action, value, key, **options):
    if action == "search":
        url = SEARCH_URL
        payload = {"q": value, "autocorrect": False}
    else:
        url = FETCH_URL
        payload = {"url": value, "includeMarkdown": True}
    return http.request(
        "POST",
        url,
        json=payload,
        headers={"X-API-KEY": key, "Accept": "application/json"},
        **options,
    )


def failure(data):
    message = data.get("message") or data.get("error")
    if isinstance(message, dict):
        message = message.get("message")
    if isinstance(message, str):
        message = " ".join(message.lower().split())
        if re.match(
            r"^(not enough credits|insufficient credits|out of credits|no credits left|credits exhausted)\b",
            message,
        ):
            return "quota"
        if message.rstrip(".") in (
            "invalid api key",
            "api key is invalid",
            "invalid api key provided",
        ):
            return "auth"


def result(action, data):
    if action == "fetch":
        for field in ("markdown", "text"):
            text = data.get(field)
            if isinstance(text, str) and text.strip():
                return text.strip()
        return None
    items = data.get("organic")
    if isinstance(items, list):
        return [
            {"title": row.get("title"), "url": row.get("link"), "description": row.get("snippet")}
            for row in items
            if isinstance(row, dict)
        ]
