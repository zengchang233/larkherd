#!/usr/bin/env python3
"""Weekly quota left on the three agent CLIs of this machine, for the DM command /quota (alias /usage) and the bot menu.

None of these starts a model turn :
  claude  `claude -p /usage --output-format json`: a local, non-interactive command in print mode (num_turns 0,
          total_cost_usd 0, duration_api_ms 0). Lines "Current session: 4% used · resets …", "Current week (…): 18%
          used · resets …". A cheap --model is passed only as a guard, and the run is refused if it ever reports a
          turn or a cost. --no-session-persistence: nothing is written to the session list.
  codex   `codex app-server` (stdio JSON-RPC): initialize, then account/rateLimits/read. Windows with usedPercent,
          windowDurationMins (10080 = a week, 300 = five hours) and resetsAt, plus the credit balance and the free
          resets left. Fallback: the last rate_limits line in Codex's own newest session log (as of its last turn).
  agy     `agy -p /usage`: a read-only slash command answered without the model, one tab-separated record per line:
          <model group> <limit name> <N%> <reset, UTC ISO>; a reset of 1970-01-01 means that window has not started.

Each tool runs with the bridge's clean environment in an empty temporary folder; no credential is read or printed
here (each CLI uses its own login), and no tool's settings are changed.

    quota.py            print the phone text
"""
import json
import os
import re
import select
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import common  # noqa: E402

TIMEOUT = 40
CLAUDE_GUARD_MODEL = "haiku"  # never used when /usage runs locally, which it does; only caps a surprise


def _tz():
    """config.DISPLAY_TZ (an IANA name): the time zone the user reads times in. The server renders the Mac's into its
    config, so a server in UTC still shows the user's local times. Unset: this machine's own time zone."""
    name = str(common.setting("DISPLAY_TZ", "") or "")
    if not name:
        return None
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name)
    except Exception:
        return None


def _env():
    try:
        from envpolicy import clean_env
        env = clean_env()
    except Exception:
        env = dict(os.environ)
    if _tz() is not None:  # the CLIs print their reset times in their own local time zone
        env["TZ"] = str(common.setting("DISPLAY_TZ"))
    return env


def _when(epoch) -> str:
    try:
        return datetime.fromtimestamp(int(epoch), _tz()).strftime("%m-%d %H:%M")
    except (TypeError, ValueError, OverflowError, OSError):
        return "?"


def _window(mins) -> str:
    return {10080: "本周", 300: "5 小时"}.get(int(mins or 0), f"{mins} 分钟窗口")


# ---------------------------------------------------------------------------------------------------- claude
_CLAUDE_LINE = re.compile(r"^Current (session|week(?: \(([^)]*)\))?):\s*(\d+(?:\.\d+)?)% used(?:\s*·\s*resets (.+))?$")


def parse_claude(text: str) -> list:
    out = []
    for line in (text or "").splitlines():
        m = _CLAUDE_LINE.match(line.strip())
        if not m:
            continue
        what = "当前 5 小时" if m.group(1) == "session" else f"本周（{m.group(2) or '全部'}）".replace("all models", "全部模型")
        reset = re.sub(r"\s*\([^)]*\)\s*$", "", (m.group(4) or "").strip())  # the time zone is the machine's own
        out.append({"label": what, "used": float(m.group(3)), "reset": reset})
    return out


def claude(run=subprocess.run, binary=None) -> dict:
    binary = binary or common.setting("CLAUDE", "claude")
    with tempfile.TemporaryDirectory() as tmp:
        proc = run([binary, "-p", "/usage", "--model", CLAUDE_GUARD_MODEL, "--no-session-persistence",
                    "--strict-mcp-config", "--output-format", "json"], cwd=tmp, env=_env(), capture_output=True,
                   text=True, timeout=TIMEOUT, stdin=subprocess.DEVNULL)
    try:
        d = json.loads(proc.stdout)
    except ValueError:
        return {"ok": False, "why": f"没有读到输出（exit {proc.returncode}）"}
    if d.get("num_turns") or d.get("total_cost_usd"):
        return {"ok": False, "why": "这次查询调用了模型，已停用这条查询路径，请告诉维护的人"}
    rows = parse_claude(d.get("result") or "")
    return {"ok": bool(rows), "rows": rows, "why": "" if rows else "输出里没有额度行（可能不是订阅账号）"}


# ---------------------------------------------------------------------------------------------------- codex
def codex_from_rpc(popen=subprocess.Popen, binary="codex", timeout=TIMEOUT):
    p = popen([binary, "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
              bufsize=0, env=_env(), cwd=tempfile.gettempdir())
    try:
        def send(o):
            payload = (json.dumps(o) + "\n").encode("utf-8")
            try:
                p.stdin.write(payload)
            except TypeError:
                p.stdin.write(payload.decode("utf-8"))
            p.stdin.flush()

        def handle_line(raw_line):
            text = raw_line.decode("utf-8", "replace") if isinstance(raw_line, (bytes, bytearray)) else str(raw_line)
            try:
                m = json.loads(text)
            except ValueError:
                return False, None
            if not isinstance(m, dict):
                return False, None
            if m.get("id") == 1:
                send({"method": "initialized"})
                send({"id": 2, "method": "account/rateLimits/read"})
            elif m.get("id") == 2:
                return True, m.get("result")
            return False, None

        send({"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "quota", "title": "quota",
                                                                        "version": "1"}}})
        deadline = time.monotonic() + timeout
        stdout = p.stdout
        fd = None
        try:
            cand = stdout.fileno()
            if isinstance(cand, int) and cand >= 0:
                fd = cand
        except Exception:
            fd = None

        if fd is not None:
            buf = bytearray()
            while True:
                # Drain any already-buffered complete lines BEFORE select() so multi-line chunks never stall.
                while True:
                    nl = buf.find(b"\n")
                    if nl < 0:
                        break
                    line = bytes(buf[:nl])
                    del buf[:nl + 1]
                    done, res = handle_line(line)
                    if done:
                        return res
                rem = deadline - time.monotonic()
                if rem <= 0:
                    return None
                ready, _, _ = select.select([fd], [], [], min(1.0, rem))
                if not ready:
                    continue
                chunk = os.read(fd, 4096)
                if not chunk:
                    if buf:
                        done, res = handle_line(bytes(buf))
                        if done:
                            return res
                    return None
                buf.extend(chunk)
        else:
            while time.monotonic() < deadline:
                line = stdout.readline()
                if not line:
                    return None
                done, res = handle_line(line)
                if done:
                    return res
            return None
    finally:
        for stream in (getattr(p, "stdin", None), getattr(p, "stdout", None)):
            if stream is not None:
                try:
                    stream.close()
                except Exception:
                    pass
        try:
            p.terminate()
            p.wait(timeout=5)
        except Exception:
            try:
                p.kill()
            except Exception:
                pass


def codex_from_log(root: Path = None):
    """The last rate_limits Codex wrote in its newest session log (snake_case, as of that log's last turn)."""
    root = Path(root or Path.home() / ".codex" / "sessions")
    files = sorted(root.glob("*/*/*/rollout-*.jsonl"), key=lambda f: f.stat().st_mtime, reverse=True)[:3]
    for f in files:
        last = None
        for line in f.open(errors="replace"):
            if '"rate_limits"' not in line:
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            p = d.get("payload") or {}
            if isinstance(p, dict) and p.get("rate_limits"):
                last = (d.get("timestamp") or "", p["rate_limits"])
        if last:
            return last
    return None


def _codex_rows(rl: dict) -> list:
    rows = []
    for key in ("primary", "secondary"):
        w = rl.get(key) or {}
        used = w.get("usedPercent", w.get("used_percent"))
        if used is None:
            continue
        rows.append({"label": _window(w.get("windowDurationMins", w.get("window_minutes"))), "used": float(used),
                     "reset": _when(w.get("resetsAt", w.get("resets_at")))})
    return rows


def codex(popen=subprocess.Popen, log_root=None) -> dict:
    try:
        res = codex_from_rpc(popen)
    except Exception:
        res = None
    if res and res.get("rateLimits"):
        rl = res["rateLimits"]
        credits = rl.get("credits") or {}
        resets = (res.get("rateLimitResetCredits") or {}).get("availableCount")
        return {"ok": True, "rows": _codex_rows(rl), "plan": rl.get("planType") or "",
                "credits": credits.get("balance") if credits.get("hasCredits") else None,
                "resets": resets, "limited": res.get("ordinaryUsageAllowed") is False, "stale": ""}
    last = codex_from_log(log_root)
    if last:
        ts, rl = last
        credits = rl.get("credits") or {}
        return {"ok": True, "rows": _codex_rows(rl), "plan": rl.get("plan_type") or "",
                "credits": credits.get("balance") if credits.get("has_credits") else None, "resets": None,
                "limited": bool(rl.get("rate_limit_reached_type")), "stale": ts[:16].replace("T", " ") + " UTC"}
    return {"ok": False, "why": "Codex 没有回应，本机也没有它记下的额度"}


# ---------------------------------------------------------------------------------------------------- agy
_AGY_NAMES = {"Weekly Limit Remaining": "本周", "Five Hour Limit Remaining": "5 小时"}
_AGY_GROUPS = {"Gemini Models": "Gemini 模型", "Claude and GPT models": "Claude 和 GPT 模型（agy 里的）"}


def parse_agy(text: str) -> list:
    out = []
    for line in (text or "").splitlines():
        parts = line.split("\t")
        if len(parts) != 4 or not parts[2].rstrip("%").replace(".", "", 1).isdigit():
            continue
        group, name, pct, reset = (p.strip() for p in parts)
        started = not reset.startswith("1970-")
        when = ""
        if started:
            try:
                when = datetime.fromisoformat(reset.replace("Z", "+00:00")).astimezone(_tz()).strftime("%m-%d %H:%M")
            except ValueError:
                when = reset
        out.append({"group": _AGY_GROUPS.get(group, group), "label": _AGY_NAMES.get(name, name), "left": float(pct.rstrip("%")),
                    "reset": when, "started": started})
    return out


def agy(run=subprocess.run, binary=None) -> dict:
    binary = binary or common.agy_path()
    with tempfile.TemporaryDirectory() as tmp:
        proc = run([binary, "-p", "/usage"], cwd=tmp, env=_env(), capture_output=True, text=True, timeout=TIMEOUT,
                   stdin=subprocess.DEVNULL)
    rows = parse_agy(proc.stdout)
    return {"ok": bool(rows), "rows": rows, "why": "" if rows else f"没有读到额度（exit {proc.returncode}）"}


# ---------------------------------------------------------------------------------------------------- text
FOOT = "查询时间 "


def text(results: dict, now=None, prefix: str = "") -> str:
    """Claude, Codex and Gemini as three blocks with a blank line between them: in Markdown (card JSON 2.0) a line
    right after a "- " item would be read as more of that item, which once ran the three blocks together."""
    blocks = [prefix.strip()] if (prefix or "").strip() else []
    c = results.get("claude") or {}
    lines = ["**Claude**"]
    if c.get("ok"):
        for r in c["rows"]:
            lines.append(f"- {r['label']}：已用 {r['used']:.0f}%，剩 {max(0, 100 - r['used']):.0f}%"
                         + (f" · 重置 {r['reset']}" if r["reset"] else ""))
    else:
        lines.append(f"- 查不到：{c.get('why') or '出错'}")
    blocks.append("\n".join(lines))
    x = results.get("codex") or {}
    lines = ["**Codex**" + (f"（{x['plan']}）" if x.get("plan") else "")]
    if x.get("ok"):
        for r in x["rows"]:
            lines.append(f"- {r['label']}：已用 {r['used']:.0f}%，剩 {max(0, 100 - r['used']):.0f}% · 重置 {r['reset']}")
        if x.get("limited"):
            lines.append("- 额度已用完" + ("，现在用 credits" if x.get("credits") else ""))
        if x.get("credits") is not None:
            try:
                lines.append(f"- credits 余额：{float(x['credits']):.0f}")
            except (TypeError, ValueError):
                pass
        if x.get("resets"):
            lines.append(f"- 免费重置还有 {x['resets']} 次")
        if x.get("stale"):
            lines.append(f"- （Codex 没回应，这是它 {x['stale']} 最后一次记下的数）")
    else:
        lines.append(f"- 查不到：{x.get('why') or '出错'}")
    blocks.append("\n".join(lines))
    g = results.get("agy") or {}
    lines = ["**Gemini（agy）**"]
    if g.get("ok"):
        for r in g["rows"]:
            tail = f" · 重置 {r['reset']}" if r["started"] else "（还没开始计时）"
            lines.append(f"- {r['group']} {r['label']}：剩 {r['left']:.0f}%{tail}")
    else:
        lines.append(f"- 查不到：{g.get('why') or '出错'}")
    blocks.append("\n".join(lines))
    blocks.append(f"{FOOT}{_when(now if now is not None else time.time())}，各工具自己报的数，查询不消耗模型额度。")
    return "\n\n".join(blocks)


def collect(fns=None) -> dict:
    """The three checks in parallel (each a few seconds); a failure or timeout of one never hides the others."""
    fns = fns or {"claude": claude, "codex": codex, "agy": agy}
    out = {}

    def one(name, fn):
        try:
            out[name] = fn()
        except subprocess.TimeoutExpired:
            out[name] = {"ok": False, "why": "超时"}
        except Exception as exc:
            out[name] = {"ok": False, "why": f"{type(exc).__name__}"}
    threads = [threading.Thread(target=one, args=(n, f), daemon=True) for n, f in fns.items()]
    for t in threads:
        t.start()
    for t in threads:
        t.join(TIMEOUT + 10)
    return {n: out.get(n) or {"ok": False, "why": "超时"} for n in fns}


def card(body: str) -> dict:
    """text()'s blocks as Markdown; its last line (when and how it was read) as the grey small print."""
    main, sep, foot = body.rpartition("\n\n" + FOOT)
    elements = common.card_markdown(main if sep else body)
    if sep:
        elements.append(common.card_note(FOOT + foot, markdown=False))
    return common.card_v2(elements, title="每周剩余额度 · Claude / Codex / Gemini", template="purple")


if __name__ == "__main__":
    print(text(collect()))
