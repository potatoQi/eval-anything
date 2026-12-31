from urllib.parse import urlencode

SEARCH_URL = "https://api.search.brave.com/res/v1/web/search"


def request(http, action, value, key, **options):
    return http.request(
        "GET",
        SEARCH_URL + "?" + urlencode({"q": value, "count": 5}),
        headers={"X-Subscription-Token": key, "Accept": "application/json"},
        **options,
    )


def failure(data):
    error = data.get("error")
    if isinstance(error, dict):
        code = error.get("code")
        if code == "QUOTA_LIMITED":
            return "quota"
        if code in ("SUBSCRIPTION_TOKEN_INVALID", "SUBSCRIPTION_TOKEN_EXPIRED"):
            return "auth"


def result(action, data):
    web = data.get("web")
    if web is None and "query" in data:
        return []
    return web.get("results") if isinstance(web, dict) else None
