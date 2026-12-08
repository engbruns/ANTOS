"""Explicit adapters for NVIDIA, OpenRouter and loopback inference."""
import argparse
import base64
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

import local_models

LOCAL_PROVIDERS = local_models.DEFAULTS
local_status = local_models.status

NVIDIA_URL = "https://integrate.api.nvidia.com/v1/chat/completions"
NVIDIA_MODEL = "nvidia/nemotron-3-ultra-550b-a55b"
NVIDIA_KIMI_MODEL = "moonshotai/kimi-k3.1-pro"
NVIDIA_MISTRAL_MODEL = "mistralai/mistral-large-4-1t-a52b"
NVIDIA_MODELS = {
    "nemotron": NVIDIA_MODEL,
    "kimi": NVIDIA_KIMI_MODEL,
    "mistral": NVIDIA_MISTRAL_MODEL,
    "bolt": "nvidia/nemotron-3.5-bolt-e4b",
    "lightning": "nvidia/nemotron-3.5-lightning-30b-a3b",
    "laguna": "poolside/laguna-xs-2.1",
    "minimax-flash": "minimaxai/minimax-m3.1-flash",
    "glm-flash": "z-ai/glm-5.3-flash",
    "nano-omni": "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning",
    "super-vl": "nvidia/nemotron-3.5-super-vl-120b-a12b",
    "step-5": "stepfun-ai/step-5-preview",
}
NVIDIA_IMAGE_MODELS = {
    NVIDIA_MODELS[alias]
    for alias in ("kimi", "mistral", "minimax-flash", "glm-flash", "nano-omni", "super-vl", "step-5")
}
NVIDIA_REQUEST_OPTIONS = {
    NVIDIA_KIMI_MODEL: {"reasoning_effort": "low"},
    NVIDIA_MISTRAL_MODEL: {"reasoning_effort": "none"},
    NVIDIA_MODELS["bolt"]: {"chat_template_kwargs": {"enable_thinking": False}},
    NVIDIA_MODELS["lightning"]: {"chat_template_kwargs": {"enable_thinking": False}},
    NVIDIA_MODELS["super-vl"]: {"reasoning_effort": "low"},
}
PUBLIC_NVIDIA_MODELS = {"bolt", "lightning", "laguna"}
PUBLIC_NVIDIA_MAX_CHARS = 4000
PUBLIC_NVIDIA_MAX_TOKENS = 512
MAX_IMAGE_BYTES = 5 * 1024 * 1024
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
MODEL_ID = re.compile(r"[a-zA-Z0-9][\w.-]*/[a-zA-Z0-9][\w.:/-]*", re.ASCII)
UPSTREAM_ID = re.compile(r"[a-zA-Z0-9][\w./-]*", re.ASCII)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def configured_key(name):
    if name not in {'NVIDIA_API_KEY', 'OPENROUTER_API_KEY', 'CONTEXT7_API_KEY'}:
        return None
    value = os.environ.get(name)
    if value or os.name != 'nt':
        return value
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, 'Environment') as key:
            value, kind = winreg.QueryValueEx(key, name)
    except OSError:
        return None
    return value if kind == winreg.REG_SZ and isinstance(value, str) and value.strip() else None


def magpie_base():
    url = os.environ.get('ANTOS_MAGPIE_BASE_URL', '')
    value = urlsplit(url)
    if (value.scheme != 'http' or value.hostname != '127.0.0.1' or value.port is None
            or value.username is not None or value.password is not None or value.path not in ('', '/')
            or value.query or value.fragment):
        raise ValueError('Configure the explicitly approved Magpie loopback origin')
    return 'http://127.0.0.1:' + str(value.port)


def magpie_catalog():
    origin = magpie_base()
    hello = read_api(origin + '/api/hello', direct=True)
    if hello.get('name') != 'magpie' or not isinstance(hello.get('version'), str):
        raise ValueError('The configured service did not identify as Magpie')
    results = read_api(origin + '/v1/models', 'magpie-antos', direct=True)
    return {'version': hello['version'], 'models': results['data']}


def read_api(url, key=None, *, direct=False):
    headers = {'Accept': 'application/json', 'User-Agent': 'ANTOS/6.3.2'}
    if key:
        headers['Authorization'] = 'Bearer ' + key
    handlers = [NoRedirect()]
    if direct:
        handlers.append(urllib.request.ProxyHandler({}))
    with urllib.request.build_opener(*handlers).open(urllib.request.Request(url, headers=headers), timeout=15) as response:
        data = response.read(2_000_001)
    if len(data) > 2_000_000:
        raise ValueError('Model inventory exceeds the response bound')
    return json.loads(data)


def inventory(provider, *, credential_lookup=configured_key):
    if provider in LOCAL_PROVIDERS:
        return local_status(provider)
    if provider == 'magpie':
        return magpie_catalog()
    if provider == 'nvidia':
        key = credential_lookup('NVIDIA_API_KEY')
        if not key:
            raise ValueError('NVIDIA_API_KEY is not configured')
        raw = read_api('https://integrate.api.nvidia.com/v1/models', key)
    elif provider == 'openrouter':
        raw = read_api('https://openrouter.ai/api/v1/models')
    else:
        raise ValueError('Unknown provider inventory')
    return {'models': [{key: row[key] for key in ('id', 'owned_by', 'context_length', 'pricing') if key in row}
                       for row in raw['data'] if isinstance(row, dict) and isinstance(row.get('id'), str)]}


def public_image_url(value):
    parsed = urlsplit(value)
    host = parsed.hostname or ""
    if (parsed.scheme != "https" or "." not in host or parsed.username is not None
            or parsed.password is not None or parsed.port not in (None, 443) or parsed.fragment
            or host.rstrip(".").endswith((".localhost", ".local", ".internal"))
            or re.fullmatch(r"[0-9.]+", host)):
        raise ValueError("Image URL must use a public HTTPS hostname without credentials")
    return value


def image_data_uri(filename):
    path = Path(filename)
    if not path.is_file():
        raise ValueError("Select an existing PNG or JPEG file")
    with path.open("rb") as file:
        data = file.read(MAX_IMAGE_BYTES + 1)
    if len(data) > MAX_IMAGE_BYTES:
        raise ValueError("Image file exceeds 5 MiB")
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        mime = "image/png"
    elif data.startswith(b"\xff\xd8\xff"):
        mime = "image/jpeg"
    else:
        raise ValueError("Select a PNG or JPEG image")
    return f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"

def call(prompt, approved=False, *, provider="nvidia", model=None, upstream=None,
         image_url=None, image_file=None, max_tokens=None, approved_public_nvidia=False, input_limit=50_000,
         base_url=None, credential_lookup=os.environ.get, magpie_session=None):
    if approved and approved_public_nvidia:
        raise ValueError("Choose one authorization scope")
    if not (approved or approved_public_nvidia):
        raise ValueError("Explicit authorization required")
    if type(input_limit) is not int or not 1 <= input_limit <= 4_000_000:
        raise ValueError("Invalid input limit")
    if not prompt.strip() or len(prompt) > input_limit:
        raise ValueError("Invalid input size")

    if image_url is not None and image_file is not None:
        raise ValueError("Specify one image source")
    has_image = image_url is not None or image_file is not None
    if max_tokens is None:
        max_tokens = 256 if approved_public_nvidia else 2048
    if type(max_tokens) is not int or not 1 <= max_tokens <= 8192:
        raise ValueError("Output token limit must be an integer from 1 to 8192")
    if approved_public_nvidia and (
        provider != "nvidia" or model not in PUBLIC_NVIDIA_MODELS or has_image
        or len(prompt) > PUBLIC_NVIDIA_MAX_CHARS or max_tokens > PUBLIC_NVIDIA_MAX_TOKENS
    ):
        raise ValueError("Request exceeds standing public-text authorization")
    if provider in LOCAL_PROVIDERS:
        if has_image or upstream is not None:
            raise ValueError("Loopback adapters accept text and an explicit model only")
        return local_models.complete(provider, model, prompt, max_tokens, base_url)
    if base_url is not None:
        raise ValueError("A custom endpoint is only supported for loopback providers")
    payload = {"max_tokens": max_tokens}
    if provider == "nvidia":
        model_id = NVIDIA_MODEL if model is None else NVIDIA_MODELS.get(model, model)
        if upstream is not None or model_id not in NVIDIA_MODELS.values():
            raise ValueError("Set an NVIDIA model from --list-models")
        url, key_name = NVIDIA_URL, "NVIDIA_API_KEY"
        payload["model"] = model_id
        payload["stream"] = False
        payload.update(NVIDIA_REQUEST_OPTIONS.get(model_id, {}))
    elif provider == "openrouter":
        if not MODEL_ID.fullmatch(model or "") or model.lower().startswith("openrouter/"):
            raise ValueError("An explicit OpenRouter model ID is required")
        if not UPSTREAM_ID.fullmatch(upstream or ""):
            raise ValueError("An explicit OpenRouter upstream is required")
        url, key_name = OPENROUTER_URL, "OPENROUTER_API_KEY"
        payload["model"] = model
        payload["provider"] = {"order": [upstream], "allow_fallbacks": False}
    elif provider == 'magpie':
        permitted = set(os.environ.get('ANTOS_MAGPIE_MODELS', '').split(','))
        if upstream is not None or has_image or not MODEL_ID.fullmatch(model or '') or model not in permitted:
            raise ValueError('Select an explicitly allowlisted Magpie provider/model')
        if model not in {row['id'] for row in magpie_catalog()['models']}:
            raise ValueError('The selected model is outside the live Magpie catalog')
        url, key_name = magpie_base() + '/v1/chat/completions', 'ANTOS_MAGPIE_KEY'
        payload.update(model=model, stream=False)
    else:
        raise ValueError("Unsupported provider")

    if has_image and (provider != "nvidia" or payload["model"] not in NVIDIA_IMAGE_MODELS):
        raise ValueError("This provider or model does not accept images through this gateway")
    key = 'magpie-antos' if provider == 'magpie' else credential_lookup(key_name)
    if not key:
        raise ValueError(f"{key_name} is not configured")
    content = prompt
    if has_image:
        source = public_image_url(image_url) if image_url is not None else image_data_uri(image_file)
        content = [
            {"type": "text", "text": prompt},
            {"type": "image_url", "image_url": {"url": source}},
        ]
    payload["messages"] = [{"role": "user", "content": content}]
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json", "Accept": "application/json"}
    if provider == 'magpie' and magpie_session is not None:
        if not re.fullmatch(r'antos-[a-f0-9]{32}', magpie_session):
            raise ValueError('Use a private correlation ID for Magpie')
        headers['X-Magpie-Session'] = magpie_session
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    opener = urllib.request.build_opener(NoRedirect(), urllib.request.ProxyHandler({})) if provider == 'magpie' else urllib.request.build_opener(NoRedirect())
    with opener.open(request, timeout=120) as response:
        result = json.load(response)
    content = result["choices"][0]["message"]["content"]
    if not isinstance(content, str) or not content.strip():
        raise ValueError("The provider returned no text")
    output = {"model": result.get("model"), "content": content, "usage": result.get("usage")}
    if provider == 'magpie' and magpie_session:
        output['magpie_session'] = magpie_session
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    authorization = parser.add_mutually_exclusive_group()
    authorization.add_argument("--approved-external-send", action="store_true",
                               help="Use explicit approval for this specific request")
    authorization.add_argument("--approved-public-nvidia", action="store_true",
                               help="Use standing approval for public or synthetic NVIDIA text")
    authorization.add_argument("--approved-local-call", action="store_true",
                               help="Run inference through an explicitly selected loopback backend")
    parser.add_argument("--provider", choices=("nvidia", "openrouter", "magpie", *LOCAL_PROVIDERS), default="nvidia")
    parser.add_argument("--base-url", help="Loopback backend origin")
    parser.add_argument("--doctor", action="store_true", help="Check loopback model inventories without generation")
    parser.add_argument('--inventory', action='store_true', help='Read the selected provider model inventory without generation')
    parser.add_argument("--model", help="NVIDIA alias or model ID from --list-models, or an explicit OpenRouter model ID")
    parser.add_argument("--list-models", action="store_true", help="Show the local NVIDIA catalog without making a request")
    parser.add_argument("--max-tokens", type=int, metavar="1..8192",
                        help="Output token limit (default: 2048, or 256 for public NVIDIA text)")
    parser.add_argument("--upstream", help="Explicit OpenRouter provider slug")
    image = parser.add_mutually_exclusive_group()
    image.add_argument("--image-url", help="Public HTTPS image URL for an NVIDIA vision model")
    image.add_argument("--image-file", help="Local PNG or JPEG up to 5 MiB for an NVIDIA vision model")
    parser.add_argument("--input-limit", type=int, default=50_000)
    parser.add_argument("--usage-db", type=Path)
    args = parser.parse_args()
    if not 1 <= args.input_limit <= 4_000_000: parser.error("Invalid input limit")
    if args.inventory:
        print(json.dumps(inventory(args.provider), ensure_ascii=True))
        return 0
    if args.doctor or (args.list_models and args.provider in LOCAL_PROVIDERS):
        providers = (args.provider,) if args.provider in LOCAL_PROVIDERS else tuple(LOCAL_PROVIDERS)
        if args.base_url and len(providers) != 1:
            parser.error("--base-url requires a single loopback provider")
        print(json.dumps({name: local_status(name, args.base_url) for name in providers}, ensure_ascii=True))
        return 0
    if args.list_models:
        for alias, model_id in NVIDIA_MODELS.items():
            modes = "text,image" if model_id in NVIDIA_IMAGE_MODELS else "text"
            print(f"{alias}\t{model_id}\t{modes}")
        return 0
    if args.provider in LOCAL_PROVIDERS:
        if not args.approved_local_call:
            parser.error("--approved-local-call is required for loopback inference")
    elif not (args.approved_external_send or args.approved_public_nvidia):
        parser.error("Choose an authorization scope")
    if args.approved_public_nvidia:
        consent = Path(__file__).with_name("public-nvidia-consent.flag")
        if not consent.is_file() or consent.read_text(encoding="utf-8").strip() != "granted":
            parser.error("Standing NVIDIA consent is disabled in this installation")
    started = time.monotonic()
    result = None
    try:
        result = call(
            sys.stdin.read(args.input_limit + 1), args.approved_external_send or args.approved_local_call,
            provider=args.provider, model=args.model, upstream=args.upstream,
            image_url=args.image_url, image_file=args.image_file, max_tokens=args.max_tokens,
            approved_public_nvidia=args.approved_public_nvidia, input_limit=args.input_limit, base_url=args.base_url,
        )
    except urllib.error.HTTPError as error:
        print(f"Gateway failed: HTTP {error.code}", file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError, IndexError, TypeError) as error:
        print(f"Gateway failed: {type(error).__name__}", file=sys.stderr)
        return 1
    finally:
        if args.usage_db:
            try:
                from runtime import open_db, record
                usage = (result or {}).get("usage") or {}
                reported = (result or {}).get("model")
                requested = NVIDIA_MODELS.get(args.model, args.model or NVIDIA_MODEL) if args.provider == "nvidia" else args.model
                with open_db(args.usage_db) as db:
                    record(db, args.model or NVIDIA_MODEL, "local" if args.provider in LOCAL_PROVIDERS else "external",
                           time.monotonic() - started, local_models.usage_count(usage.get("prompt_tokens")),
                           local_models.usage_count(usage.get("completion_tokens")), result is not None,
                           source=args.provider, requested_model=requested, reported_model=reported)
            except Exception as error:
                print(f"Usage recording failed: {type(error).__name__}", file=sys.stderr)
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
