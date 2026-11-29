#!/usr/bin/env python3
"""Deploy the server bridge from this Mac.

  server_deploy.py push --app-id cli_x [--bot-name N] [--input-open] [--frontdesk-node NODE] [--host NODE] [--dry-run]
      the router code (every router/*.py except config.py and asr_local.py, plus SERVER_ROUTER.md and, when present,
      SERVER_ROUTER.local.md and clusters.json; no other *.local.md; and the group avatars from assets/avatars/) and
      a config.py rendered here (server_bridge.render_config: nothing secret) go to
      ~/.local/share/lark-bridge-server/router/ on the server. /home is shared, so one push serves every node.
      Replaced files are kept in router/.prev-<time>/.
  server_deploy.py keepalive [--hosts NODE,NODE,...] [--no-cron]
      on each node: its headless herdr server if needed, a tab running the restart loop (unless the bridge already
      runs there), and once an "@reboot" crontab line (existing entries are kept as they are and only counted).

Everything travels on ssh stdin with the usual constant command line (remote.command; the payload is
server_install.py instead of remote_agent.py). No credentials are sent: the App Secret is already on the server
(server_bot_setup.py).
"""
import argparse
import hashlib
import io
import json
import subprocess
import sys
import tarfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import common  # noqa: E402
import remote  # noqa: E402
import server_bot_setup  # noqa: E402
import server_bridge  # noqa: E402
import server_frontdesk_exec  # noqa: E402

INSTALLER = HERE / "server_install.py"
EXTRA = ("SERVER_ROUTER.md", "SERVER_ROUTER.local.md", "clusters.json")
SKIP = {"config.py", "asr_local.py", server_frontdesk_exec.MANIFEST_NAME}  # never pulled from source tree
# group avatars (group_style.py): repo assets/avatars/<name> -> flat avatar_<name> in the bundle
ASSETS = {f"avatar_{n}": Path("assets") / "avatars" / n for n in ("claude.png", "codex.png", "gemini.png")}


def _source(here: Path, name: str) -> Path:
    return here.parent / ASSETS[name] if name in ASSETS else here / name


def bundle_files(here: Path = HERE):
    names = sorted(p.name for p in here.glob("*.py") if p.is_file() and p.name not in SKIP)
    return names + [n for n in EXTRA if n not in SKIP and (here / n).is_file()] \
        + [n for n in ASSETS if _source(here, n).is_file()]


def bundle(here: Path = HERE, *, frontdesk_manifest):
    """-> (names, tar bytes): flat, regular files only, fixed metadata, always including the generated manifest."""
    if not isinstance(frontdesk_manifest, dict):
        raise ValueError("frontdesk_manifest_required")
    manifest_bytes = server_frontdesk_exec.canonical_manifest_bytes(frontdesk_manifest)
    source_names = bundle_files(here)
    manifest_name = server_frontdesk_exec.MANIFEST_NAME
    if manifest_name in source_names:
        raise ValueError("duplicate_manifest_name")
    names = list(source_names) + [manifest_name]
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for name in source_names:
            data = _source(here, name).read_bytes()
            info = tarfile.TarInfo(name)
            info.size, info.mode, info.mtime = len(data), 0o600, 0
            tar.addfile(info, io.BytesIO(data))
        minfo = tarfile.TarInfo(manifest_name)
        minfo.size, minfo.mode, minfo.mtime = len(manifest_bytes), 0o600, 0
        tar.addfile(minfo, io.BytesIO(manifest_bytes))
    return names, buf.getvalue()


def _call(host: str, hello: dict, tail: bytes = b"", run=subprocess.run, timeout=180) -> dict:
    target = server_bot_setup.SERVER_SSH.get(host)
    if not target:
        return {"ok": False, "reason": f"unknown_host:{host}"}
    body = remote.payload(INSTALLER.read_bytes()) + (json.dumps(hello, ensure_ascii=False) + "\n").encode() + tail
    try:
        res = run(remote.command(target), input=body, capture_output=True, timeout=timeout,
                  start_new_session=remote.SSH_OWN_SESSION)
    except subprocess.TimeoutExpired:
        return {"ok": False, "reason": "ssh_timeout"}
    for raw in res.stdout.decode("utf-8", "replace").splitlines():
        try:
            ev = json.loads(raw)
        except ValueError:
            continue
        if isinstance(ev, dict) and ev.get("ev") == "result":
            return {k: v for k, v in ev.items() if k != "ev"}
    kind, line = remote.classify(res.returncode, res.stderr.decode("utf-8", "replace"))
    return {"ok": False, "reason": f"gate:{kind}" if kind else "no_result", "line": common.redact(line)[:200]}


def push(app_id, host="", bot_name="", input_open=False, frontdesk_node="", run=subprocess.run,
         dry_run=False) -> dict:
    host = host or server_bot_setup.DEFAULT_HOST
    config_text, manifest = server_bridge.render_config(app_id, server_bridge.CLUSTER_NODES, bot_name,
                                                        input_default=input_open, frontdesk_node=frontdesk_node,
                                                        with_manifest=True)
    names, blob = bundle(frontdesk_manifest=manifest)
    hello = {"mode": "install", "files": names, "tar_len": len(blob),
             "tar_sha256": hashlib.sha256(blob).hexdigest(), "config": config_text}
    if dry_run:
        return {"ok": True, "dry_run": True, "files": names, "bytes": len(blob), "config": config_text,
                "manifest": manifest}
    return _call(host, hello, blob, run=run)


def keepalive(hosts, cron=True, run=subprocess.run) -> dict:
    return {h: _call(h, {"mode": "keepalive", "cron": cron}, run=run, timeout=120) for h in hosts}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("push")
    p.add_argument("--app-id", required=True)
    p.add_argument("--bot-name", default="")
    p.add_argument("--input-open", action="store_true", help="服务器上的群一开始就能派活（默认只出不进）")
    p.add_argument("--frontdesk-node", default="", choices=[""] + sorted(server_bridge.CLUSTER_NODES))
    p.add_argument("--host", default=server_bot_setup.DEFAULT_HOST, choices=sorted(server_bot_setup.SERVER_SSH))
    p.add_argument("--dry-run", action="store_true")
    k = sub.add_parser("keepalive")
    k.add_argument("--hosts", default=",".join(sorted(server_bot_setup.SERVER_SSH)))
    k.add_argument("--no-cron", action="store_true")
    a = ap.parse_args(argv)
    if a.cmd == "push":
        res = push(a.app_id, a.host, a.bot_name, a.input_open, a.frontdesk_node, dry_run=a.dry_run)
        if a.dry_run:
            print(f"要推的文件 {len(res['files'])} 个，共 {res['bytes']} 字节：{' '.join(res['files'])}")
            print("frontdesk-exec.json：\n" + json.dumps(res["manifest"], ensure_ascii=False, sort_keys=True, indent=2))
            print("config.py：\n" + res["config"])
            return 0
        print(json.dumps(res, ensure_ascii=False))
        return 0 if res.get("ok") else 1
    hosts = [h.strip() for h in a.hosts.split(",") if h.strip()]
    res = keepalive(hosts, cron=not a.no_cron)
    print(json.dumps(res, ensure_ascii=False, indent=1))
    return 0 if all(r.get("ok") for r in res.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
