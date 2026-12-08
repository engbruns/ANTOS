"""Explicit, credential-free adapters for verified loopback endpoints."""
import ipaddress
import json
import re
import urllib.error
import urllib.request
from urllib.parse import urlsplit

DEFAULTS = {
    "ollama": "http://127.0.0.1:11434",
    "lmstudio": "http://127.0.0.1:1234",
    "local-openai": "http://127.0.0.1:8080",
}
MODEL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}")

class RejectRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None

def base(provider, value=None):
    if provider not in DEFAULTS:
        raise ValueError("Unsupported local provider")
    parsed = urlsplit(value or DEFAULTS[provider])
    if (parsed.scheme != "http" or parsed.username is not None or parsed.password is not None
            or parsed.query or parsed.fragment or parsed.path not in ("", "/", "/v1", "/v1/")):
        raise ValueError("Use a local HTTP loopback origin with an optional /v1 suffix")
    hostname = parsed.hostname
    if hostname == "localhost":
        hostname = "127.0.0.1"
    try:
        address = ipaddress.ip_address(hostname)
        port = parsed.port
    except ValueError as error:
        raise ValueError("Only a literal loopback address is accepted") from error
    if not address.is_loopback or not port:
        raise ValueError("Only a loopback address and explicit port are accepted")
    host = f"[{address}]" if address.version == 6 else str(address)
    return f"http://{host}:{port}"

def request(url, payload=None, timeout=5):
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        url, data=body, headers={"Accept": "application/json", "Content-Type": "application/json"}
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), RejectRedirect())
    with opener.open(req, timeout=timeout) as response:
        return json.load(response)

def model_filter(name):
    if not isinstance(name, str) or not MODEL_NAME.fullmatch(name):
        return False
    tag = name.lower().rsplit(":", 1)[-1]
    return not (tag == "cloud" or tag.endswith("-cloud"))

def status(provider, url=None):
    try:
        endpoint = base(provider, url)
        result = request(endpoint + ("/api/tags" if provider == "ollama" else "/v1/models"))
        rows = result["models" if provider == "ollama" else "data"]
        models = []
        for item in rows:
            name = item.get("model", item.get("name")) if provider == "ollama" else item.get("id")
            if model_filter(name) and not item.get("remote_host") and not item.get("remote_model"):
                models.append(name)
        return {"available": True, "models": sorted(set(models)), "url": endpoint}
    except (OSError, ValueError, TypeError, KeyError) as error:
        return {"available": False, "models": [], "error": type(error).__name__}

def usage_count(value):
    return value if type(value) is int and value >= 0 else None

def complete(provider, model, prompt, max_tokens, url=None):
    if not model_filter(model):
        raise ValueError("Choose an explicit local model")
    endpoint = base(provider, url)
    if provider == "ollama":
        inventory = status(provider, endpoint)
        if model not in inventory["models"] and model + ":latest" not in inventory["models"]:
            raise ValueError("The model is absent from the local Ollama inventory")
    payload = {"model": model, "messages": [{"role": "user", "content": prompt}], "stream": False}
    if provider == "ollama":
        payload["options"] = {"num_predict": max_tokens}
        raw = request(endpoint + "/api/chat", payload, timeout=120)
        content = raw["message"]["content"]
        usage = {"prompt_tokens": usage_count(raw.get("prompt_eval_count")),
                 "completion_tokens": usage_count(raw.get("eval_count"))}
    else:
        payload["max_tokens"] = max_tokens
        raw = request(endpoint + "/v1/chat/completions", payload, timeout=120)
        content = raw["choices"][0]["message"]["content"]
        metrics = raw.get("usage")
        usage = {k: usage_count(metrics.get(k)) for k in ("prompt_tokens", "completion_tokens")} if isinstance(metrics, dict) else {}
    if not isinstance(content, str) or not content.strip():
        raise ValueError("The provider returned no text")
    return {"model": raw.get("model"), "content": content,
            "usage": usage if any(value is not None for value in usage.values()) else None}
