"""Herdr 0.9.x bridge-side adapter. Importing this module has no side effects.

Only controls existing, explicitly bound agents: Claude Code, and also Codex and agy (remote_agent.AGENT_KINDS;
what is known about the latter two is in remote_agent.py, "Codex and agy sessions"). It does not launch Claude,
install hooks, choose permissions, read ~/.claude, or configure Lark. No retries are
made after input delivery errors: the caller must resolve uncertain delivery.
The caller must authenticate the sender and redact text before forwarding to Lark.
"""
import contextlib
import inspect
import json
import os
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import envpolicy  # noqa: E402
import platforms  # noqa: E402
import remote_agent


class AdapterError(RuntimeError):
    def __init__(self, code: str):
        self.code = code
        # Raw CLI output and argv may contain secrets or private prompts.
        super().__init__(code)


@dataclass(frozen=True)
class Binding:
    session: str
    workspace_id: str
    pane_id: str
    terminal_id: str
    native_session_kind: str
    native_session_value: str
    pid: int
    kind: str = "claude"   # claude / codex / agy (herdr's agent kind; also the foreground process name)


process_argv = platforms.process_argv  # exact command line of a local process (platforms.py)


def parent_shell(pid: int) -> bool:
    """Whether this process was started straight from an interactive shell (so the shell is still there to start
    it again after it exits)."""
    cenv = envpolicy.clean_env()
    try:
        ppid = subprocess.run(["ps", "-o", "ppid=", "-p", str(int(pid))], capture_output=True, text=True,
                              timeout=10, env=cenv).stdout.strip()
        comm = subprocess.run(["ps", "-o", "comm=", "-p", ppid], capture_output=True, text=True,
                              timeout=10, env=cenv).stdout.strip()
    except (OSError, subprocess.SubprocessError, ValueError):
        return False
    return os.path.basename(comm.lstrip("-")) in remote_agent.SHELLS


def pid_alive(pid: int) -> bool:
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except (PermissionError, ValueError, OSError):
        return True


def input_box_draft(screen: str) -> str:
    """Text sitting in Claude Code's input box on a plain screen ("" if empty or only the "Try ..." hint)."""
    lines = [l.strip() for l in (screen or "").splitlines() if l.strip().startswith(("❯", ">"))]
    if not lines:
        return ""
    text = re.sub(r"^[❯>]\s?", "", lines[-1]).strip()
    return "" if not text or text.startswith('Try "') else text


IDLE_SHELLS = frozenset({"zsh", "bash", "sh", "fish", "dash", "ksh", "tcsh", "csh"})


class HerdrAdapter:
    """Pin server, workspace, terminal, native session, and foreground PID.

    Agent identity checks precede every read/input. Herdr's agent surface also
    refuses ordinary shell panes. There is still a small race between the check
    and command; this CLI does not offer an atomic expected-session precondition.
    """
    KEYS = frozenset({
        "up", "down", "left", "right", "enter", "esc", "tab", "shift+tab",
        "space", "backspace", "y", "n", *"123456789",
    })

    def __init__(self, executable: str, session: str,
                 allowed_workspace_ids: Sequence[str],
                 run: Callable = subprocess.run,
                 native_resolver: Optional[Callable[[int], Optional[Tuple[str, str]]]] = None,
                 kind_resolver: Optional[Callable] = None, home: str = None):
        if not executable or not isinstance(executable, str):
            raise AdapterError("missing_executable")
        if not isinstance(session, str) or not session.strip():
            raise AdapterError("explicit_session_required")
        if isinstance(allowed_workspace_ids, (str, bytes)) or not allowed_workspace_ids:
            raise AdapterError("workspace_allowlist_required")
        self.executable = executable
        self.session = self._session_name(session)
        self.allowed = frozenset(self._target(x) for x in allowed_workspace_ids)
        self.run = run
        # Without the herdr Claude hook, agent_session is absent. The resolver maps the verified foreground
        # claude PID to its native identity (~/.claude/sessions/<pid>.json -> sessionId).
        self.native_resolver = native_resolver
        # codex / agy: (kind, pid, cwd) -> {"sessionId", "transcript"} or None (remote_agent.native_session), cached
        # briefly because every read and keystroke re-checks the identity
        self.home = home or str(Path.home())
        self.kind_resolver = kind_resolver or (lambda kind, pid, cwd: remote_agent.native_session(
            kind, pid, self.home, cwd))
        self._native_cache: Dict[tuple, tuple] = {}
        self.kinds = frozenset(remote_agent.AGENT_KINDS)

    @staticmethod
    def _target(value: str) -> str:
        if (not isinstance(value, str) or not value or value.startswith("-")
                or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value)):
            raise AdapterError("invalid_target")
        return value

    @staticmethod
    def _session_name(value: str) -> str:
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_.][A-Za-z0-9_.-]{0,63}", value):
            raise AdapterError("invalid_target")
        return value

    @staticmethod
    def _agent_name(value: str, fallback: str = "agent") -> str:
        if not isinstance(value, str) or not value.strip():
            raise AdapterError("invalid_target")
        return remote_agent.safe_herdr_name(value, fallback)

    def _env(self) -> Dict[str, str]:
        # Allowlisted environment only; inherited socket/pane context never overrides the chosen server.
        return envpolicy.clean_env(extra={"HERDR_SESSION": self.session})

    def _call(self, args: List[str], raw: bool = False):
        kw = {"capture_output": True, "env": self._env(), "timeout": 15}
        if not raw:
            kw["text"] = True
        try:
            result = self.run([self.executable] + args, **kw)
        except subprocess.TimeoutExpired:
            raise AdapterError("timeout_delivery_may_be_unknown") from None
        except OSError:
            raise AdapterError("herdr_unavailable") from None
        if result.returncode:
            code = "herdr_command_failed"
            try:
                err_raw = result.stderr
                if isinstance(err_raw, (bytes, bytearray)):
                    err_raw = bytes(err_raw).decode("utf-8", "replace")
                value = json.loads(err_raw)
                candidate = value.get("error", {}).get("code", "")
                if re.fullmatch(r"[a-z][a-z0-9_]{0,79}", candidate):
                    code = candidate
            except (ValueError, TypeError, AttributeError):
                pass
            raise AdapterError(code)
        if raw:
            out = result.stdout
            if isinstance(out, (bytes, bytearray)):
                try:
                    return bytes(out).decode("utf-8", "strict")
                except UnicodeDecodeError:
                    raise AdapterError("invalid_herdr_response") from None
            if not isinstance(out, str):
                raise AdapterError("invalid_herdr_response")
            return out
        try:
            value = json.loads(result.stdout)
            if not isinstance(value, dict) or "error" in value:
                raise ValueError()
            result_value = value["result"]
            if not isinstance(result_value, dict):
                raise ValueError()
            return result_value
        except (ValueError, TypeError, KeyError):
            raise AdapterError("invalid_herdr_response") from None

    def list_agents(self) -> List[dict]:
        result = self._call(["agent", "list"])
        if result.get("type") != "agent_list" or not isinstance(result.get("agents"), list):
            raise AdapterError("invalid_agent_list")
        # Keep metadata only. Do not expose unknown future response fields.
        keys = ("name", "workspace_id", "pane_id", "terminal_id", "agent_status",
                "agent_session", "interactive_ready", "agent", "cwd")
        return [{k: a.get(k) for k in keys} for a in result["agents"]
                if isinstance(a, dict) and a.get("agent") in self.kinds
                and a.get("workspace_id") in self.allowed]

    def _agent(self, pane_id: str) -> dict:
        result = self._call(["agent", "get", self._target(pane_id)])
        agent = result.get("agent")
        if result.get("type") != "agent_info" or not isinstance(agent, dict):
            raise AdapterError("invalid_agent_response")
        if agent.get("workspace_id") not in self.allowed:
            raise AdapterError("workspace_not_allowed")
        if agent.get("pane_id") != pane_id or agent.get("agent") not in self.kinds:
            raise AdapterError("not_expected_claude_agent")
        return agent

    def _pid(self, pane_id: str, kind: str = "claude") -> int:
        result = self._call(["pane", "process-info", "--pane", pane_id])
        info = result.get("process_info")
        if (result.get("type") != "pane_process_info" or not isinstance(info, dict)
                or info.get("pane_id") != pane_id):
            raise AdapterError("invalid_process_response")
        processes = info.get("foreground_processes", [])
        if not isinstance(processes, list):
            raise AdapterError("invalid_process_response")
        pids = set()
        for process in processes:
            if not isinstance(process, dict):
                continue
            argv0 = process.get("argv0")
            pid = process.get("pid")
            if (isinstance(argv0, str) and Path(argv0).name == kind
                    and type(pid) is int and pid > 0):
                pids.add(pid)
        # No full argv/cmdline leaves this function or is written to disk.
        if len(pids) != 1:
            raise AdapterError("claude_foreground_pid_not_unique")
        return pids.pop()

    def _binding(self, agent: dict, *, fresh: bool = False) -> Binding:
        terminal_id = agent.get("terminal_id")
        if not isinstance(terminal_id, str) or not terminal_id:
            raise AdapterError("terminal_identity_required")
        native = agent.get("agent_session")
        kind = agent.get("agent") or "claude"
        pid = self._pid(agent["pane_id"], kind)
        if kind != "claude":
            # codex / agy: their own lock files (or the codex thread list) name the session; "pid" until there is one
            info = self.native_info(kind, pid, agent.get("cwd"), fresh=fresh)
            kind_, value = ("id", info["sessionId"]) if info else ("pid", str(pid))
            return Binding(self.session, agent["workspace_id"], agent["pane_id"], terminal_id, kind_, value, pid, kind)
        if (isinstance(native, dict) and native.get("agent") == "claude"
                and native.get("kind") in ("id", "path")
                and isinstance(native.get("value"), str) and native["value"]):
            kind, value = native["kind"], native["value"]
        elif self.native_resolver is not None:
            resolved = self.native_resolver(pid)
            # "pid" is provisional: Claude is up but has not created its session yet (startup dialog such as
            # folder trust). Once the session file appears the identity changes and callers must rebind.
            if (not isinstance(resolved, tuple) or len(resolved) != 2 or resolved[0] not in ("id", "path", "pid")
                    or not isinstance(resolved[1], str) or not resolved[1]):
                raise AdapterError("native_session_identity_required")
            kind, value = resolved
        else:
            raise AdapterError("native_session_identity_required")
        return Binding(self.session, agent["workspace_id"], agent["pane_id"],
                       terminal_id, kind, value, pid)

    NATIVE_TTL = 15

    def native_info(self, kind: str, pid: int, cwd: str = None, *, fresh: bool = False) -> Optional[dict]:
        key = (kind, pid)
        hit = self._native_cache.get(key)
        now = time.monotonic()
        if not fresh and hit and now - hit[0] < self.NATIVE_TTL:
            return hit[1]
        try:
            info = self.kind_resolver(kind, pid, cwd)
        except Exception:
            info = None
        info = info if isinstance(info, dict) and isinstance(info.get("sessionId"), str) else None
        self._native_cache = {k: v for k, v in self._native_cache.items() if now - v[0] < self.NATIVE_TTL}
        self._native_cache[key] = (now, info)
        return info

    def bind(self, pane_id: str) -> Binding:
        return self._binding(self._agent(pane_id))

    def _check(self, binding: Binding, *, fresh: bool = False) -> dict:
        if binding.session != self.session or binding.workspace_id not in self.allowed:
            raise AdapterError("binding_outside_scope")
        agent = self._agent(binding.pane_id)
        if self._binding(agent, fresh=fresh) != binding:
            raise AdapterError("agent_identity_changed")
        return agent

    def read(self, binding: Binding, lines: int = 45) -> str:
        if type(lines) is not int or not 1 <= lines <= 500:
            raise AdapterError("invalid_line_count")
        self._check(binding)
        return self._call(["agent", "read", binding.pane_id, "--source", "visible",
                           "--lines", str(lines)], raw=True)

    def read_for_trust(self, binding: Binding, lines: int = 45) -> Optional[str]:
        """Read preserved raw screen output without universal-newline conversion for folder-trust verification."""
        try:
            raw = self.read(binding, lines)
        except AdapterError:
            return None
        return raw if isinstance(raw, str) else None

    def read_ansi(self, binding: Binding) -> str:
        """The visible screen with colours (a dim placeholder in the input box is not a draft)."""
        self._check(binding)
        return self._call(["pane", "read", binding.pane_id, "--source", "visible", "--format", "ansi"], raw=True)

    def prompt(self, binding: Binding, text: str,
               write_guard: Optional[Callable[[], Any]] = None) -> dict:
        try:
            text = remote_agent.sanitize_terminal_text(text, action="prompt")
        except ValueError as exc:
            code = str(exc)
            raise AdapterError("invalid_prompt" if code == "empty_text" else code) from None
        guard = write_guard if callable(write_guard) else contextlib.nullcontext
        agent = self._check(binding, fresh=True)
        if agent.get("agent_status") == "blocked":
            raise AdapterError("agent_blocked")
        if agent.get("agent_status") not in ("idle", "done", "working"):
            raise AdapterError("agent_not_ready")
        # v0.9.0 consumes text as the second positional argument, even --help.
        # Its parser does NOT support inserting an extra -- before this text.
        # prompt submits Enter itself; NEVER append a second send-keys Enter.
        with guard():
            return self._call(["agent", "prompt", binding.pane_id, text])

    def _read_expected_menu_screen(self, binding: Binding, expected_menu: dict) -> str:
        if expected_menu.get("mode") == "trust":
            scr = self.read_for_trust(binding, 45)
            if not isinstance(scr, str) or not scr:
                raise AdapterError("capture_failed")
            return scr
        return self.read(binding, 45)

    def send_keys(self, binding: Binding, keys: Sequence[str], *, human: bool,
                  require_blocked: bool = False, expected_menu: Optional[dict] = None,
                  write_guard: Optional[Callable[[], Any]] = None) -> dict:
        # Sender authentication is the caller's job. Untrusted bots and unauthorized senders get no keys.
        if human is not True:
            raise AdapterError("human_input_required")
        if isinstance(keys, (str, bytes)) or not keys:
            raise AdapterError("invalid_keys")
        normalized = []
        for key in keys:
            if not isinstance(key, str):
                raise AdapterError("invalid_keys")
            key = key.lower()
            key = "esc" if key == "escape" else key
            if key not in self.KEYS:
                raise AdapterError("key_not_allowed")
            normalized.append(key)
        if expected_menu is not None and not remote_agent.validate_expected_menu_spec(expected_menu):
            raise AdapterError("bad_expected_menu")
        eff_blocked = bool(require_blocked or expected_menu is not None)
        guard = write_guard if callable(write_guard) else contextlib.nullcontext
        agent = self._check(binding, fresh=True)
        if eff_blocked and agent.get("agent_status") != "blocked":
            raise AdapterError("not_in_menu")
        agent_home = getattr(self, "home", None)
        if expected_menu is not None:
            scr0 = self._read_expected_menu_screen(binding, expected_menu)
            ok_m, why_m = remote_agent.verify_expected_menu(
                scr0, expected_menu, phase="before", keys=normalized, step_index=0, agent_home=agent_home,
            )
            if not ok_m:
                raise AdapterError(why_m)
        if eff_blocked and len(normalized) > 1:
            if expected_menu is not None:
                res = {}
                for i, key in enumerate(normalized):
                    if i > 0:
                        try:
                            agent_after = self._check(binding, fresh=True)
                        except AdapterError as exc:
                            raise AdapterError(f"delivery_unknown:{exc.code}") from None
                        if agent_after.get("agent_status") != "blocked":
                            raise AdapterError("delivery_unknown:left_menu_before_enter")
                        try:
                            scr_after = self._read_expected_menu_screen(binding, expected_menu)
                        except AdapterError as exc:
                            raise AdapterError(f"delivery_unknown:{exc.code}") from None
                        phase = "before_enter" if (i == len(normalized) - 1 and key == "enter") else "after_step"
                        ok_m, why_m = remote_agent.verify_expected_menu(
                            scr_after, expected_menu, phase=phase, keys=normalized, step_index=i,
                            agent_home=agent_home,
                        )
                        if not ok_m:
                            raise AdapterError(f"delivery_unknown:{why_m}")
                    try:
                        with guard():
                            res = self._call(["agent", "send-keys", binding.pane_id, key])
                    except AdapterError as exc:
                        if i > 0 and exc.code != "leadership_lost" and not exc.code.startswith("delivery_unknown:"):
                            raise AdapterError(f"delivery_unknown:{exc.code}") from None
                        raise
                return res
            with guard():
                self._call(["agent", "send-keys", binding.pane_id] + normalized[:-1])
            try:
                agent_after = self._check(binding, fresh=True)
            except AdapterError as exc:
                raise AdapterError(f"delivery_unknown:{exc.code}") from None
            if agent_after.get("agent_status") != "blocked":
                raise AdapterError("delivery_unknown:left_menu_before_enter")
            try:
                with guard():
                    return self._call(["agent", "send-keys", binding.pane_id, normalized[-1]])
            except AdapterError as exc:
                if exc.code == "leadership_lost" or exc.code.startswith("delivery_unknown:"):
                    raise
                raise AdapterError(f"delivery_unknown:{exc.code}") from None
        with guard():
            return self._call(["agent", "send-keys", binding.pane_id] + normalized)

    def status(self, binding: Binding) -> str:
        return str(self._check(binding).get("agent_status") or "unknown")

    def relaunch(self, binding: Binding, *, name: str, sid: str, model: str = None, effort: str = None,
                 human: bool, sleep: Callable = time.sleep, clock: Callable = time.monotonic,
                 argv_of: Callable = None, shell_of: Callable = None, alive: Callable = None,
                 write_guard: Optional[Callable[[], Any]] = None) -> dict:
        """The owner's /model or /effort: /exit this idle session, then start the same session id again in the same
        pane with the new --model / --effort (Claude Code's own /model and /effort would also change the default
        for every new session). Humans only; refused while busy or with a draft in the input box."""
        if human is not True:
            raise AdapterError("human_input_required")
        guard = write_guard if callable(write_guard) else contextlib.nullcontext
        agent = self._check(binding)
        status = str(agent.get("agent_status") or "unknown")
        if status not in ("idle", "done"):
            raise AdapterError("not_ready:" + status)
        claude = binding.kind == "claude"
        screen = self.read(binding, 45)
        if input_box_draft(screen) if claude else remote_agent.kind_draft(binding.kind, self.read_ansi(binding)):
            raise AdapterError("draft_in_input_box")
        if claude and remote_agent.background_work(screen):
            raise AdapterError("background_work")
        if not (shell_of or parent_shell)(binding.pid):
            raise AdapterError("no_shell_in_pane")
        argv = (argv_of or process_argv)(binding.pid)
        if not argv:
            raise AdapterError("cmdline_unreadable")
        try:
            args = remote_agent.kind_relaunch_args(binding.kind, argv, sid, model, effort)
        except ValueError as exc:
            raise AdapterError("unknown_start_flag:" + re.sub(r"[^A-Za-z0-9_\-]", "", str(exc))[:40]) from None
        if write_guard is not None:
            try:
                accepts_wg = "write_guard" in inspect.signature(self.prompt).parameters
            except (TypeError, ValueError):
                accepts_wg = False
            if accepts_wg:
                self.prompt(binding, "/exit", write_guard=write_guard)
            else:
                with guard():
                    self.prompt(binding, "/exit")
        else:
            self.prompt(binding, "/exit")
        deadline = clock() + 20
        while (alive or pid_alive)(binding.pid):
            try:
                dialog = claude and remote_agent.exit_dialog(self.read(binding, 30))
            except AdapterError:
                dialog = False  # it is on its way out
            if dialog:  # background work after all: answer "Stay", nothing is stopped
                with guard():
                    self._call(["agent", "send-keys", binding.pane_id, "esc"], raw=True)
                raise AdapterError("background_work")
            if clock() >= deadline:
                raise AdapterError("exit_timeout")
            sleep(0.5)
        # herdr notices the exit a moment later; starting before that fails, so wait for the pane to be free
        free_by = clock() + 10
        while clock() < free_by:
            try:
                if not any(a.get("pane_id") == binding.pane_id for a in self.list_agents()):
                    break
            except AdapterError:
                pass
            sleep(0.5)
        code = "relaunch_failed"
        safe_name = self._agent_name(name, binding.kind)
        cmd = [self.executable, "agent", "start", safe_name, "--kind", binding.kind,
               "--pane", binding.pane_id, "--timeout", "60000", "--"] + args
        env = self._env()
        for attempt in range(4):
            try:
                with guard():
                    result = self.run(cmd, capture_output=True, text=True, env=env, timeout=90)
            except (subprocess.TimeoutExpired, OSError):
                raise AdapterError("relaunch_unknown") from None
            if not result.returncode or "agent_not_ready" in (result.stderr or ""):
                return {"stage": "submitted", "relaunched": True, "args": args}
            try:
                found = json.loads(result.stderr).get("error", {}).get("code", "")
                code = "relaunch_failed:" + found if re.fullmatch(r"[a-z][a-z0-9_]{0,79}", found) else code
            except (ValueError, TypeError, AttributeError):
                pass
            sleep(2)
        raise AdapterError(code)

    def argv_of(self, pid: int) -> List[str]:
        return process_argv(pid)

    def socket_path(self) -> Path:
        """This server's api socket (herdr's default place; a server started with XDG_CONFIG_HOME set would differ)."""
        return Path(self.home) / ".config" / "herdr" / "sessions" / self.session / "herdr.sock"

    def server_fingerprint(self):
        """("inode:birth", birth) of this server's socket, which herdr makes anew each time it starts: a different
        value means the server restarted (its panes came back as empty shells). None when it cannot be read."""
        try:
            st = self.socket_path().stat()
        except OSError:
            return None
        born = getattr(st, "st_birthtime", None) or st.st_ctime
        return f"{st.st_ino}:{int(born)}", float(born)

    def _reusable(self, pane_id: str, workspace_id: str, cwd: str) -> bool:
        """The session's own pane, kept by herdr across a restart, may take it back only if it is still exactly that
        pane (same workspace, same folder), no agent runs there, and only an idle shell is in its foreground."""
        try:
            panes = self._call(["pane", "list"]).get("panes")
            pane = next((p for p in panes or [] if isinstance(p, dict) and p.get("pane_id") == pane_id), None)
            if not pane or pane.get("workspace_id") != workspace_id or pane.get("agent_status") != "unknown":
                return False
            if os.path.realpath(pane.get("cwd") or "") != os.path.realpath(cwd):
                return False
            if any(a.get("pane_id") == pane_id for a in self._call(["agent", "list"]).get("agents") or []
                   if isinstance(a, dict)):
                return False
            info = self._call(["pane", "process-info", "--pane", pane_id]).get("process_info") or {}
        except AdapterError:
            return False
        procs = info.get("foreground_processes")
        shell = info.get("shell_pid")
        return (info.get("pane_id") == pane_id and isinstance(procs, list) and bool(procs) and type(shell) is int
                and info.get("foreground_process_group_id") == shell
                and all(isinstance(x, dict) and x.get("pid") == shell and Path(str(x.get("argv0") or "")).name
                        .lstrip("-") in IDLE_SHELLS for x in procs))

    def resume_session(self, workspace_id: str, cwd: str, name: str, args: Sequence[str], label: str,
                       kind: str = "claude", preferred_pane: str = None,
                       write_guard: Optional[Callable[[], Any]] = None) -> dict:
        """After the Mac or herdr restarted: the session started again with `claude <args>` (args carry --resume
        <its id>; for codex / agy see remote_agent.kind_relaunch_args). In its own old pane when herdr kept it as an
        idle shell (preferred_pane, checked by _reusable), so restarts do not pile up empty tabs; else in a new tab."""
        if kind not in self.kinds:
            raise AdapterError("unknown_agent_kind")
        if workspace_id not in self.allowed:
            raise AdapterError("binding_outside_scope")
        guard = write_guard if callable(write_guard) else contextlib.nullcontext
        reused = bool(preferred_pane) and self._reusable(self._target(preferred_pane), workspace_id, cwd)
        created_tab_id = None
        if reused:
            pane = preferred_pane
        else:
            with guard():
                created = self._call(["tab", "create", "--workspace", self._target(workspace_id), "--cwd", cwd,
                                      "--label", label[:60] or name, "--no-focus"])
            if isinstance(created, dict):
                pane = (created.get("root_pane") or {}).get("pane_id") or created.get("pane_id")
                created_tab_id = created.get("tab_id") or (created.get("tab") or {}).get("tab_id")
            else:
                pane = None
        if not isinstance(pane, str) or not pane:
            raise AdapterError("tab_create_returned_no_pane")
        cmd = [self.executable, "agent", "start", self._agent_name(name, kind), "--kind", kind,
               "--pane", pane, "--timeout", "60000", "--"] + list(args)
        env = self._env()
        try:
            with guard():
                result = self.run(cmd, capture_output=True, text=True, env=env, timeout=90)
        except (subprocess.TimeoutExpired, OSError):
            raise AdapterError("resume_unknown") from None
        except AdapterError as exc:
            if created_tab_id and exc.code == "resume_revoked":
                try:
                    self._call(["tab", "close", created_tab_id])
                except Exception:
                    pass
            raise
        if result.returncode and "agent_not_ready" not in (result.stderr or ""):
            raise AdapterError("resume_failed")
        return {"pane": pane, "reused": reused}

    def type_text(self, binding: Binding, text: str, *, human: bool,
                  expected_menu: Optional[dict] = None,
                  write_guard: Optional[Callable[[], Any]] = None) -> dict:
        """Literal text then Enter, for a custom answer inside a menu (`/type`). Authorized owner only, blocked menu only.

        agent prompt refuses blocked agents by design, so menus use pane send-text after the identity and menu checks.
        """
        if human is not True:
            raise AdapterError("human_input_required")
        if expected_menu is not None and not remote_agent.validate_expected_menu_spec(expected_menu):
            raise AdapterError("bad_expected_menu")
        try:
            text = remote_agent.sanitize_terminal_text(text, action="type")
        except ValueError as exc:
            code = str(exc)
            raise AdapterError("invalid_prompt" if code == "empty_text" else code) from None
        guard = write_guard if callable(write_guard) else contextlib.nullcontext
        agent = self._check(binding, fresh=True)
        if agent.get("agent_status") != "blocked":
            raise AdapterError("not_in_menu")
        agent_home = getattr(self, "home", None)
        if expected_menu is not None:
            scr0 = self._read_expected_menu_screen(binding, expected_menu)
            ok_m, why_m = remote_agent.verify_expected_menu(
                scr0, expected_menu, phase="before", agent_home=agent_home,
            )
            if not ok_m:
                raise AdapterError(why_m)
        with guard():
            self._call(["pane", "send-text", binding.pane_id, text])
        try:
            agent_after = self._check(binding, fresh=True)
        except AdapterError as exc:
            raise AdapterError(f"delivery_unknown:{exc.code}") from None
        if agent_after.get("agent_status") != "blocked":
            raise AdapterError("delivery_unknown:left_menu_before_enter")
        if expected_menu is not None:
            try:
                scr_after = self._read_expected_menu_screen(binding, expected_menu)
            except AdapterError as exc:
                raise AdapterError(f"delivery_unknown:{exc.code}") from None
            ok_m, why_m = remote_agent.verify_expected_menu(
                scr_after, expected_menu, phase="before_enter", typed_text=text, agent_home=agent_home,
            )
            if not ok_m:
                raise AdapterError(f"delivery_unknown:{why_m}")
        try:
            with guard():
                return self._call(["agent", "send-keys", binding.pane_id, "enter"])
        except AdapterError as exc:
            if exc.code == "leadership_lost" or exc.code.startswith("delivery_unknown:"):
                raise
            raise AdapterError(f"delivery_unknown:{exc.code}") from None
