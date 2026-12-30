#!/usr/bin/env python3
"""Print the cloud-environment setup-script block for the usage hook.

  python3 hook/make_cloud_setup.py > /tmp/usage-hook-setup.sh

Paste the output into the environment's setup script (claude.ai > Code >
environment settings). The block is self-contained because the cloud
sessions run in other repos and this repo is private: it carries
usage_hook.py, install.py and shared/secret-patterns.json inline, and runs
the installer in placeholder-key mode. No secrets are in it: the cloud
proxy swaps the placeholder x-ingest-key for the env's network secret.

Generated from the files on disk rather than committed, so the block never
drifts from the hook or the shared patterns. Re-generate and re-paste after
either changes.
"""

import argparse
import hashlib
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_PATTERNS = os.path.join(HERE, os.pardir, "shared", "secret-patterns.json")
DEFAULT_ENDPOINT = "https://your-project-ref.supabase.co/functions/v1/ingest"


def heredoc(dest, content, tag):
    if ("\n%s\n" % tag) in ("\n" + content + "\n"):
        raise SystemExit("delimiter collision in %s" % dest)
    if not content.endswith("\n"):
        content += "\n"
    return "cat > \"$_uh_tmp/%s\" <<'%s'\n%s%s\n" % (dest, tag, content, tag)


def build(patterns_path, endpoint):
    files = []
    for name, p in (("usage_hook.py", os.path.join(HERE, "usage_hook.py")),
                    ("install.py", os.path.join(HERE, "install.py")),
                    ("secret-patterns.json", patterns_path)):
        with open(p, "r", encoding="utf-8") as f:
            files.append((name, f.read()))
    digest = hashlib.sha256("".join(c for _, c in files).encode("utf-8")).hexdigest()[:12]
    tag = "USAGE_HOOK_EOF_%s" % digest
    out = [
        "# --- Claude usage hook (claude-usage-dashboard ticket #3, build %s) ---" % digest,
        "# Installs the Stop / PreCompact / SessionEnd hook into ~/.claude/settings.json.",
        "# No secrets here: the proxy injects this env's x-ingest-key network secret.",
        "# Never fails the setup script.",
        "(",
        "set -e",
        "command -v python3 >/dev/null 2>&1 || { echo 'usage hook: python3 not found, skipped'; exit 0; }",
        "_uh_tmp=\"$(mktemp -d)\"",
        "trap 'rm -rf \"$_uh_tmp\"' EXIT",
    ]
    for name, content in files:
        out.append(heredoc(name, content, tag).rstrip("\n"))
    out += [
        "python3 \"$_uh_tmp/install.py\" --mode placeholder --endpoint '%s' --patterns \"$_uh_tmp/secret-patterns.json\"" % endpoint,
        ") || echo 'usage hook: install failed (setup continues)'",
        "# --- end Claude usage hook ---",
    ]
    return "\n".join(out) + "\n"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--patterns", default=DEFAULT_PATTERNS)
    ap.add_argument("--endpoint", default=DEFAULT_ENDPOINT)
    a = ap.parse_args()
    if not os.path.isfile(a.patterns):
        raise SystemExit("secret patterns not found at %s" % a.patterns)
    sys.stdout.write(build(a.patterns, a.endpoint))


if __name__ == "__main__":
    main()
