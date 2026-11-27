#!/usr/bin/env python3
"""Read-only installation checks; never executes Claude or imports its config.

Only local CLI version/help calls are used. No messages, authentication changes,
live pane enumeration, service startup, or configuration evaluation take place.
"""
import argparse
import ast
import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REQUIRED_COMMANDS = [
    ["workspace", "list"], ["agent", "list"], ["agent", "get"],
    ["agent", "prompt"], ["agent", "send-keys"], ["agent", "read"],
    ["pane", "process-info"], ["tab", "create"], ["agent", "start"],
]


def _home_path(node):
    """The one non-literal form the config template uses: str(Path.home() / "a" / "b") (or without str()).
    Worked out without running anything; any other expression -> None."""
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "str" and len(node.args) == 1:
        node = node.args[0]
    parts = []
    while isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        if not (isinstance(node.right, ast.Constant) and isinstance(node.right.value, str)):
            return None
        parts.insert(0, node.right.value)
        node = node.left
    is_home = (isinstance(node, ast.Call) and not node.args and isinstance(node.func, ast.Attribute)
               and node.func.attr == "home" and isinstance(node.func.value, ast.Name) and node.func.value.id == "Path")
    return str(Path.home().joinpath(*parts)) if is_home else None


def literal_settings(path):
    values = {}
    tree = ast.parse(Path(path).read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
            if isinstance(target, ast.Name):
                try:
                    values[target.id] = ast.literal_eval(node.value)
                except (ValueError, TypeError):
                    home = _home_path(node.value)
                    if home is not None:
                        values[target.id] = home
    return values


PLACEHOLDER_MARKS = ("xxxx", "example", "<", "your_")  # template values that must never pass as filled in


MISSING_CONFIG = "router/config.py (copy router/config.example.py and fill it in)"


def configuration_gaps(path):
    if not Path(path).is_file():  # a fresh clone: only the template exists
        return [MISSING_CONFIG]
    values = literal_settings(path)
    gaps = []
    for key, prefix in [("APP_ID", "cli_"), ("USER_OPEN_ID", "ou_")]:
        value = values.get(key)
        if (not isinstance(value, str) or not value.startswith(prefix)
                or any(m in value.lower() for m in PLACEHOLDER_MARKS) or len(value) <= len(prefix)):
            gaps.append(key)
    for key in ["LARK_PROFILE", "LARK_CONFIG_DIR"]:
        if not isinstance(values.get(key), str) or not values[key].strip():
            gaps.append(key)
    return gaps


def command_check(argv):
    try:
        result = subprocess.run(argv, capture_output=True, text=True, timeout=10)
        return {"ok": result.returncode == 0, "exit_code": result.returncode}
    except (OSError, subprocess.TimeoutExpired):
        return {"ok": False, "exit_code": None}


def check(root=ROOT, platform=None):
    """platform "linux": a Linux-only machine runs the server bridge, so the Mac's router/config.py is not asked for
    (install.py --platform linux --check reports that install); default: this machine's."""
    platform = platform or ("mac" if sys.platform == "darwin" else "linux" if sys.platform.startswith("linux")
                            else "other")
    checks = []
    paths = {name: shutil.which(name) for name in ["herdr", "lark-cli", "python3", "ffmpeg"]}
    checks.append({"check": "python_3_9_or_newer", "ok": sys.version_info >= (3, 9)})
    for name in ["herdr", "lark-cli"]:
        checks.append({"check": name + "_available", "ok": bool(paths[name])})
    for args in REQUIRED_COMMANDS:
        if paths["herdr"]:
            checks.append({"check": "herdr " + " ".join(args),
                           **command_check([paths["herdr"], *args, "--help"])})
    manifest_file = root / "vendor/upstream-files.sha256.json"
    if manifest_file.is_file() and (root / "upstream").is_dir():  # optional pinned reference files; not in every copy
        manifest = json.loads(manifest_file.read_text())
        intact = all((root / "upstream" / p).is_file()
                     and hashlib.sha256((root / "upstream" / p).read_bytes()).hexdigest() == sha
                     for p, sha in manifest.items())
        checks.append({"check": "upstream_files_unchanged", "ok": intact})
    else:
        checks.append({"check": "upstream_files_unchanged", "ok": True, "skipped": "no vendor/ or upstream/ here"})
    gaps = configuration_gaps(root / "router/config.py") if platform != "linux" else []
    return {
        "platform": platform,
        "local_prerequisites_ok": all(c["ok"] for c in checks),
        "checks": checks,
        "paths": paths,
        "python_version": ".".join(map(str, sys.version_info[:3])),
        "missing_bridge_fields": gaps,
        "bot_permissions_and_event_subscription": "not_checked_here_use_check-bot.sh",
        "claude_setup": "not_checked_here_run_claude_once_to_sign_in",
        "end_to_end": "not_tested",
        "group_pipeline": "implemented_router_groups_py_requires_herdr_local_json",
        "voice": "optional_not_prepared" if not paths["ffmpeg"] else "asr_not_verified",
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--require-config", action="store_true",
                        help="also fail when the bridge still has placeholders")
    parser.add_argument("--platform", choices=("mac", "linux"), default=None,
                        help="default: this machine's; linux skips the Mac's router/config.py")
    args = parser.parse_args()
    report = check(platform=args.platform)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        for item in report["checks"]:
            print(("OK  " if item["ok"] else "FAIL") + " " + item["check"])
        print("Pending bridge fields: " + (", ".join(report["missing_bridge_fields"]) or "none")
              + ("" if report["platform"] != "linux" else " (Linux: see python3 install.py --platform linux --check)"))
        print("Claude setup: not checked here (this check runs no Claude command); sign in to Claude Code once yourself.")
        print("Use check-bot.sh for live bot metadata; group integration and end-to-end delivery are not checked here.")
    sys.exit(0 if report["local_prerequisites_ok"] and
             (not args.require_config or not report["missing_bridge_fields"]) else 1)


if __name__ == "__main__":
    main()
