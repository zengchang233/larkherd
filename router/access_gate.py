#!/usr/bin/env python3
"""Optional SSH access control (config.ACCESS_GATE): a site-specific helper under ssh that may refuse a connection.

Some sites put ssh behind an access-control helper (a ProxyCommand in ~/.ssh/config) that holds or refuses a
connection until the person approves it, prints one line on stderr starting with a fixed prefix, and exits with a
fixed status. The bridge never approves anything itself: it recognises the refusal, stops reconnecting that host, shows
the person the line exactly as printed, and tries exactly once more when the person says it is done ("好了").

Everything site-specific lives in the local config (config.py, never in the repository); see config.example.py:

    ACCESS_GATE = {
        "name": "SSH 访问控制",                 # how the person calls it (shown in notices)
        "prefix": "gate:",                      # the refusal line on stderr starts with this
        "refused_exit": 126,                    # exit status of a refusal (counts even without the prefix line)
        "refusals": [["approval_required", "approval required"],  # [kind, needle, needle...]: every needle
                     ...],                      #   (lowercase) in the line -> that kind; first match wins; else "refused"
        "status_command": ["gate", "status", "--json"],  # optional: prints JSON with "auth_time" (Mac links only)
        "renew_command": ["gate", "renew"],              # optional: run once when the person asks (/renew)
        "renew_words": ["/renew"],              # optional: extra DM words that ask for that renewal
        "notices": {"renew_required": "...{host}...{line}"},  # optional wording per kind, Mac groups
        "server_notices": {"renew_required": "...{gw}...{host}...{again}"},  # optional wording per kind, server DMs
        "renew_reply": "...",                   # optional: what to do after following the renew link
    }

Kinds: blocked, no_access, renew_required, approval_required, confirmation_required, signed_out, client_outdated,
refused.
Without ACCESS_GATE ssh is plain: a failed connection is an ordinary disconnect, retried with backoff.
"""
import json
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import common  # noqa: E402

KINDS = ("blocked", "no_access", "renew_required", "approval_required", "confirmation_required", "signed_out", "client_outdated",
         "refused")
DEFAULT_NAME = "SSH 访问控制"


def conf() -> dict:
    value = common.setting("ACCESS_GATE", None)
    return value if isinstance(value, dict) else {}


def configured() -> bool:
    return bool(conf().get("prefix") or conf().get("refused_exit"))


def name() -> str:
    return str(conf().get("name") or DEFAULT_NAME)


def prefix() -> str:
    return str(conf().get("prefix") or "")


def refusals() -> list:
    out = []
    for entry in conf().get("refusals") or []:
        if isinstance(entry, (list, tuple)) and len(entry) >= 2 and entry[0] in KINDS:
            out.append((entry[0], [str(n).lower() for n in entry[1:]]))
    return out


def is_refusal_line(line: str) -> bool:
    p = prefix()
    return bool(p) and line.strip().startswith(p)


def classify(returncode: int, stderr: str):
    """-> (kind, line). kind None = an ordinary disconnect (retry with backoff)."""
    lines = [ln.strip() for ln in (stderr or "").splitlines() if ln.strip()]
    if not configured():
        return None, (lines[-1] if lines else f"exit {returncode}")
    p, exit_code = prefix(), conf().get("refused_exit")
    hit = next((ln for ln in lines if p and ln.startswith(p)), None)
    if hit is None and (exit_code is None or returncode != exit_code):
        return None, (lines[-1] if lines else f"exit {returncode}")
    line = hit or (lines[-1] if lines else f"exit {returncode}")
    low = line.lower()
    for kind, needles in refusals():
        if all(n in low for n in needles):
            return kind, line
    return "refused", line


def command(op: str):
    """The configured argv for op "status" or "renew", or None."""
    cmd = conf().get({"status": "status_command", "renew": "renew_command"}.get(op, ""))
    return [str(c) for c in cmd] if isinstance(cmd, (list, tuple)) and cmd else None


def auth_time(run=subprocess.run):
    """When the person last approved / signed in (status_command's JSON "auth_time"), or None. Prints nothing."""
    cmd = command("status")
    if not cmd:
        return None
    try:
        out = run(cmd, capture_output=True, text=True, timeout=30)
        return (json.loads(out.stdout) or {}).get("auth_time")
    except (OSError, ValueError, subprocess.TimeoutExpired, AttributeError):
        return None


def notice(table: str, kind: str, default: str) -> str:
    """Configured wording for a refusal kind (table "notices" or "server_notices"), else the generic default."""
    texts = conf().get(table) or {}
    text = texts.get(kind) if isinstance(texts, dict) else None
    return str(text) if text else default


def renew_words() -> tuple:
    """DM words that ask for a renewal: "/renew", plus any the local config adds."""
    extra = conf().get("renew_words") or []
    return tuple(dict.fromkeys(["/renew"] + [str(w).lower() for w in extra if str(w).strip()]))


def renew_reply() -> str:
    return str(conf().get("renew_reply") or "按提示批准后回我「好了」，我再连一次。")
