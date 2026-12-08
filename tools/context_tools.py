"""Extract bounded, source-linked log evidence with standard Python."""
import argparse
import hashlib
import json
from pathlib import Path
import re

DEFAULT_PATTERN = r"\b(?:ERROR|FATAL|CRITICAL|PANIC|TRACEBACK)\b"
MAX_BYTES = 32 * 1024 * 1024

def extract(path, *, before=2, after=2, max_chars=12000):
    if not 0 <= before <= 20 or not 0 <= after <= 20 or not 100 <= max_chars <= 50000:
        raise ValueError("Invalid context limits")
    path = Path(path)
    with path.open("rb") as file:
        raw = file.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError("Log exceeds 32 MiB; provide an explicit segment")
    lines = raw.decode("utf-8-sig").splitlines()
    matches = [num for num, line in enumerate(lines) if re.search(DEFAULT_PATTERN, line, re.I)]
    # Required lines are offered first so context cannot displace later errors.
    seen = set()
    selected = []
    remaining = max_chars
    def add(num):
        nonlocal remaining
        if num in seen:
            return
        rendered = f"{num + 1}: {lines[num]}"
        if len(rendered) + 1 <= remaining:
            remaining -= len(rendered) + 1
            seen.add(num)
            selected.append((num, rendered))
    for num in matches:
        add(num)
    covered = sum(num in seen for num in matches)
    for num in matches:
        for index in range(max(0, num - before), min(len(lines), num + after + 1)):
            add(index)
    return {"source": str(path), "sha256": hashlib.sha256(raw).hexdigest(), "input_bytes": len(raw),
            "matching_lines": len(matches), "included_matches": covered,
            "omitted_matches": len(matches) - covered,
            "excerpt": "\n".join(rendered for _, rendered in sorted(selected))}

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path)
    parser.add_argument("--before", type=int, default=2)
    parser.add_argument("--after", type=int, default=2)
    parser.add_argument("--max-chars", type=int, default=12000)
    args = parser.parse_args()
    try:
        print(json.dumps(extract(**vars(args)), ensure_ascii=True, indent=2))
    except (OSError, ValueError) as error:
        parser.exit(1, f"{type(error).__name__}: {error}\n")

if __name__ == "__main__":
    main()
