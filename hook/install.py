#!/usr/bin/env python3
"""Install the usage hook into ~/.claude.

  python3 hook/install.py --key-stdin            # laptop: paste the key, then Ctrl-D
  python3 hook/install.py --mode placeholder     # cloud: the proxy injects x-ingest-key
  python3 hook/install.py --uninstall            # remove our hook entries (files stay)

What it does:
  * copies usage_hook.py and the shared secret patterns to ~/.claude/usage-hook/
    (dir 0700, files 0600/0700), writes config.json, and with --key-stdin the
    key to ~/.claude/usage-hook/ingest-key (0600; never printed);
  * merges Stop, PreCompact and SessionEnd entries into ~/.claude/settings.json.
    Every other key and every other hook is left as it is (cleanupPeriodDays
    included). Re-running replaces only our own entries. A backup of the old
    file is written next to it first.

Standard library only. HOME decides where it installs, so tests run it
against a temporary HOME.
"""

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_ENDPOINT = "https://your-project-ref.supabase.co/functions/v1/ingest"
DEFAULT_PATTERNS = os.path.join(HERE, os.pardir, "shared", "secret-patterns.json")
MARKER = "usage-hook/usage_hook.py"
EVENTS = ("Stop", "PreCompact", "SessionEnd")
HOOK_TIMEOUT_SECONDS = 5


def fail(msg):
    sys.stderr.write("install: %s\n" % msg)
    sys.exit(1)


def resolve_python(explicit):
    """The real interpreter binary (resolves /usr/bin/python3's xcrun shim,
    which costs ~50 ms per call and prompts for Xcode tools when they're absent)."""
    exe = explicit or sys.executable
    try:
        probe = ("import sys,fcntl,json,hashlib,urllib.request,ssl,os;"
                 "v=ssl.get_default_verify_paths();"
                 "ok=bool(ssl.create_default_context().get_ca_certs()) or bool(v.capath and os.path.isdir(v.capath) and os.listdir(v.capath));"
                 "print(sys.executable);print('certs' if ok else 'nocerts')")
        out = subprocess.run([exe, "-I", "-S", "-c", probe],
                             capture_output=True, text=True, timeout=20)
    except Exception as e:
        fail("python at %s does not run: %s" % (exe, e))
    lines = out.stdout.split()
    real = lines[0] if lines else ""
    if out.returncode != 0 or not real or not os.path.isabs(real):
        fail("python at %s does not run the hook's imports" % exe)
    if lines[-1] != "certs":
        sys.stderr.write("install: WARNING: %s has no CA certificates, so HTTPS sends will fail. "
                         "For python.org Python run 'Install Certificates.command', or pass --python /usr/bin/python3.\n" % real)
    return real


def is_ours(group):
    for h in (group or {}).get("hooks") or []:
        if isinstance(h, dict) and MARKER in str(h.get("command") or ""):
            return True
    return False


def merge_settings(settings, command):
    hooks = settings.get("hooks")
    if hooks is None:
        hooks = {}
    if not isinstance(hooks, dict):
        fail("settings.json 'hooks' is not an object; not touching it")
    for ev in EVENTS:
        groups = hooks.get(ev) or []
        if not isinstance(groups, list):
            fail("settings.json hooks.%s is not a list; not touching it" % ev)
        groups = [g for g in groups if not is_ours(g)]
        if command:
            groups.append({"hooks": [{"type": "command", "command": command, "timeout": HOOK_TIMEOUT_SECONDS}]})
        if groups:
            hooks[ev] = groups
        else:
            hooks.pop(ev, None)
    if hooks:
        settings["hooks"] = hooks
    else:
        settings.pop("hooks", None)
    return settings


def write_settings(settings_path, command):
    real = os.path.realpath(settings_path)
    existing = None
    if os.path.exists(real):
        with open(real, "r", encoding="utf-8") as f:
            raw = f.read()
        try:
            existing = json.loads(raw) if raw.strip() else {}
        except ValueError:
            fail("%s is not valid JSON; fix it first (nothing changed)" % settings_path)
        if not isinstance(existing, dict):
            fail("%s is not a JSON object; nothing changed" % settings_path)
        backup = "%s.bak-usage-hook-%s" % (real, time.strftime("%Y%m%d%H%M%S"))
        shutil.copy2(real, backup)
        os.chmod(backup, 0o600)
    else:
        os.makedirs(os.path.dirname(real), exist_ok=True)
        existing = {}
    merged = merge_settings(existing, command)
    tmp = real + ".tmp-usage-hook"
    mode = (os.stat(real).st_mode & 0o777) if os.path.exists(real) else 0o600
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(merged, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, real)


def build_command(py, dest):
    """The settings.json command. Always exits 0 with nothing on stdout; if the
    pinned interpreter has gone (e.g. a Python upgrade), it writes one line to
    hook.log instead of failing silently."""
    q_py = shlex.quote(py)
    q_hook = shlex.quote(os.path.join(dest, "usage_hook.py"))
    q_log = shlex.quote(os.path.join(dest, "hook.log"))
    return ("[ -x %(py)s ] && %(py)s -I -S %(hook)s 2>/dev/null || "
            "{ [ -x %(py)s ] || printf '%%s usage hook: pinned python %%s is missing; re-run hook/install.py\\n' "
            "\"$(date +%%Y-%%m-%%dT%%H:%%M:%%S%%z)\" %(py)s >> %(log)s; } 2>/dev/null; true"
            % {"py": q_py, "hook": q_hook, "log": q_log})


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--mode", choices=("file", "placeholder"), default="file",
                    help="file: key in ~/.claude/usage-hook/ingest-key (laptop); placeholder: cloud proxy injects it")
    ap.add_argument("--endpoint", default=DEFAULT_ENDPOINT)
    ap.add_argument("--key-stdin", action="store_true", help="read the ingest key from stdin (file mode)")
    ap.add_argument("--patterns", default=DEFAULT_PATTERNS, help="shared/secret-patterns.json")
    ap.add_argument("--python", default=None, help="interpreter for the hook (default: this one)")
    ap.add_argument("--uninstall", action="store_true")
    a = ap.parse_args(argv)

    home = os.path.expanduser("~")
    claude_dir = os.path.join(home, ".claude")
    dest = os.path.join(claude_dir, "usage-hook")
    settings_path = os.path.join(claude_dir, "settings.json")

    if a.uninstall:
        if os.path.exists(settings_path):
            write_settings(settings_path, None)
        print("Removed the usage hook entries from %s (files in %s left in place)." % (settings_path, dest))
        return 0

    if a.key_stdin and a.mode != "file":
        fail("--key-stdin only applies to --mode file")
    if not os.path.isfile(a.patterns):
        fail("secret patterns not found at %s (shared/secret-patterns.json from ticket #2)" % a.patterns)
    try:
        with open(a.patterns, "r", encoding="utf-8") as f:
            json.load(f)
    except ValueError:
        fail("secret patterns at %s are not valid JSON" % a.patterns)

    key = None
    if a.key_stdin:
        key = sys.stdin.read().strip()
        if not key or any(c.isspace() for c in key):
            fail("no key on stdin (or it contains spaces)")

    py = resolve_python(a.python)

    os.makedirs(dest, mode=0o700, exist_ok=True)
    os.chmod(dest, 0o700)
    shutil.copyfile(os.path.join(HERE, "usage_hook.py"), os.path.join(dest, "usage_hook.py"))
    os.chmod(os.path.join(dest, "usage_hook.py"), 0o700)
    shutil.copyfile(a.patterns, os.path.join(dest, "secret-patterns.json"))
    os.chmod(os.path.join(dest, "secret-patterns.json"), 0o600)

    cfg_path = os.path.join(dest, "config.json")
    cfg = {}
    if os.path.exists(cfg_path):
        try:
            with open(cfg_path, "r", encoding="utf-8") as f:
                cfg = json.load(f) or {}
        except ValueError:
            cfg = {}
    cfg.update({"endpoint": a.endpoint, "key_mode": a.mode, "enabled": True})
    fd = os.open(cfg_path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
    os.replace(cfg_path + ".tmp", cfg_path)

    key_path = os.path.join(dest, "ingest-key")
    if key:
        fd = os.open(key_path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(key + "\n")
        os.chmod(key_path + ".tmp", 0o600)
        os.replace(key_path + ".tmp", key_path)

    command = build_command(py, dest)
    write_settings(settings_path, command)

    print("Installed the usage hook for Stop, PreCompact and SessionEnd.")
    print("  settings: %s" % settings_path)
    print("  python:   %s" % py)
    print("  endpoint: %s" % a.endpoint)
    if a.mode == "file":
        print("  key:      %s" % ("saved to %s (0600)" % key_path if key else
                                 ("kept existing %s" % key_path if os.path.exists(key_path) else
                                  "MISSING: events queue locally until you add one (see the README)")))
    else:
        print("  key:      placeholder; the cloud proxy injects x-ingest-key")
    return 0


if __name__ == "__main__":
    sys.exit(main())
