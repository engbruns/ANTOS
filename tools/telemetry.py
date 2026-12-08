"""Import documented CLI or App Server metadata from selected JSONL captures."""
import argparse
import hashlib
import json
from pathlib import Path

import runtime

MAX_FILE = 128 * 1024 * 1024
FIELDS = ("input", "output", "cached")
CLI_FIELDS = ("input_tokens", "output_tokens", "cached_input_tokens")
APP_FIELDS = ("inputTokens", "outputTokens", "cachedInputTokens")

def measured(value):
    return value if type(value) is int and value >= 0 else None

def counters(raw, fields):
    source = raw if isinstance(raw, dict) else {}
    return {key: measured(source.get(field)) for key, field in zip(FIELDS, fields)}

def delta(after, before):
    if before is None:
        return {key: None for key in FIELDS}
    return {key: after[key] - before[key] if after[key] is not None and before[key] is not None
            and after[key] >= before[key] else None for key in FIELDS}

def evidence(source, thread, turn):
    return hashlib.sha256(f"{source}\0{thread}\0{turn}".encode("utf-8")).hexdigest()

def store(db, source, requested, reported, thread, turn, metrics, success):
    return runtime.record(
        db, requested or reported or "unknown", "native-turn", None, metrics["input"], metrics["output"],
        success, source=source, requested_model=requested, reported_model=reported,
        cached_input_tokens=metrics["cached"], evidence_key=evidence(source, thread, turn),
    )

def import_events(db, path, source, requested_model=None):
    is_cli = source == "cli"
    if source not in ("cli", "app-server"):
        raise ValueError("Unsupported telemetry source")
    path = Path(path)
    if path.stat().st_size > MAX_FILE:
        raise ValueError("Capture exceeds the 128 MiB import limit")
    thread = None
    ordinal = 0
    totals = {}
    finished = set()
    turns = {}
    stats = {"added": 0, "duplicates": 0, "invalid_lines": 0, "completed": 0, "known_usage": 0}
    def add(thread_id, turn_id, metrics, success, reported=None):
        stats["completed"] += 1
        stats["known_usage"] += int(any(val is not None for val in metrics.values()))
        row = store(db, "codex-" + ("cli-json" if is_cli else "app-server"), requested_model, reported,
                    thread_id, turn_id, metrics, success)
        stats["added" if row else "duplicates"] += 1

    with path.open(encoding="utf-8-sig") as file:
        for line in file:
            if len(line) > 4_000_000:
                stats["invalid_lines"] += 1
                continue
            try:
                event = json.loads(line)
            except ValueError:
                stats["invalid_lines"] += 1
                continue
            if not isinstance(event, dict):
                continue
            if is_cli:
                kind = event.get("type")
                if kind == "thread.started":
                    thread = event.get("thread_id")
                    ordinal = 0
                elif kind == "turn.started":
                    ordinal += 1
                elif thread and ordinal and kind in ("turn.completed", "turn.failed"):
                    add(thread, ordinal, counters(event.get("usage"), CLI_FIELDS), kind == "turn.completed")
                continue
            kind = event.get("method")
            params = event.get("params")
            if not isinstance(params, dict):
                continue
            thread_id = params.get("threadId")
            turn = params.get("turn")
            turn_id = (turn.get("id") if isinstance(turn, dict) else None) or params.get("turnId")
            if not isinstance(thread_id, str) or not isinstance(turn_id, str):
                continue
            identity = (thread_id, turn_id)
            if identity in finished:
                continue
            data = turns.setdefault(identity, {})
            if kind == "thread/tokenUsage/updated":
                raw = params.get("tokenUsage")
                if isinstance(raw, dict):
                    data["total"] = counters(raw.get("total"), APP_FIELDS)
                    if "initial_total" not in data:
                        data["initial_total"] = data["total"]
                        data["initial_last"] = counters(raw.get("last"), APP_FIELDS)
            elif kind == "model/rerouted" and isinstance(params.get("toModel"), str):
                data["reported"] = params["toModel"]
            elif kind == "turn/completed":
                last = data.get("total")
                prior = totals.get(thread_id)
                if last is None:
                    metrics = counters(None, APP_FIELDS)
                    # A missing snapshot makes the previous offset unsafe.
                    totals.pop(thread_id, None)
                elif prior is None:
                    initial_total = data.get("initial_total") or {}
                    initial_last = data.get("initial_last") or {}
                    metrics = {key: last[key] if initial_total.get(key) is not None
                               and initial_total[key] == initial_last.get(key) else None for key in FIELDS}
                    totals[thread_id] = last
                else:
                    metrics = delta(last, prior)
                    totals[thread_id] = last
                status = turn.get("status") if isinstance(turn, dict) else None
                add(thread_id, turn_id, metrics, status == "completed", data.get("reported"))
                finished.add(identity)
                turns.pop(identity, None)
    return stats

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path)
    parser.add_argument("--source", choices=("cli", "app-server"), required=True)
    parser.add_argument("--requested-model")
    parser.add_argument("--db", type=Path, default=runtime.DEFAULT_DB)
    args = parser.parse_args()
    with runtime.open_db(args.db) as db:
        data = import_events(db, args.path, args.source, args.requested_model)
    print(json.dumps(data, ensure_ascii=True, indent=2))

if __name__ == "__main__":
    main()
