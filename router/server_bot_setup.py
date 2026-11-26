#!/usr/bin/env python3
"""One-time setup of the server bridge's own bot (the second Lark app).

Stores the new bot's App ID and App Secret in ~/.config/lark-bridge/server-app.json (mode 600, folder 700) on the
server. Its nodes share /home, so one run covers all of them. The remote agent checks the secret against Lark from
that host before writing it; nothing is kept on this Mac, and the Mac bridge does not start managing the server.
The secret travels only on ssh stdin, never on a command line, in a log or in Lark.

Run it in Terminal after creating the app in the developer console:

    <repo>/.venv/bin/python <repo>/router/server_bot_setup.py --app-id cli_xxxxxxxx

Options: --host <node> (a server node from clusters.json; default the gateway node; any of them writes the same
shared file), --no-browser.

After the credentials are stored it shows a one-time pairing code (8 digits, 30 minutes): send it to the new bot in a
private chat, and the server bot takes your open_id under the new app from that message (server_pairing.py). Only a
salted hash of the code goes to the server. A new code, without the secret again:

    <repo>/.venv/bin/python <repo>/router/server_bot_setup.py --pair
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
import remote  # noqa: E402
import remote_lark_setup  # noqa: E402
import server_pairing  # noqa: E402

# Server node label -> the Mac's ssh name for it (clusters.json; remote.py addresses hosts by these names).
import clusters  # noqa: E402
SERVER_SSH = {lb: t for lb, t in clusters.safe_hosts("mac").items() if lb in clusters.safe_server_nodes()}
DEFAULT_HOST = (sorted(set(clusters.safe_gateways().values()) & set(SERVER_SSH)) or sorted(SERVER_SSH) or [""])[0]
APP_ID = re.compile(r"^cli_[A-Za-z0-9]{8,40}$")
CONSOLE = remote_lark_setup.CONSOLE

REASONS = {
    "lark_auth_failed:10014": "飞书说这个 App Secret 不对。请确认复制的是 App ID 为 {app} 的那个应用的 App Secret"
                              "（不是 Mac 上那个机器人的）；如果后台点过「重置」，要用重置后的新值。",
    "lark_auth_failed:10003": "飞书不认这个 App ID（{app}）。请到开发者后台「凭证与基础信息」页重新复制。",
    "ssh_timeout": "连服务器超时了，稍后再试一次。",
    "bad_input": "服务器觉得收到的内容格式不对，什么都没存。",
}


def mac_app_id():
    """The Mac bridge's own bot: its id must never be configured as the server bot (events would split)."""
    return common.setting("APP_ID") or remote_lark_setup.bot_app()[0]


def check_app_id(app_id: str):
    """None if it looks like a new bot's App ID, else a reason in Chinese."""
    if not APP_ID.match(app_id or ""):
        return "App ID 应该以 cli_ 开头，后面是一串字母和数字。"
    if app_id == mac_app_id():
        return ("这是 Mac 上那个机器人的 App ID。服务器要用新建的第二个机器人：同一个机器人连两条长连接，"
                "飞书会把消息随机分给其中一条，两边都会丢消息。")
    return None


def run(host: str, app_id: str, secret: str, brand: str = "lark", run=subprocess.run) -> dict:
    req = {"op": "hello", "mode": "lark_setup", "file": "server", "app_id": app_id, "app_secret": secret,
           "brand": brand}
    return agent(host, req, run)


def pair(host: str, run=subprocess.run, now=None):
    """-> (code to show, result). Only the salted hash travels."""
    code, record = server_pairing.issue(now)
    res = agent(host, dict(record, op="hello", mode="server_pairing"), run)
    return (code if res.get("ok") else None), res


def agent(host: str, req: dict, run=subprocess.run) -> dict:
    target = SERVER_SSH.get(host)
    if not target:
        return {"ok": False, "reason": f"unknown_host:{host}"}
    body = remote.payload() + (json.dumps(req) + "\n").encode()
    req = None
    try:
        res = run(remote.command(target), input=body, capture_output=True, timeout=90,
                  start_new_session=remote.SSH_OWN_SESSION)
    except subprocess.TimeoutExpired:
        return {"ok": False, "reason": "ssh_timeout"}
    finally:
        body = None
    kind, line = remote.classify(res.returncode, res.stderr.decode("utf-8", "replace"))
    for raw in res.stdout.decode("utf-8", "replace").splitlines():
        try:
            ev = json.loads(raw)
        except ValueError:
            continue
        if isinstance(ev, dict) and ev.get("ev") == "result":
            return {k: v for k, v in ev.items() if k in ("ok", "reason", "path", "expires")}
    if kind:
        return {"ok": False, "reason": f"gate:{kind}", "line": common.redact(line)[:200]}
    return {"ok": False, "reason": "no_result", "line": common.redact(line)[:200]}


def explain(result: dict, app_id: str) -> str:
    reason = result.get("reason") or "?"
    if reason.startswith("gate:"):
        import access_gate
        return (f"{access_gate.name()}没让连上服务器（{reason.split(':', 1)[1]}）：{result.get('line') or ''}\n"
                "如果是要你批准，按提示批准后再运行一次这条命令。")
    return REASONS.get(reason, f"没配成（{reason}）。").format(app=app_id)


def show_pairing(host: str, run=subprocess.run) -> int:
    code, res = pair(host, run)
    if not code:
        print("❌ 配对码没存上：" + explain(res, "") + "\n可以稍后运行 server_bot_setup.py --pair 再拿一个。")
        return 1
    print(f"\n配对码：{server_pairing.shown(code)}（30 分钟内有效，只能用一次）\n"
          "在飞书里给新机器人发私信，内容就是这 8 位数字。它回「配对好了」以后，就只听你的。\n"
          "这个码只显示在这里，服务器上只存了它的校验值。过期了就运行 server_bot_setup.py --pair 再拿一个。")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--app-id", help="新机器人的 App ID（cli_ 开头）")
    ap.add_argument("--host", default=DEFAULT_HOST, choices=sorted(SERVER_SSH))
    ap.add_argument("--brand", default="lark", choices=sorted(CONSOLE))
    ap.add_argument("--no-browser", action="store_true", help="不自动打开开发者后台")
    ap.add_argument("--pair", action="store_true", help="只换一个新的配对码（凭据已经配好时）")
    a = ap.parse_args(argv)
    if a.pair:
        return show_pairing(a.host)
    interactive = sys.stdin.isatty()
    app_id = (a.app_id or (input("新机器人的 App ID（cli_ 开头）: ") if interactive else sys.stdin.readline())).strip()
    bad = check_app_id(app_id)
    if bad:
        print("❌ " + bad + "\n这次没有发出去，服务器上什么都没改。")
        return 2
    url = CONSOLE[a.brand].format(app_id)
    if interactive:
        print("给服务器桥配新机器人，需要它的 App Secret（相当于它的密码）。\n"
              f"1. 在浏览器里打开开发者后台的这一页（我会试着自动打开）：\n   {url}\n"
              f"2. 确认页面上的 App ID 是 {app_id}，在下面一行「App Secret」旁边点复制按钮\n"
              "3. 回到这里粘贴，然后回车。粘贴后屏幕上看不到字是正常的\n"
              "不要把 App Secret 发到飞书里。\n")
        if not a.no_browser:
            subprocess.run(["open", url], capture_output=True)
        secret = getpass.getpass("App Secret: ")
    else:
        secret = sys.stdin.readline()
    secret = secret.strip()
    bad = remote_lark_setup.check_shape(secret, app_id)
    if bad:
        print("❌ " + bad + "\n这次没有发出去，服务器上什么都没改。")
        return 2
    print(f"正在让服务器（{a.host}）向飞书核对……")
    result = run(a.host, app_id, secret, a.brand)
    secret = None
    if result.get("ok"):
        print(f"✅ 配好了。新机器人的凭据存在服务器上你家目录的 {result.get('path')}（只有你能读）。"
              "各节点共用家目录，不用再配。这台 Mac 上没有留副本。")
        return show_pairing(a.host)
    print("❌ " + explain(result, app_id) + "\n服务器上什么都没改。")
    return 1


if __name__ == "__main__":
    sys.exit(main())
