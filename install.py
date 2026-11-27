#!/usr/bin/env python3
"""Install the bridge on this machine; each platform does only its own part.

  python3 install.py [--platform mac|linux]            install (the platform defaults to this machine's: uname)
  python3 install.py --platform mac|linux --check      report what is installed and running; changes nothing
  python3 install.py ... --dry-run                     show what would be done; changes nothing

mac    the Mac bridge and its bot (router/install_mac.py): checks, config.py, LaunchAgents. No server needed.
       --server <cluster> --app-id <server bot>: also set up that cluster's server bridge from this Mac
       (server_bot_setup.py, server_deploy.py push, keepalive; --skip-bot-setup when its bot is already set up).
linux  the server bridge on this one machine, with its own bot, no Mac needed (router/install_linux.py):
       --app-id cli_x (the App Secret is read from stdin, never from the command line), --node, --cluster,
       --bot-name, --brand lark|feishu, --input-open, --no-autostart, --no-start; --pair for a new pairing code.

Running it again upgrades: steps already done are skipped; a loaded, unchanged LaunchAgent and a running server
bridge are left alone.
"""
import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "router"))


def parse(argv=None):
    import platforms
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--platform", choices=("mac", "linux"), default=None,
                    help="默认按这台机器判断（uname）")
    ap.add_argument("--check", action="store_true", help="只检查，不改任何东西")
    ap.add_argument("--dry-run", action="store_true", help="只说要做什么，不改任何东西")
    ap.add_argument("--app-id", default="", help="机器人的 App ID（linux：这台的机器人；mac --server：服务器机器人）")
    ap.add_argument("--bot-name", default="")
    ap.add_argument("--brand", default="", choices=("", "lark", "feishu"),
                    help="lark（默认）或 feishu；linux 再装时沿用已存凭据的")
    ap.add_argument("--input-open", action="store_true", help="会话群一开始就能派活（默认只出不进）")
    ap.add_argument("--server", default="", help="mac：同时装 clusters.json 里这个服务器集群")
    ap.add_argument("--frontdesk-node", default="", help="mac --server：前台跑在哪个节点")
    ap.add_argument("--skip-bot-setup", action="store_true", help="mac --server：服务器机器人已经配好")
    ap.add_argument("--node", default="", help="linux：这台机器的节点名（默认由主机名得出）")
    ap.add_argument("--cluster", default="", help="linux：集群名（默认同节点名）")
    ap.add_argument("--no-autostart", action="store_true", help="linux：不装重启后自动拉起")
    ap.add_argument("--no-start", action="store_true", help="linux：装完先不启动")
    ap.add_argument("--pair", action="store_true", help="linux：只拿一个新的配对码")
    a = ap.parse_args(argv)
    a.platform = a.platform or platforms.current()
    return ap, a


def main(argv=None) -> int:
    ap, a = parse(argv)
    if a.platform == "mac":
        import install_mac
        if a.check:
            return install_mac.check_only()
        return install_mac.install(a.server, a.app_id, a.bot_name, a.brand, a.frontdesk_node, a.input_open,
                                   a.skip_bot_setup, a.dry_run)
    if a.platform == "linux":
        import install_linux
        if a.check:
            return install_linux.check_only()
        if a.pair:
            return install_linux.pair_only()
        return install_linux.install(a.app_id, a.bot_name, a.node, a.cluster, a.brand, a.input_open, a.no_autostart,
                                     a.no_start, dry_run=a.dry_run)
    ap.error("这台机器既不是 macOS 也不是 Linux：请用 --platform mac 或 --platform linux 指定")
    return 2


if __name__ == "__main__":
    sys.exit(main())
