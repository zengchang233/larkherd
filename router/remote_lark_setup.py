#!/usr/bin/env python3
"""One-time setup so the remote hosts fetch pictures from Lark themselves (the bytes never pass through this machine).

Stores the bridge bot's app id and App Secret in ~/.config/lark-bridge/app.json (mode 600, folder 700) on the remote
host. /home is shared between the login nodes, so one run covers both. The remote agent checks the secret against
Lark from that host before writing it, and later uses it only to get a 2-hour tenant token for each picture download.
The Claude sessions there never see it.

Run it in Terminal and follow the steps it prints (it opens the developer console page of the bridge bot's app):

    .venv/bin/python router/remote_lark_setup.py        (from the repository root)

Anything that does not look like an App Secret is refused locally and never sent. Options: --host <host> (default the first host in REMOTE_HOSTS;
any name in REMOTE_HOSTS), --no-browser.
"""
import argparse
import getpass
import json
import re
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import common  # noqa: E402
import config  # noqa: E402
import remote  # noqa: E402


def bot_app():
    """App id and brand of the bridge bot, from the local lark-cli profile (the secret itself stays encrypted there)."""
    cfg = common.read_json(Path(config.LARK_CONFIG_DIR) / "config.json", {})
    apps = cfg.get("apps") or []
    app = next((a for a in apps if a.get("name") == config.LARK_PROFILE), apps[0] if apps else {})
    return app.get("appId"), app.get("brand") or "lark"


def run(host: str, secret: str, run=subprocess.run) -> dict:
    app_id, brand = bot_app()
    if not app_id:
        return {"ok": False, "reason": "no_local_app_id"}
    target = remote.hosts().get(host)
    if not target:
        return {"ok": False, "reason": f"unknown_host:{host}"}
    req = {"op": "hello", "mode": "lark_setup", "app_id": app_id, "app_secret": secret, "brand": brand}
    body = remote.payload() + (json.dumps(req) + "\n").encode()
    try:
        res = run(remote.command(target), input=body, capture_output=True, timeout=90, start_new_session=remote.SSH_OWN_SESSION)
    except subprocess.TimeoutExpired:
        return {"ok": False, "reason": "ssh_timeout"}
    kind, line = remote.classify(res.returncode, res.stderr.decode("utf-8", "replace"))
    for raw in res.stdout.decode("utf-8", "replace").splitlines():
        try:
            ev = json.loads(raw)
        except ValueError:
            continue
        if isinstance(ev, dict) and ev.get("ev") == "result":
            return {k: v for k, v in ev.items() if k in ("ok", "reason", "path")}
    return {"ok": False, "reason": f"gate:{kind}" if kind else "no_result", "line": common.redact(line)[:200]}


CONSOLE = {"lark": "https://open.larksuite.com/app/{}/baseinfo", "feishu": "https://open.feishu.cn/app/{}/baseinfo"}

REASONS = {
    "lark_auth_failed:10014": "飞书说这个 App Secret 不对。请确认复制的是 App ID 为 {app} 的那个应用的 App Secret"
                              "（不是别的应用的）；如果后台点过「重置」，要用重置后的新值。",
    "ssh_timeout": "连服务器超时了，稍后再试一次。",
    "no_local_app_id": "本机没找到桥机器人的配置。",
}


def check_shape(secret: str, app_id: str):
    """None if it looks like an App Secret, else a reason in Chinese (so a wrong clipboard never leaves this machine)."""
    if not secret:
        return "没有收到内容。"
    if secret.startswith("cli_") or secret == app_id:
        return "这是 App ID，不是 App Secret。App Secret 在 App ID 下面一行。"
    if not re.fullmatch(r"[A-Za-z0-9]{16,64}", secret):
        return f"粘贴的内容不像 App Secret（应该是一串 32 位左右的字母和数字，这次收到的有 {len(secret)} 个字符）。"
    return None


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default=next(iter(common.setting("REMOTE_HOSTS") or {}), ""))
    ap.add_argument("--no-browser", action="store_true", help="不自动打开开发者后台")
    a = ap.parse_args(argv)
    app_id, brand = bot_app()
    if not app_id:
        print("❌ " + REASONS["no_local_app_id"])
        return 1
    url = CONSOLE.get(brand, CONSOLE["lark"]).format(app_id)
    if sys.stdin.isatty():
        print("让服务器能自己从飞书下载群里的图片，需要桥机器人的 App Secret（相当于它的密码）。\n"
              f"1. 在浏览器里打开飞书开发者后台的这一页（我会试着自动打开）：\n   {url}\n"
              f"2. 确认页面上的 App ID 是 {app_id}，在下面一行「App Secret」旁边点复制按钮\n"
              "3. 回到这里粘贴，然后回车。粘贴后屏幕上看不到字是正常的\n")
        if not a.no_browser:
            subprocess.run(["open", url], capture_output=True)
        secret = getpass.getpass("App Secret: ")
    else:
        secret = sys.stdin.readline()
    secret = secret.strip()
    bad = check_shape(secret, app_id)
    if bad:
        print("❌ " + bad + "\n这次没有发出去，服务器上什么都没改。")
        return 2
    print("正在让服务器向飞书核对……")
    result = run(a.host, secret)
    secret = None
    if result.get("ok"):
        print(f"✅ 配好了。凭据存在服务器上你家目录的 {result.get('path')}（只有你能读）。两台服务器共用家目录，不用再配。")
        return 0
    reason = result.get("reason") or "?"
    print("❌ " + REASONS.get(reason, f"没配成（{reason}）。").format(app=app_id) + "\n服务器上什么都没改。")
    return 1


if __name__ == "__main__":
    sys.exit(main())
