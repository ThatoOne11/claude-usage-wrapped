#!/usr/bin/env python3
"""Check shared/secret-patterns.json with Python's `re`.

  python3 -I shared/check_patterns.py [path-to-patterns.json]

1. Every test vector: each `match` string is redacted exactly once and the
   secret part is gone; each `no_match` string is left alone; redacting twice
   changes nothing more.
2. Worst case: every pattern runs over 4 MiB of each `stress_fragments`
   entry repeated, and must finish in under STRESS_BUDGET_S seconds.
Exits non-zero on any failure. Uses only the standard library.
"""
import json
import os
import re
import sys
import time

STRESS_BYTES = 4 * 1024 * 1024
STRESS_BUDGET_S = 1.0


def load(path):
    with open(path, encoding="utf-8") as f:
        spec = json.load(f)
    pats = []
    for p in spec["patterns"]:
        flags = re.IGNORECASE if "i" in p["flags"] else 0
        pats.append((p, re.compile(p["regex"], flags)))
    return spec, pats


def redact(pats, text):
    count = 0
    for p, rx in pats:
        def sub(m, p=p):
            nonlocal count
            count += 1
            keep = m.group(1) if p["keep_group1"] else ""
            return (keep or "") + "[REDACTED:%s]" % p["type"]
        text = rx.sub(sub, text)
    return text, count


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    path = sys.argv[1] if len(sys.argv) > 1 else os.path.join(here, "secret-patterns.json")
    spec, pats = load(path)
    bad = 0
    for p, rx in pats:
        for v in p["tests"]["match"]:
            out, n = redact(pats, "before " + v + " after")
            m = rx.search(v)
            secret = m.group(0)[len(m.group(1)):] if p["keep_group1"] else m.group(0)
            if n != 1 or ("[REDACTED:%s]" % p["type"]) not in out or secret in out:
                print("FAIL match", p["type"], repr(v), "->", repr(out)); bad += 1
            if redact(pats, out) != (out, 0):
                print("FAIL re-redact", p["type"], repr(v)); bad += 1
        for v in p["tests"]["no_match"]:
            if rx.search(v) or redact(pats, v) != (v, 0):
                print("FAIL no_match", p["type"], repr(v)); bad += 1
    # Long real secrets are stripped whole: nothing left behind.
    long_cases = [
        ("eyJ" + "a" * 5000 + ".eyJ" + "b" * 5000 + "." + "c" * 5000, "[REDACTED:jwt]"),
        ("Bearer " + "x" * 10000, "Bearer [REDACTED:bearer]"),
        ("postgres://u:" + "p" * 300 + "@h", "postgres://u:[REDACTED:connection_string]@h"),
        ("-----BEGIN PRIVATE KEY-----" + ("A" * 64 + "\\n") * 300 + "-----END PRIVATE KEY-----", "[REDACTED:private_key]"),
    ]
    for text, want in long_cases:
        out, _ = redact(pats, text)
        if out != want:
            print("FAIL long secret", repr(want), "->", repr(out[:80])); bad += 1
    worst = 0.0
    for frag in spec["stress_fragments"]:
        text = frag * (STRESS_BYTES // len(frag) + 1)
        for p, rx in pats:
            t0 = time.perf_counter()
            rx.sub("", text)
            dt = time.perf_counter() - t0
            worst = max(worst, dt)
            if dt > STRESS_BUDGET_S:
                print("FAIL slow %.2fs" % dt, p["type"], repr(frag)); bad += 1
    print("python: %d failures; slowest pattern x 4 MiB input: %.3fs" % (bad, worst))
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
