"""Read-only inventory of an explicitly configured local FreeLLMAPI router."""
import datetime
import ipaddress
import json
import os
import re
import urllib.parse
import urllib.request

from gateway import NoRedirect

MAX_BYTES = 2 * 1024 * 1024
MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9./:_-]{0,199}")

def origin(value):
    parsed = urllib.parse.urlsplit(value)
    try:
        loopback = ipaddress.ip_address(parsed.hostname or "").is_loopback
    except ValueError:
        loopback = False
    if (parsed.scheme != "http" or not loopback or not parsed.port or parsed.username or parsed.password
            or parsed.path not in ("", "/", "/v1") or parsed.query or parsed.fragment):
        raise ValueError("Use an explicit HTTP loopback origin with a port")
    return f"http://{parsed.netloc}"

def request(base, path, key):
    req = urllib.request.Request(base + path, headers={"Accept": "application/json", "Authorization": "Bearer " + key})
    with urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect()).open(req, timeout=8) as stream:
        data = stream.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("The gateway metadata exceeds the configured limit")
    return json.loads(data)

def numeric(value):
    return value if type(value) in (float, int) and 0 <= value < 1e15 else None

def catalog(url, *, limit=20, fetch=request, key=None):
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("Select between one and 100 models")
    base = origin(url)
    key = key if key is not None else os.environ.get("FREELLMAPI_KEY", "")
    if not key:
        raise ValueError("FREELLMAPI_KEY is unavailable in this process")
    response = fetch(base, "/v1/models?execution_status=ready", key)
    data = response.get("data") if isinstance(response, dict) else None
    if not isinstance(data, list):
        raise ValueError("The gateway did not expose a compatible catalog")
    usage = None
    try:
        raw = fetch(base, "/v1/usage", key)
        if isinstance(raw, dict):
            usage = {k: raw.get(k) for k in ("month", "resetsAt", "requests", "tokens")}
    except (OSError, ValueError):
        pass
    models = []
    for item in data:
        if not isinstance(item, dict):
            continue
        name = item.get("id")
        if (not isinstance(name, str) or not MODEL.fullmatch(name) or name in {"auto", "fusion"}
                or name.startswith("auto:") or item.get("execution_status") != "ready"):
            continue
        price = item.get("pricing")
        prices = ({key: numeric(price.get(key)) for key in ("prompt", "completion")}
                  if isinstance(price, dict) else {"prompt": None, "completion": None})
        capabilities = item.get("capabilities")
        models.append({"id": name, "ready_reported": True,
                       "provider": item.get("owned_by") if isinstance(item.get("owned_by"), str) else None,
                       "context_tokens": numeric(item.get("context_length")),
                       "capabilities": capabilities if isinstance(capabilities, (list, dict)) else None,
                       "pricing": prices, "zero_price_metadata": prices == {"prompt": 0, "completion": 0},
                       "can_enable_inference_automatically": False})
    models.sort(key=lambda item: (not item["zero_price_metadata"], item["id"]))
    return {"source": "FreeLLMAPI local metadata", "observed_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "models": models[:limit], "router_usage": usage, "routing_enabled": False}
