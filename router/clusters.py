#!/usr/bin/env python3
"""The clusters both bridges serve, from router/clusters.json (template: router/clusters.example.json).

  clusters.py list                 every cluster: hosts, who owns the groups, how each side reaches it
  clusters.py check <cluster>      read-only checklist for a cluster (run on the Mac): what is missing before it can
                                   be used (ssh from here, herdr and its session name, claude, optional codex/agy, shared
                                   home, Lark reachable; a cross-node file lock is not checked: verify it once by hand); from the server too when it reaches the cluster
  clusters.py sessions             the sessions the server bridge sees (over ssh, for the Mac front desk)

Adding a cluster = one more entry in clusters.json and a `check`; no code. The file holds no credentials and is local
(not in the repository): copy clusters.example.json, whose "_doc" explains every field.
Sides: "mac" (the Mac bridge and its bot) and "server" (the server bridge and its own bot). A cluster's groups belong to
exactly one side (groups_by); the other side never connects to its hosts for groups. reach: "local" = the server's own
nodes, "ssh" = plain ssh from that side (the user's ~/.ssh/config, with the optional access gate of access_gate.py),
"ssh@<node>" = only from that server node (the gateway node).
"""
import json
import re
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
FILE = HERE / "clusters.json"
SIDES = ("mac", "server")
_LABEL = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
_TARGET = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]{0,62}$")
_REACH = re.compile(r"^(local|ssh|ssh@[a-z][a-z0-9-]{0,31})$")

_cache = {}


def load(path=None) -> dict:
    """{cluster: entry}, checked. Raises ValueError (with the reason) on a bad file."""
    path = Path(path or FILE)
    try:
        mtime = path.stat().st_mtime
    except OSError as exc:
        raise ValueError(f"clusters_missing:{path}") from exc
    hit = _cache.get(str(path))
    if hit and hit[0] == mtime:
        return hit[1]
    try:
        raw = json.loads(path.read_text())
    except ValueError as exc:
        raise ValueError(f"clusters_bad_json:{exc}") from exc
    out, labels = {}, set()
    for name, c in raw.items():
        if name.startswith("_"):
            continue
        if not _LABEL.match(name) or not isinstance(c, dict):
            raise ValueError(f"bad_cluster:{name}")
        hosts = c.get("hosts")
        if not isinstance(hosts, dict) or not hosts:
            raise ValueError(f"no_hosts:{name}")
        for label, h in hosts.items():
            if not _LABEL.match(label) or not isinstance(h, dict) or not _TARGET.match(str(h.get("ssh") or "")):
                raise ValueError(f"bad_host:{name}/{label}")
            if label in labels:
                raise ValueError(f"duplicate_host:{label}")
            labels.add(label)
        if c.get("groups_by") not in SIDES:
            raise ValueError(f"bad_groups_by:{name}")
        reach = c.get("reach")
        if not isinstance(reach, dict) or not all(s in SIDES and _REACH.match(str(v)) for s, v in reach.items()):
            raise ValueError(f"bad_reach:{name}")
        if c["groups_by"] not in reach:
            raise ValueError(f"owner_cannot_reach:{name}")
        if any(a not in hosts for a in c.get("auto_group") or []):
            raise ValueError(f"bad_auto_group:{name}")
        out[name] = c
    local = [n for n, c in out.items() if (c.get("reach") or {}).get("server") == "local"]
    if len(local) > 1:
        raise ValueError("two_local_clusters")
    for name, c in out.items():
        via = str((c.get("reach") or {}).get("server") or "")
        if via.startswith("ssh@") and (not local or via.split("@", 1)[1] not in out[local[0]]["hosts"]):
            raise ValueError(f"bad_gateway:{name}")
    _cache[str(path)] = (mtime, out)
    return out


def _safe(fn, default):
    """For config.py and other import-time callers: a broken file must not take the bridge down (and the safe
    reading of "broken" is: this side owns nothing)."""
    def wrapped(*a, **k):
        try:
            return fn(*a, **k)
        except (ValueError, OSError):
            return default() if callable(default) else default
    return wrapped


def host_matches(configured: str, actual: str) -> bool:
    """A configured hostname matches the machine's when equal, or when their short names (before the first dot) are:
    some machines answer with a fully qualified name, some with the short one."""
    configured, actual = str(configured or "").strip().lower(), str(actual or "").strip().lower()
    return bool(configured and actual) and (configured == actual or configured.split(".")[0] == actual.split(".")[0])


def node_for_host(nodes: dict, actual: str) -> str:
    """{label: hostname} -> the label whose hostname matches this machine ("" when none)."""
    return next((label for label, h in (nodes or {}).items() if host_matches(h, actual)), "")


def cluster_of(label, path=None):
    return next((n for n, c in load(path).items() if label in c["hosts"]), None)


def owner_of(label, path=None):
    name = cluster_of(label, path)
    return load(path)[name]["groups_by"] if name else None


def hosts(side, path=None) -> dict:
    """{label: ssh target} for every host `side` can reach. On the server its own nodes are addressed by their label
    (server_relay runs the agent there); the others by their ssh name in the server's ~/.ssh/config."""
    out = {}
    for c in load(path).values():
        via = (c.get("reach") or {}).get(side)
        if not via:
            continue
        for label, h in c["hosts"].items():
            out[label] = label if (side == "server" and via == "local") else h["ssh"]
    return out


def owned(side, path=None) -> list:
    """Labels of the hosts whose groups `side` owns."""
    return [lb for c in load(path).values() if c["groups_by"] == side for lb in c["hosts"]]


def owned_hosts(side, path=None) -> dict:
    """{label: target} of the hosts `side` owns and reaches: the hosts its RemoteBackend connects to."""
    reach = hosts(side, path)
    return {lb: reach[lb] for lb in owned(side, path) if lb in reach}


def auto_group(side, path=None) -> list:
    return [a for c in load(path).values() if c["groups_by"] == side for a in c.get("auto_group") or []]


def server_nodes(path=None) -> dict:
    """{label: hostname} of the cluster the server bridge runs on (reach.server == local)."""
    for c in load(path).values():
        if (c.get("reach") or {}).get("server") == "local":
            return {lb: h.get("hostname") or lb for lb, h in c["hosts"].items()}
    return {}


def gateways(path=None) -> dict:
    """{ssh target: server node} for every host the server side reaches over ssh from one node only (ssh@<node>)."""
    out = {}
    for c in load(path).values():
        via = str((c.get("reach") or {}).get("server") or "")
        if via.startswith("ssh@"):
            node = via.split("@", 1)[1]
            for h in c["hosts"].values():
                out[h["ssh"]] = node
    return out


def external(side="server", path=None) -> list:
    """Labels the server side reaches over ssh (not its own nodes): files for them are fetched on the server."""
    gw = gateways(path)
    return [lb for lb, t in hosts(side, path).items() if t in gw]


def entry_targets(path=None) -> list:
    """The Mac's ssh names for the server nodes, the gateway node first: where Mac requests to the server bridge go."""
    nodes = server_nodes(path)
    local = next((c for c in load(path).values() if (c.get("reach") or {}).get("server") == "local"), None)
    if not local or "mac" not in (local.get("reach") or {}):
        return []
    first = sorted(set(gateways(path).values()))
    order = first + [n for n in nodes if n not in first]
    return [local["hosts"][n]["ssh"] for n in order if n in local["hosts"]]


def herdr_session(label, path=None) -> str:
    name = cluster_of(label, path)
    if not name:
        return ""
    return str(load(path)[name].get("herdr_session") or "{host}").format(host=label)


# import-time safe versions (config.py)
safe_owned = _safe(owned, list)
safe_hosts = _safe(hosts, dict)
safe_owned_hosts = _safe(owned_hosts, dict)
safe_auto_group = _safe(auto_group, list)
safe_server_nodes = _safe(server_nodes, dict)
safe_gateways = _safe(gateways, dict)
safe_hosts_external = _safe(external, list)
safe_entry_targets = _safe(entry_targets, list)


def problem(path=None) -> str:
    """Why clusters.json cannot be used ("" when it can): the server bridge refuses to start on it; the Mac bridge
    carries on owning no remote host (every safe_ reader above answers "nothing")."""
    try:
        load(path)
    except (ValueError, OSError) as exc:
        return str(exc).split("\n", 1)[0][:200] or type(exc).__name__
    return ""


MISSING_HINT = ("router/clusters.json 用不了（{why}）。复制 router/clusters.example.json 为 router/clusters.json，"
                "按里面的 _doc 填好；服务器上的这份由 Mac 上的 server_deploy.py push 一起推过去。")


# ------------------------------------------------------------------ CLI
OPTIONAL_TOOLS = ("codex", "agy", "tmux")  # codex/agy: only to open such sessions there; tmux: only for sessions
# started inside tmux (herdr sessions never need it). Reported, never counted as missing.
CHECK_SCRIPT = r'''
h=$(hostname); echo "hostname=$h"
for t in herdr claude codex agy python3 tmux; do p=$(command -v $t || ls ~/.local/bin/$t 2>/dev/null); echo "tool:$t=${p:-MISSING}"; done
echo "herdr_version=$( (~/.local/bin/herdr --version || herdr --version) 2>/dev/null | head -1)"
echo "herdr_session_rc=$(bash -ic 'echo $HERDR_SESSION' 2>/dev/null | tail -1)"
echo "home_fs=$(findmnt -no FSTYPE,SOURCE -T "$HOME" 2>/dev/null | head -1)"
echo "lark=$(curl -sS -m 8 -o /dev/null -w '%{http_code}' LARK_OPEN_HOST/ 2>/dev/null)"
'''


def check_script() -> str:
    import netcheck  # the Lark host follows config.LARK_BRAND (lark / feishu)
    return CHECK_SCRIPT.replace("LARK_OPEN_HOST", netcheck.lark_host())


def _ssh_check(target, run=subprocess.run):
    try:
        res = run(["ssh", "-o", "BatchMode=yes", target, "--", "bash", "-s"], input=check_script().encode(),
                  capture_output=True, timeout=90)
    except subprocess.TimeoutExpired:
        return None, "ssh_timeout"
    if res.returncode != 0:
        err = res.stderr.decode("utf-8", "replace").strip().splitlines()
        sys.path.insert(0, str(HERE))
        import access_gate  # not at import time: config.py imports this module
        da = next((ln for ln in err if access_gate.is_refusal_line(ln)), err[-1] if err else f"exit {res.returncode}")
        return None, da[:200]
    info = {}
    for line in res.stdout.decode("utf-8", "replace").splitlines():
        k, _, v = line.partition("=")
        info[k.strip()] = v.strip()
    return info, None


def check(name, run=subprocess.run) -> int:
    c = load().get(name)
    if not c:
        print(f"没有叫 {name} 的集群。现有：{', '.join(load())}")
        return 2
    problems = []
    print(f"== {name}：群归 {'服务器机器人' if c['groups_by'] == 'server' else 'Mac 的机器人'}；"
          f"到达方式 {c.get('reach')}")
    mac = (c.get("reach") or {}).get("mac")
    for label, h in c["hosts"].items():
        if not mac:
            print(f"  {label}：Mac 这边不直接连，跳过")
            continue
        info, why = _ssh_check(h["ssh"], run)
        if why:
            problems.append(f"{label}：从 Mac 连不上（{why}）")
            print(f"  ❌ {label}（{h['ssh']}）：{why}")
            continue
        want = herdr_session(label)
        absent = [k.split(":", 1)[1] for k, v in info.items() if k.startswith("tool:") and v == "MISSING"]
        missing = [t for t in absent if t not in OPTIONAL_TOOLS]
        optional = [t for t in absent if t in OPTIONAL_TOOLS]
        rc = info.get("herdr_session_rc") or ""
        flags = []
        if h.get("hostname") and not host_matches(h["hostname"], info.get("hostname")):
            flags.append(f"主机名是 {info.get('hostname')}，配置写的是 {h['hostname']}")
        if missing:
            flags.append("缺 " + "、".join(missing))
        if rc != want:
            flags.append(f"登录后 HERDR_SESSION 是「{rc}」，应为「{want}」（在 rc 里按主机名设，先备份）")
        if info.get("lark") not in ("200", "404"):
            import netcheck
            flags.append(f"访问 {netcheck.lark_host()} 得到 {info.get('lark')}")
        note = f"（没装 {'、'.join(optional)}：codex/agy 只在那里开这类会话时才要，tmux 只在会话开在 tmux 里时才要）" if optional else ""
        print(f"  {'⚠️' if flags else '✅'} {label}：{info.get('herdr_version')}，家目录 {info.get('home_fs')}"
              + ("；" + "；".join(flags) if flags else "") + note)
        problems += [f"{label}：{f}" for f in flags]
    via = str((c.get("reach") or {}).get("server") or "")
    if via.startswith("ssh@"):
        node = via.split("@", 1)[1]
        local = next((x for x in load().values() if (x.get("reach") or {}).get("server") == "local"), {})
        entry = (local.get("hosts") or {}).get(node, {}).get("ssh")
        for label, h in c["hosts"].items():
            try:
                res = run(["ssh", "-o", "BatchMode=yes", entry, "--",
                           f"timeout 60 ssh -o BatchMode=yes {h['ssh']} -- hostname -s"],
                          capture_output=True, timeout=120)
                ok = res.returncode == 0 and res.stdout.decode().strip()
                why = "" if ok else (res.stdout + res.stderr).decode("utf-8", "replace").strip()[-200:]
            except subprocess.TimeoutExpired:
                ok, why = False, "timeout"
            print(f"  {'✅' if ok else '❌'} 从服务器的 {node} 连 {label}：{ok or why}")
            if not ok:
                problems.append(f"从 {node} 连不上 {label}：{why}")
    print("== 结论：" + ("可以用。" if not problems else "还缺：\n  - " + "\n  - ".join(problems)))
    return 0 if not problems else 1


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] == "list":
        for name, c in load().items():
            print(f"{name}：{', '.join(c['hosts'])}；群归 {c['groups_by']}；到达 {c.get('reach')}；"
                  f"自动建群 {c.get('auto_group') or []}" + (f"；用到 {c['until']}" if c.get("until") else ""))
        return 0
    if argv[0] == "check" and len(argv) == 2:
        return check(argv[1])
    if argv[0] == "sessions":
        sys.path.insert(0, str(HERE))
        import server_link
        res = server_link.request({"kind": "sessions"})
        print(res.get("text") or f"没拿到：{res.get('reason')}")
        return 0 if res.get("ok") else 1
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main())
