#!/usr/bin/env python3
"""Local side of the remote sessions: read-only, no groups.

  remote.py probe [host ...]             one scan per host: which Claude sessions would be picked up and why not
  remote.py trial --hours 26 [host ...]  keep one connection per host, log changes, count what ssh carried

The remote agent (remote_agent.py) is sent over ssh stdin on every connection and never written to the host. ssh uses
exactly the user's own ~/.ssh/config, addressed by the ssh names in clusters.json; the host labels are display names
only. No -A/-R/-J, no own ControlPath, never `ssh -O`. A site's access-control helper under ssh is optional
(access_gate.py, config.ACCESS_GATE).
"""
import argparse
import hashlib
import json
import os
import shlex
import signal
import zlib
import subprocess
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import access_gate  # noqa: E402
import common  # noqa: E402

AGENT = HERE / "remote_agent.py"
DEFAULT_HOSTS = {"ext-a": "ext-a.example", "ext-b": "ext-b.example"}  # tests only; see clusters.json
MAGIC = "LARKAGENT1"
PING_EVERY = 60
SILENCE_LIMIT = 180       # no line (heartbeats every 60 s) for this long: the connection is dead
BACKOFF = (5, 15, 60, 300)

# Constant program on the command line: reads "<MAGIC> <len> <sha256>\n<script>" from stdin, checks it, runs main().
# Nothing user-provided is ever part of the remote command line.
BOOT = ("import sys,hashlib,zlib\n"
        "r=sys.stdin.buffer\n"
        "h=r.readline().split()\n"
        "ok=len(h)==3 and h[0]==b'" + MAGIC + "' and h[1].isdigit()\n"
        "s=r.read(int(h[1])) if ok else b''\n"
        "if not ok or hashlib.sha256(s).hexdigest().encode()!=h[2]:\n"
        " sys.stdout.write('{\"ev\":\"error\",\"code\":\"bad_bootstrap\"}\\n');sys.exit(3)\n"
        "g={'__name__':'lark_remote_agent'}\n"
        "exec(compile(zlib.decompress(s),'lark_remote_agent','exec'),g)\n"
        "g['main'](r)\n")


def side() -> str:
    """Which bridge this process belongs to: "server" on the server deployment (config.SERVER_NODES), else "mac"."""
    return "server" if common.setting("SERVER_NODES") else "mac"


def hosts():
    """Every host this side can reach, {label: ssh target} (config REMOTE_HOSTS when set, else clusters.json)."""
    set_ = common.setting("REMOTE_HOSTS")
    if set_:
        return dict(set_)
    import clusters
    return clusters.safe_hosts(side())


def default_run():
    """How one-shot agent commands reach a host: ssh on the Mac (subprocess.run with command()); on the server
    bridge (config.SERVER_NODES set) the shared-folder relay instead, since the nodes cannot ssh to each other."""
    nodes = common.setting("SERVER_NODES")
    if not nodes:
        return subprocess.run
    import server_relay
    return server_relay.Transport(server_relay.ROOT, common.setting("NODE") or "", list(nodes)).run


def payload(script: bytes = None) -> bytes:
    """The agent as it travels on stdin: zlib-compressed (39 KB -> 12 KB; every connection and every write sends it)."""
    script = script if script is not None else AGENT.read_bytes()
    packed = zlib.compress(script, 9)
    return f"{MAGIC} {len(packed)} {hashlib.sha256(packed).hexdigest()}\n".encode() + packed


def command(target: str):
    return ["ssh", "-o", "BatchMode=yes", target, "--", "python3 -u -c " + shlex.quote(BOOT)]


# Every ssh the bridge starts runs in a session of its own (start_new_session=SSH_OWN_SESSION). A site's ssh config may
# share one master connection per host (ControlMaster auto, ControlPersist): whichever ssh comes first forks it, and
# when that was the bridge's, the master sat in the bridge's process group, so launchd stopping the bridge took it
# down and cut every connection riding on it, the person's own ssh windows and herdr's machine link included (seen
# at each bridge restart). The bridge still shares that master and never ends it.
SSH_OWN_SESSION = True


STOP_RETRYING = {"blocked", "no_access", "renew_required", "approval_required", "confirmation_required", "signed_out",
                 "client_outdated", "refused"}
# After a refusal the link waits for the person: it reconnects when the gate's status command shows a newer auth_time (they
# approved / signed in again). "renew_required" refusals start nothing on their own, so those are also retried every 30 min;
# every other kind (approval_required starts a new approval each time) is never retried blindly.
APPROVAL_POLL = 120
RENEW_RETRY = 1800


def gate_auth_time(run=subprocess.run):
    """When the person last approved / signed in (config.ACCESS_GATE status command), or None. Prints nothing."""
    return access_gate.auth_time(run)


def classify(returncode: int, stderr: str):
    """-> (kind, line). kind None = an ordinary disconnect (retry with backoff). See access_gate.classify."""
    return access_gate.classify(returncode, stderr)


def _pgroup_alive(pgid: int) -> bool:
    if not isinstance(pgid, int) or isinstance(pgid, bool) or pgid <= 1:
        return False
    try:
        if pgid == os.getpgrp():
            return False
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _managed_pgid(proc):
    if not isinstance(proc, subprocess.Popen):
        return None
    pid = getattr(proc, "pid", None)
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 1:
        return None
    try:
        if pid == os.getpgrp():
            return None
    except OSError:
        return None
    return pid


def _terminate_popen_group(proc, pgid=None, grace_s: float = 3.0) -> bool:
    if not isinstance(proc, subprocess.Popen):
        return True
    gid = pgid if pgid is not None else _managed_pgid(proc)
    if proc.poll() is not None and (gid is None or not _pgroup_alive(gid)):
        return True
    ok = True
    if gid is not None:
        try:
            os.killpg(gid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        except PermissionError:
            ok = False
        except OSError:
            try:
                proc.terminate()
            except OSError:
                pass
    else:
        try:
            proc.terminate()
        except OSError:
            pass
    deadline = time.monotonic() + max(0.0, float(grace_s))
    while time.monotonic() < deadline:
        if proc.poll() is None:
            rem = max(0.0, deadline - time.monotonic())
            try:
                proc.wait(timeout=min(0.05, rem))
            except subprocess.TimeoutExpired:
                pass
            except OSError:
                break
        if proc.poll() is not None and (gid is None or not _pgroup_alive(gid)):
            return ok
        time.sleep(min(0.02, max(0.0, deadline - time.monotonic())))
    if proc.poll() is None or (gid is not None and _pgroup_alive(gid)):
        if gid is not None:
            try:
                os.killpg(gid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except PermissionError:
                ok = False
            except OSError:
                try:
                    proc.kill()
                except OSError:
                    pass
        else:
            try:
                proc.kill()
            except OSError:
                pass
    if proc.poll() is None:
        try:
            proc.wait(timeout=5.0)
        except (subprocess.TimeoutExpired, OSError):
            ok = False
    if gid is not None:
        kill_deadline = time.monotonic() + 2.0
        while _pgroup_alive(gid) and time.monotonic() < kill_deadline:
            time.sleep(0.02)
        if _pgroup_alive(gid):
            ok = False
    return ok and proc.poll() is not None and (gid is None or not _pgroup_alive(gid))


def encode_frame(obj) -> bytes:
    """Canonical single-line UTF-8 JSON wire encoding for watch-link frames."""
    return (json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")


class HostLink:
    """One long-lived ssh connection running the agent in watch mode; reconnects on plain disconnects only."""

    def __init__(self, label, target, on_event, log, popen=subprocess.Popen, clock=time.monotonic,
                 sleep=time.sleep, whoami=gate_auth_time, wait=None, renew_retry=RENEW_RETRY, gate=None):
        self.label, self.target = label, target
        # gate (server_relay.Gate): the gateway node's shared pause. With one, a refusal pauses the gateway for every
        # host behind it, the leader DMs the line once per gateway (not this link), and no link connects while paused.
        self.gate = gate
        self.renew_retry = renew_retry  # None: never on its own (the server bot waits for the person's reply)
        self.on_event, self.log = on_event, log
        self.popen, self.clock, self.sleep = popen, clock, sleep
        self.whoami = whoami
        self.wait = wait
        self.stats = {"connects": 0, "lines": 0, "bytes": 0, "disconnects": 0, "refusal": None,
                      "events": {}, "state": "idle", "connected_since": None, "last_line": None}
        self.proc = None
        self._proc_pgid = None
        self._proc_mode = None
        self._hello_sent = False
        self._launching = False
        self._closed = False
        self._active_run_count = 0
        self._idle_ev = threading.Event()
        self._idle_ev.set()
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self._ping_dones = set()
        self._pinger_threads = []
        self._uncleaned_procs = []
        self._cleanup_ok = True

    @property
    def cleanup_ok(self) -> bool:
        with self.lock:
            return bool(self._cleanup_ok and not self._uncleaned_procs and self.proc is None
                        and not self._launching and self._active_run_count == 0)

    def _send(self, obj, *, allow_closed: bool = False):
        with self.lock:
            if not allow_closed and (self._closed or self.stop.is_set()):
                return
            proc = self.proc
            stdin = getattr(proc, "stdin", None) if proc is not None else None
        if stdin is not None:
            try:
                stdin.write(encode_frame(obj))
                stdin.flush()
            except (OSError, ValueError):
                pass

    def _pinger(self, proc, done: threading.Event):
        while proc.poll() is None and not self.stop.is_set() and not done.is_set():
            if done.wait(PING_EVERY) or self.stop.is_set():
                return
            if proc.poll() is not None:
                return
            self._send({"op": "ping"})
            last = self.stats["last_line"]
            if last is not None and self.clock() - last > SILENCE_LIMIT:
                self.log(f"{self.label}: no line for {SILENCE_LIMIT}s, dropping the connection")
                proc.kill()
                return

    def _stop_proc(self, proc, pgid=None, *, force_stop: bool, timeout: float = 10.0) -> bool:
        """Stop or verify cleanup of one underlying connection outside self.lock.
        Always revokes admission / kills BEFORE closing stdin so buffered one-shots never launch on cancel.
        Returns True only when the local supervisor / process group or remote relay confirms cleanup."""
        if proc is None:
            return True
        eff = 10.0 if timeout is None else max(0.0, float(timeout))
        taw = getattr(proc, "terminate_and_wait", None)
        if callable(taw):
            poll_fn = getattr(proc, "poll", None)
            still_running = False
            if callable(poll_fn):
                try:
                    still_running = (poll_fn() is None)
                except Exception:
                    still_running = True
            if force_stop or still_running:
                try:
                    return bool(taw(timeout=eff))
                except Exception:
                    return False
            wait_fn = getattr(proc, "wait", None)
            if callable(wait_fn):
                try:
                    wait_fn(timeout=min(eff, 5.0))
                except TypeError:
                    try:
                        wait_fn()
                    except Exception:
                        return False
                except Exception:
                    return False
            refresh_fn = getattr(proc, "refresh_cleanup_status", None)
            if callable(refresh_fn):
                try:
                    return bool(refresh_fn())
                except Exception:
                    return False
            if hasattr(proc, "cleanup_ok"):
                try:
                    return bool(proc.cleanup_ok)
                except Exception:
                    return False
            return True
        if isinstance(proc, subprocess.Popen):
            gid = pgid if pgid is not None else _managed_pgid(proc)
            if force_stop or proc.poll() is None or (gid is not None and _pgroup_alive(gid)):
                ok = _terminate_popen_group(proc, pgid=gid, grace_s=min(eff, 3.0))
                stdin = getattr(proc, "stdin", None)
                if stdin is not None:
                    try:
                        stdin.close()
                    except (OSError, ValueError):
                        pass
                return ok
            return True
        ok = True
        poll_fn = getattr(proc, "poll", None)
        still_running = False
        if callable(poll_fn):
            try:
                still_running = (poll_fn() is None)
            except Exception:
                still_running = True
                ok = False
        if force_stop or still_running:
            kill_fn = getattr(proc, "kill", None)
            if callable(kill_fn):
                try:
                    kill_fn()
                except Exception:
                    ok = False
            stdin = getattr(proc, "stdin", None)
            if stdin is not None:
                try:
                    stdin.close()
                except (OSError, ValueError):
                    pass
            wait_fn = getattr(proc, "wait", None)
            if callable(wait_fn) and (not callable(poll_fn) or still_running):
                try:
                    wait_fn(timeout=min(eff, 5.0))
                except TypeError:
                    try:
                        wait_fn()
                    except Exception:
                        ok = False
                except Exception:
                    ok = False
            if callable(poll_fn):
                try:
                    if poll_fn() is None:
                        ok = False
                except Exception:
                    ok = False
        refresh_fn = getattr(proc, "refresh_cleanup_status", None)
        if callable(refresh_fn):
            try:
                if not bool(refresh_fn()):
                    ok = False
            except Exception:
                ok = False
        elif hasattr(proc, "cleanup_ok"):
            try:
                if not bool(proc.cleanup_ok):
                    ok = False
            except Exception:
                ok = False
        return ok

    def run_once(self, mode="watch"):
        """Connect, stream until the connection ends. -> (kind, line) as classify()."""
        with self.lock:
            if self._closed or self.stop.is_set():
                return None, "stopped"
            self._launching = True
            self._active_run_count += 1
            self._idle_ev.clear()
        try:
            self.stats["connects"] += 1
            self.stats["state"] = "connecting"
            try:
                proc = self.popen(command(self.target), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, start_new_session=SSH_OWN_SESSION)
            except OSError as exc:  # e.g. the relay's gateway pause, or ssh missing
                return None, f"could not start: {exc}"

            pgid = _managed_pgid(proc)
            ping_done = threading.Event()
            ping_thread = None
            normal_exit = False
            stderr = ""
            try:
                with self.lock:
                    self._launching = False
                    if self._closed or self.stop.is_set():
                        return None, "stopped"
                    self.proc = proc
                    self._proc_pgid = pgid
                    self._proc_mode = mode
                    self._hello_sent = False
                    self._ping_dones.add(ping_done)
                init_bytes = payload() + encode_frame({"op": "hello", "mode": mode, "label": self.label})
                with self.lock:
                    if self._closed or self.stop.is_set():
                        return None, "stopped"
                try:
                    proc.stdin.write(init_bytes)
                    proc.stdin.flush()
                    with self.lock:
                        if self.proc is proc and not self._closed and not self.stop.is_set():
                            self._hello_sent = True
                    if mode != "watch":
                        with self.lock:
                            if self._closed or self.stop.is_set():
                                return None, "stopped"
                        proc.stdin.close()
                except (OSError, ValueError):
                    pass
                with self.lock:
                    if self._closed or self.stop.is_set():
                        return None, "stopped"
                self.stats["last_line"] = self.clock()
                if mode == "watch":
                    ping_thread = threading.Thread(target=self._pinger, args=(proc, ping_done), daemon=True,
                                                   name=f"pinger-{self.label}")
                    with self.lock:
                        if self._closed or self.stop.is_set():
                            return None, "stopped"
                        self._pinger_threads = [t for t in self._pinger_threads if t.is_alive()]
                        self._pinger_threads.append(ping_thread)
                    ping_thread.start()
                for raw in iter(proc.stdout.readline, b""):
                    self.stats["lines"] += 1
                    self.stats["bytes"] += len(raw)
                    self.stats["last_line"] = self.clock()
                    try:
                        ev = json.loads(raw)
                    except ValueError:
                        continue
                    if not isinstance(ev, dict):
                        continue
                    kind = str(ev.get("ev"))
                    self.stats["events"][kind] = self.stats["events"].get(kind, 0) + 1
                    if kind == "hello":
                        self.stats["state"] = "connected"
                        self.stats["connected_since"] = time.time()
                    self.on_event(self.label, ev)
                proc.wait()
                stderr = proc.stderr.read().decode("utf-8", "replace") if proc.stderr else ""
                normal_exit = True
            finally:
                ping_done.set()
                force_stop = (not normal_exit) or self._closed or self.stop.is_set()
                try:
                    proc_ok = self._stop_proc(proc, pgid=pgid, force_stop=force_stop, timeout=10.0)
                except Exception:
                    proc_ok = False
                pinger_ok = True
                if ping_thread is not None and ping_thread.ident is not None:
                    try:
                        ping_thread.join(timeout=5.0)
                        if ping_thread.is_alive():
                            pinger_ok = False
                    except Exception:
                        pinger_ok = False
                for stream in (getattr(proc, "stdout", None), getattr(proc, "stderr", None)):
                    if stream is not None:
                        try:
                            stream.close()
                        except Exception:
                            pass
                with self.lock:
                    self._ping_dones.discard(ping_done)
                    if proc_ok:
                        if self.proc is proc:
                            self.proc = None
                            self._proc_pgid = None
                            self._proc_mode = None
                            self._hello_sent = False
                    else:
                        self._cleanup_ok = False
                        if not any(p is proc for p, _ in self._uncleaned_procs):
                            self._uncleaned_procs.append((proc, pgid))
                    if not pinger_ok:
                        self._cleanup_ok = False
            return classify(proc.returncode, stderr)
        finally:
            with self.lock:
                self._launching = False
                self._active_run_count = max(0, self._active_run_count - 1)
                if self._active_run_count == 0:
                    self._idle_ev.set()

    def run(self):
        attempt = 0
        while not self.stop.is_set():
            held = self.gate.paused() if self.gate is not None else None
            if held:  # paused by an earlier refusal (maybe of another host, or before a restart): wait, don't connect
                self.stats["state"] = f"refused:{held}"
                self.on_event(self.label, {"ev": "refused", "kind": held, "line": "", "notify": False})
                if not self._await_person(held):
                    return
                attempt = 0
                continue
            started = self.clock()
            kind, line = self.run_once()
            if self.stop.is_set():
                break
            if kind in STOP_RETRYING:
                self.stats["state"] = f"refused:{kind}"
                if self.gate is not None:  # the line goes to the person once, via the leader; not into logs
                    self.gate.pause(kind, line)
                    self.stats["refusal"] = {"kind": kind, "at": time.time()}
                    self.log(f"{self.label}: access gate refused ({kind}); gateway {self.gate.node} paused, "
                             f"waiting for the person")
                    self.on_event(self.label, {"ev": "refused", "kind": kind, "line": "", "notify": False})
                else:
                    self.stats["refusal"] = {"kind": kind, "line": common.redact(line), "at": time.time()}
                    self.log(f"{self.label}: access gate refused ({kind}): {common.redact(line)}; waiting for the person")
                    self.on_event(self.label, {"ev": "refused", "kind": kind, "line": common.redact(line)})
                if not self._await_person(kind):
                    return
                attempt = 0
                continue
            self.stats["disconnects"] += 1
            self.stats["state"] = "disconnected"
            if self.clock() - started > 600:
                attempt = 0  # it was up for a while: start the backoff over
            wait = BACKOFF[min(attempt, len(BACKOFF) - 1)]
            attempt += 1
            self.log(f"{self.label}: disconnected ({common.redact(line)}); reconnecting in {wait}s")
            self.stop.wait(wait)

    def _await_person(self, kind) -> bool:
        """True when it is time to try again (see APPROVAL_POLL); False when the bridge is stopping."""
        wait = self.wait or self.stop.wait
        baseline, since = self.whoami(), self.clock()
        while not self.stop.is_set():
            wait(APPROVAL_POLL)
            if self.stop.is_set():
                return False
            now = self.whoami()
            if now and baseline and now != baseline:
                self.log(f"{self.label}: access approval renewed ({now}); reconnecting")
                return True
            baseline = baseline or now
            if kind == "renew_required" and self.renew_retry and self.clock() - since >= self.renew_retry:
                self.log(f"{self.label}: still waiting for reapproval; trying once")
                return True
        return False

    def close(self) -> bool:
        ok = True
        with self.lock:
            self._closed = True
            self.stop.set()
            proc = self.proc
            pgid = self._proc_pgid
            proc_mode = self._proc_mode
            hello_sent = self._hello_sent
            ping_dones = list(self._ping_dones)
            uncleaned = list(self._uncleaned_procs)
        for ev in ping_dones:
            ev.set()
        if proc is not None:
            # Never append a watch stop frame to one-shots or un-hello'd links, and always revoke
            # admission / kill BEFORE closing stdin so buffered one-shots cannot launch on EOF.
            if hello_sent and proc_mode == "watch":
                try:
                    self._send({"op": "stop"}, allow_closed=True)
                except Exception:
                    pass
            if isinstance(proc, subprocess.Popen) and pgid is not None:
                try:
                    os.killpg(pgid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                except PermissionError:
                    ok = False
                except OSError:
                    pass
            try:
                proc.kill()
            except Exception:
                ok = False
            try:
                if proc.stdin:
                    proc.stdin.close()
            except (OSError, ValueError):
                pass
        for up, up_gid in uncleaned:
            if up is proc:
                continue
            if isinstance(up, subprocess.Popen) and up_gid is not None:
                try:
                    os.killpg(up_gid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                except PermissionError:
                    ok = False
                except OSError:
                    pass
            try:
                up.kill()
            except Exception:
                ok = False
        return ok

    def join_pingers(self, timeout=None) -> bool:
        ok = True
        with self.lock:
            threads = list(self._pinger_threads)
        cur = threading.current_thread()
        deadline = None if timeout is None else (time.monotonic() + max(0.0, float(timeout)))
        for t in threads:
            if t is not cur and t.ident is not None:
                try:
                    rem = None if deadline is None else max(0.0, deadline - time.monotonic())
                    t.join(timeout=rem)
                    if t.is_alive():
                        ok = False
                except Exception:
                    ok = False
        return ok

    def stop_and_join(self, timeout: float = 10.0) -> bool:
        """Close link admission, terminate any active or retained connections, wait for run_once() and
        pinger threads within `timeout`, verify underlying cleanup confirmation, and return True only when
        everything stopped."""
        eff = 10.0 if timeout is None else max(0.0, float(timeout))
        deadline = time.monotonic() + eff
        close_ok = self.close()
        idle = self._idle_ev.wait(timeout=max(0.0, deadline - time.monotonic()))
        pingers_ok = self.join_pingers(timeout=max(0.0, deadline - time.monotonic()))
        with self.lock:
            candidates = []
            seen_ids = set()
            if self.proc is not None:
                candidates.append((self.proc, self._proc_pgid))
                seen_ids.add(id(self.proc))
            for item in self._uncleaned_procs:
                if id(item[0]) not in seen_ids:
                    candidates.append(item)
                    seen_ids.add(id(item[0]))
        all_procs_ok = True
        succeeded = []
        for p, g in candidates:
            rem = max(0.0, deadline - time.monotonic())
            try:
                if self._stop_proc(p, pgid=g, force_stop=True, timeout=rem):
                    succeeded.append(p)
                else:
                    all_procs_ok = False
            except Exception:
                all_procs_ok = False
        with self.lock:
            if succeeded:
                succ_ids = {id(p) for p in succeeded}
                self._uncleaned_procs = [(p, g) for p, g in self._uncleaned_procs if id(p) not in succ_ids]
                if self.proc is not None and id(self.proc) in succ_ids:
                    self.proc = None
                    self._proc_pgid = None
                    self._proc_mode = None
                    self._hello_sent = False
            if not (close_ok and idle and pingers_ok and all_procs_ok):
                self._cleanup_ok = False
            return bool(close_ok and idle and pingers_ok and all_procs_ok and self._cleanup_ok
                        and self.proc is None and not self._uncleaned_procs
                        and not self._launching and self._active_run_count == 0)


# ------------------------------------------------------------------ CLI
def _describe(rec):
    flags = []
    if rec.get("copy_mode"):
        flags.append("复制模式")
    if rec.get("foreground") is False:
        flags.append("不在前台")
    why = ",".join(rec.get("reasons") or []) or "可接入"
    return (f"  {rec.get('name') or '(无名)'}  pid {rec.get('pid')}  窗格 {rec.get('pane')}  "
            f"会话 {str(rec.get('sid'))[:8]}  {rec.get('cwd')}  -> {why}{(' ' + ' '.join(flags)) if flags else ''}")


def probe(labels):
    table = hosts()
    rc = 0
    for label in labels:
        target = table.get(label)
        if not target:
            print(f"{label}: 不在 REMOTE_HOSTS 里")
            rc = 1
            continue
        events = []
        link = HostLink(label, target, lambda _l, ev: events.append(ev), log=print)
        kind, line = link.run_once(mode="probe")
        hello = next((e for e in events if e.get("ev") == "hello"), {})
        snap = next((e for e in events if e.get("ev") == "sessions"), None)
        print(f"== {label} ({target}) host={hello.get('host')} python={hello.get('python')} "
              f"agent v{hello.get('version')}")
        if kind:
            print(f"  {access_gate.name()}拒绝（{kind}）：{common.redact(line)}")
            rc = 1
            continue
        if snap is None:
            print(f"  没拿到结果：{common.redact(line)}")
            rc = 1
            continue
        print(f"  tmux 窗格 {snap.get('panes')} 个；可接入 {len(snap['sessions'])}，不接 {len(snap['rejected'])}，"
              f"有 Claude 进程但没有可用会话文件 {len(snap['orphans'])}")
        for rec in snap["sessions"] + snap["rejected"]:
            print(_describe(rec))
        for o in snap["orphans"]:
            print(f"  ⚠️ 没有会话文件的 Claude：pid {o['pid']} 窗格 {o['pane']}（tmux 会话 {o['session']}）")
        print(f"  这次 ssh 输出：1 条命令，{link.stats['lines']} 行 / {link.stats['bytes']} 字节输出")
    return rc


def trial(labels, hours, log_path, stats_path, notify=None):
    """Dry run: keep the connections, log session changes and refusals, write counters. Posts nothing to groups."""
    table = hosts()
    log_file = common.open_private_append(log_path)
    lock = threading.Lock()

    def log(msg):
        with lock:
            log_file.write(time.strftime("[%Y-%m-%d %H:%M:%S] ") + msg + "\n")
            log_file.flush()

    last_names = {}

    def on_event(label, ev):
        kind = ev.get("ev")
        if kind == "sessions":
            now = {(r.get("name"), r.get("pane"), str(r.get("sid"))[:8]) for r in ev["sessions"]}
            before = last_names.get(label)
            if before is None or now != before:
                log(f"{label}: gen {ev.get('gen')} 可接入 {sorted(now)}; 不接 {len(ev['rejected'])}; "
                    f"没有会话文件 {len(ev['orphans'])}")
            last_names[label] = now
        elif kind in ("hello", "bye", "error", "refused", "reset", "skipped"):
            log(f"{label}: {json.dumps(ev, ensure_ascii=False)[:300]}")
            if kind == "refused" and notify:
                notify(f"远端只读试运行：{label} 被{access_gate.name()}拒绝（{ev.get('kind')}），已停止重连。"
                       f"原文：{ev.get('line')}")

    links = [HostLink(lb, table[lb], on_event, log) for lb in labels if lb in table]
    threads = [threading.Thread(target=lk.run, daemon=True) for lk in links]
    for t in threads:
        t.start()
    started = time.time()
    deadline = started + hours * 3600
    log(f"trial start: {', '.join(lk.label for lk in links)} for {hours} h")
    try:
        while time.time() < deadline and any(t.is_alive() for t in threads):
            common.write_json(stats_path, {"started": started, "hours": hours, "updated": time.time(),
                                           "hosts": {lk.label: lk.stats for lk in links}})
            time.sleep(30)
    finally:
        for lk in links:
            lk.close()
        common.write_json(stats_path, {"started": started, "hours": hours, "updated": time.time(), "ended": True,
                                       "hosts": {lk.label: lk.stats for lk in links}})
        log("trial end: " + json.dumps({lk.label: {k: lk.stats[k] for k in ("connects", "disconnects", "lines",
                                                                              "bytes", "state")} for lk in links}))
    return 0


def selfcheck(limit=30, max_mb=200):
    """Real local transcripts: TurnTracker + delivered() on raw entries vs on the agent's projection (no caps or
    redaction, to check the field selection itself). Reads only local files; nothing is sent anywhere."""
    import remote_agent
    import transcript
    files = sorted(transcript.PROJECTS.glob("*/*.jsonl"), key=lambda f: f.stat().st_mtime, reverse=True)
    files = [f for f in files if f.stat().st_size <= max_mb << 20 and b'"turn_duration"' in f.read_bytes()][:limit]
    checked = mismatched = total_turns = 0
    with patch_caps(remote_agent):
        for f in files:
            raw = []
            for line in f.read_bytes().split(b"\n"):
                try:
                    value = json.loads(line)
                except ValueError:
                    continue
                if isinstance(value, dict):
                    raw.append(value)
            proj = [p for p in (remote_agent.project(e) for e in raw) if p is not None]

            def turns(entries):
                tr, out = transcript.TurnTracker(), []
                for e in entries:
                    t = tr.feed(e)
                    if t:
                        out.append((t.prompt, t.origin, t.reply, t.error, tuple(t.prompts)))
                return out
            a, b = turns(raw), turns(proj)
            probes = [(t[0] or "")[:60] for t in a[-5:]]
            same = a == b and all(transcript.delivered(raw, x) == transcript.delivered(proj, x) for x in probes)
            checked += 1
            total_turns += len(a)
            if not same:
                mismatched += 1
                print(f"MISMATCH {f.name}: raw {len(a)} turns, projected {len(b)}")
    print(f"selfcheck: {checked} transcripts, {total_turns} turns, {mismatched} mismatched")
    return 1 if mismatched else 0


class patch_caps:
    def __init__(self, mod):
        self.mod = mod

    def __enter__(self):
        self.saved = self.mod._cap
        self.mod._cap = lambda text, limit: text

    def __exit__(self, *exc):
        self.mod._cap = self.saved


def _notify(text):
    from envpolicy import clean_env
    subprocess.run([sys.executable, str(HERE / "notify.py"), "--from", "lark-bridge"],
                   input=str(text or ""), text=True, capture_output=True, timeout=60, env=clean_env())


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("probe")
    p.add_argument("hosts", nargs="*")
    t = sub.add_parser("trial")
    t.add_argument("hosts", nargs="*")
    t.add_argument("--hours", type=float, default=26)
    t.add_argument("--log", default=str(HERE / "remote-trial.log"))
    t.add_argument("--stats", default=str(HERE / "remote-trial.json"))
    t.add_argument("--notify", action="store_true", help="访问控制拒绝时用 notify.py 发到 lark-bridge 群")
    sub.add_parser("selfcheck")
    a = ap.parse_args(argv)
    if a.cmd == "selfcheck":
        return selfcheck()
    labels = a.hosts or list(hosts())
    if a.cmd == "probe":
        return probe(labels)
    return trial(labels, a.hours, a.log, a.stats, notify=_notify if a.notify else None)


if __name__ == "__main__":
    sys.exit(main())
