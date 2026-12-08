"""Read documented provider quota metadata on demand without creating model calls."""
import argparse
from datetime import datetime, timezone
import io
import json
import os
import urllib.error
import urllib.request

from gateway import NoRedirect
from native_capture import open_client

def window(value):
    if not isinstance(value, dict):
        return None
    return {key: value.get(key) if type(value.get(key)) in (int, float) else None
            for key in ("usedPercent", "windowDurationMins", "resetsAt")}

def native_limits(activity=False):
    with open_client(io.StringIO(), 30) as (client, _):
        result = client.request("account/rateLimits/read", {})
        data = result.get("rateLimitsByLimitId")
        if not isinstance(data, dict) or not data:
            limit = result.get("rateLimits")
            data = {limit.get("limitId") or "codex": limit} if isinstance(limit, dict) else {}
        output = {
            key: {"primary": window(row.get("primary")), "secondary": window(row.get("secondary"))}
            for key, row in data.items() if isinstance(row, dict)
        }
        response = {"buckets": output}
        if activity:
            result = client.request("account/usage/read", {})
            summary = result.get("summary")
            response["summary"] = {
                k: summary[k] for k in ("lifetimeTokens", "peakDailyTokens", "longestRunningTurnSec")
                if isinstance(summary, dict) and type(summary.get(k)) is int
            }
        return response

def openrouter_limit(credential_lookup=os.environ.get):
    key = credential_lookup("OPENROUTER_API_KEY")
    if not key:
        raise ValueError("OPENROUTER_API_KEY unavailable")
    req = urllib.request.Request("https://openrouter.ai/api/v1/key",
                                 headers={"Authorization": "Bearer " + key, "Accept": "application/json"})
    with urllib.request.build_opener(NoRedirect()).open(req, timeout=30) as response:
        values = json.load(response)["data"]
    return {key: values.get(key) for key in ("limit", "limit_remaining", "limit_reset", "usage", "is_free_tier")}

def report(codex=False, openrouter=False, activity=False):
    output = {"codex": None, "nvidia": None, "openrouter": None,
              "measured_at": datetime.now(timezone.utc).isoformat() if codex or openrouter else None}
    errors = {}
    if codex:
        try:
            output["codex"] = native_limits(activity)
        except (OSError, ValueError, RuntimeError) as error:
            errors["codex"] = type(error).__name__
    if openrouter:
        try:
            output["openrouter"] = openrouter_limit()
        except (OSError, ValueError, KeyError) as error:
            errors["openrouter"] = type(error).__name__
    if errors:
        output["errors"] = errors
    return output

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex", action="store_true", help="Read the authenticated ChatGPT account rate limits")
    parser.add_argument("--openrouter", action="store_true", help="Use the local OpenRouter API key to read its metadata")
    parser.add_argument("--activity", action="store_true", help="Include documented Codex token activity summary")
    args = parser.parse_args()
    print(json.dumps(report(args.codex or args.activity, args.openrouter, args.activity), indent=2))

if __name__ == "__main__":
    main()
