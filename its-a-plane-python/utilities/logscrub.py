"""
logscrub.py — keep secrets and the home location out of log messages.

requests/urllib3 exception text includes the full request URL with its query
string, so a logged `{e}` can carry the Tomorrow.io/AirLabs API key and the
TEMPERATURE_LOCATION home coordinates into journald — which the web UI then
serves to anyone on the LAN via /api/logs. Pass exception text through
scrub() before logging it.

Concept from c0wsaysmoo/plane-tracker-rgb-pi (_scrub_key in temperature.py),
extended to cover every secret-bearing config value and URL-encoding.
"""

from urllib.parse import quote

_SECRET_KEYS = (
    "FR24_API_KEY",
    "TOMORROW_API_KEY",
    "AIRLABS_API_KEY",
    "EMAIL_PASSWORD",
    "TEMPERATURE_LOCATION",   # home lat,lon — PII, not a secret, same risk
)


def scrub(text) -> str:
    """Replace configured secret/PII values (and their URL-encoded forms)
    in `text` with ***. Safe on any input; returns str(text) on failure."""
    s = str(text)
    try:
        import config as cfg
    except Exception:
        return s
    for name in _SECRET_KEYS:
        try:
            val = getattr(cfg, name, "") or ""
        except Exception:
            continue
        if not isinstance(val, str) or len(val) < 4:
            continue
        s = s.replace(val, "***")
        encoded = quote(val, safe="")
        if encoded != val:
            s = s.replace(encoded, "***")
    return s
