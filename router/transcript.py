"""Read Claude Code session transcripts (~/.claude/projects/<cwd-mangled>/<sessionId>.jsonl).

Read new bytes every 2 s from a byte offset, keep a trailing half line for next time. A turn ends at a
`system` entry with subtype `turn_duration` (CLI 2.1.x) or an assistant entry flagged isApiErrorMessage. The reply is
the assistant text after the turn's last tool call; earlier text is narration. Sidechain (subagent) entries are skipped.
Checked against local 2.1.330 transcripts: CLI sessions write turn_duration, user prompts carry turnOrigin
(human/peer/task_notification), busy sessions log queue-operation enqueue entries with the queued text.
"""
import hashlib
import itertools
import json
import os
import re
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import List, Optional, Tuple

_UNSET = object()

PROJECTS = Path.home() / ".claude" / "projects"
SESSIONS = Path.home() / ".claude" / "sessions"


def project_dir(cwd: str, root: Path = PROJECTS) -> Path:
    return root / re.sub(r"[^A-Za-z0-9]", "-", cwd)


def transcript_path(cwd: str, session_id: str, root: Path = PROJECTS) -> Path:
    return project_dir(cwd, root) / f"{session_id}.jsonl"


def session_file(pid: int, root: Path = SESSIONS) -> Optional[dict]:
    """~/.claude/sessions/<pid>.json: sessionId, cwd, name (when set), kind, status."""
    try:
        data = json.loads((root / f"{int(pid)}.json").read_text())
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(data, dict) or not data.get("sessionId") or not data.get("cwd"):
        return None
    return data


class Tail:
    """Incremental JSONL reader. offset only advances past complete lines, tracked with descriptor-consistent fgen."""

    HEAD = 256

    @staticmethod
    def _parse_fgen(raw: Optional[str]) -> Optional[Tuple[str, str, int, str]]:
        if not isinstance(raw, str) or not raw:
            return None
        parts = raw.split(":")
        if len(parts) != 4:
            return None
        try:
            head_len = int(parts[2])
        except ValueError:
            return None
        if head_len < 0:
            return None
        return parts[0], parts[1], head_len, parts[3]

    @staticmethod
    def _fgen_from_file(f, head_len: Optional[int] = None) -> Tuple[str, int]:
        st = os.fstat(f.fileno())
        n = min(Tail.HEAD, st.st_size) if head_len is None else max(0, int(head_len))
        f.seek(0)
        head = f.read(n) if n > 0 else b""
        digest = hashlib.sha256(head).hexdigest()[:16]
        return f"{st.st_dev}:{st.st_ino}:{len(head)}:{digest}", st.st_size

    _RESET_SEQ = itertools.count(1)

    def _record_local_reset_locked(self, new_fgen: Optional[str], new_offset: int):
        self.fgen = new_fgen
        self.offset = new_offset
        self._reset_seen = True
        self._reset_epoch += 1
        self._reset_seq = next(self._RESET_SEQ)
        self._reset_offset = new_offset
        self._reset_fgen = new_fgen
        self._reset_id = uuid.uuid4().hex[:16]
        obs = getattr(self, "_reset_observer", None)
        if callable(obs):
            return (obs, self._reset_epoch, self._reset_id, new_offset, new_fgen, self._reset_seq)
        return None

    @staticmethod
    def _dispatch_reset_notify(reset_notify) -> None:
        if reset_notify is None:
            return
        obs, ep, rid, off, fg, seq = reset_notify
        try:
            try:
                obs(ep, rid, off, fg, reset_seq=seq)
            except TypeError:
                obs(ep, rid, off, fg)
        except Exception:
            pass

    def _validate_open_file_locked(self, f, expected_offset: int) -> Tuple[bool, int, Optional[tuple]]:
        """Validate open file descriptor `f` against `(self.fgen, expected_offset)` under `self.lock`.
        Returns `(was_reset, size, reset_notify)`."""
        if self.fgen is None:
            live_fgen, size = self._fgen_from_file(f, head_len=None)
            if size < expected_offset:
                notify = self._record_local_reset_locked(live_fgen, size)
                return True, size, notify
            self.fgen = live_fgen
            return False, size, None
        parsed = self._parse_fgen(self.fgen)
        if parsed is None:
            live_fgen, size = self._fgen_from_file(f, head_len=None)
            notify = self._record_local_reset_locked(live_fgen, size)
            return True, size, notify
        exp_dev, exp_ino, exp_head_len, _ = parsed
        if exp_head_len == 0:
            st = os.fstat(f.fileno())
            if str(st.st_dev) == exp_dev and str(st.st_ino) == exp_ino and st.st_size >= expected_offset:
                if st.st_size > 0:
                    self.fgen, size = self._fgen_from_file(f, head_len=None)
                else:
                    size = st.st_size
                return False, size, None
            live_fgen, size = self._fgen_from_file(f, head_len=None)
            notify = self._record_local_reset_locked(live_fgen, size)
            return True, size, notify
        live_fgen, size = self._fgen_from_file(f, head_len=exp_head_len)
        if live_fgen != self.fgen or size < expected_offset:
            fresh_fgen, size = self._fgen_from_file(f, head_len=None)
            notify = self._record_local_reset_locked(fresh_fgen, size)
            return True, size, notify
        return False, size, None

    def __init__(self, path: Path, offset: Optional[int] = None, fgen: Optional[str] = None):
        self.path = Path(path)
        self.lock = threading.Lock()
        self.fgen: Optional[str] = fgen if isinstance(fgen, str) and fgen else None
        self.skipped_oversized = 0
        self._reset_seen = False
        self._reset_epoch = 0
        self._reset_seq = 0
        self._reset_offset: Optional[int] = None
        self._reset_fgen: Optional[str] = self.fgen
        self._reset_id: Optional[str] = None
        self._reset_observer = None
        self._last_read_envelope: Optional[dict] = None
        notify = None
        with self.lock:
            try:
                with open(self.path, "rb") as f:
                    if offset is None:  # attach at the end: never replay history
                        self.fgen, self.offset = self._fgen_from_file(f, head_len=None)
                    else:
                        self.offset = offset
                        _, _, notify = self._validate_open_file_locked(f, offset)
            except OSError:
                self.offset = 0 if offset is None else offset
        self._dispatch_reset_notify(notify)

    def set_reset_observer(self, fn) -> None:
        with self.lock:
            self._reset_observer = fn

    def _fence_state_locked(self) -> Tuple[int, Optional[int], Optional[str], bool, Optional[str], Optional[str], int]:
        return (
            self._reset_epoch,
            self._reset_offset,
            self._reset_fgen if self._reset_epoch > 0 else self.fgen,
            self._reset_seen,
            self._reset_id,
            self.fgen,
            self._reset_seq,
        )

    def reconcile_reset(self, offset: Optional[int], fgen: Optional[str],
                        reset_id: Optional[str] = None, *,
                        expected_epoch=_UNSET,
                        expected_reset_id=_UNSET,
                        expected_reset_seq=_UNSET,
                        ledger_reset_seq: Optional[int] = None,
                        same_writer_instance: bool = False) -> tuple:
        """Atomically compare-and-apply an authoritative ledger reset boundary under `self.lock`.
        Returns `(applied, None, fence_state_tuple)` and invalidates any superseded read envelope."""
        with self.lock:
            if expected_epoch is not _UNSET and self._reset_epoch != expected_epoch:
                return (False, None, self._fence_state_locked())
            if expected_reset_id is not _UNSET and self._reset_id != expected_reset_id:
                return (False, None, self._fence_state_locked())
            if expected_reset_seq is not _UNSET and self._reset_seq != expected_reset_seq:
                return (False, None, self._fence_state_locked())
            rid_str = str(reset_id) if reset_id else None
            if same_writer_instance:
                if (ledger_reset_seq is not None and isinstance(ledger_reset_seq, int)
                        and not isinstance(ledger_reset_seq, bool) and self._reset_seq > ledger_reset_seq):
                    return (False, None, self._fence_state_locked())
                if (ledger_reset_seq is None and self._reset_epoch > 0
                        and rid_str and self._reset_id and self._reset_id != rid_str):
                    return (False, None, self._fence_state_locked())
            changed = bool(
                self._last_read_envelope is not None
                or (offset is not None and self.offset != offset)
                or (fgen and self.fgen != fgen)
                or (rid_str and self._reset_id != rid_str)
            )
            self._last_read_envelope = None
            if offset is not None:
                self.offset = offset
                self._reset_offset = offset
            if fgen:
                self.fgen = fgen
                self._reset_fgen = fgen
            if rid_str:
                self._reset_id = rid_str
            if changed:
                self._reset_epoch += 1
            self._reset_seen = False
            return (True, None, self._fence_state_locked())

    def commit_advance_checkpoint(self, offset: Optional[int], fgen: Optional[str] = None, *,
                                  start_offset: Optional[int] = None, entry_count: Optional[int] = None,
                                  expected_reset_epoch: Optional[int] = None) -> tuple:
        """Atomically verify `expected_reset_epoch` and `fgen` under `self.lock` before advancing
        the local cursor. Returns `(committed, None, fence_state_tuple)`."""
        with self.lock:
            if expected_reset_epoch is not None and self._reset_epoch != expected_reset_epoch:
                return (False, None, self._fence_state_locked())
            if fgen and self.fgen and self.fgen != fgen:
                return (False, None, self._fence_state_locked())
            if offset is not None and (self.offset is None or self.offset < offset):
                self.offset = offset
            return (True, None, self._fence_state_locked())

    @property
    def reset_epoch(self) -> int:
        with self.lock:
            return self._reset_epoch

    def cursor_state(self) -> Tuple[int, Optional[int], Optional[str]]:
        with self.lock:
            return (self._reset_epoch, self.offset, self.fgen)

    def fence_state(self) -> Tuple[int, Optional[int], Optional[str], bool, Optional[str], Optional[str], int]:
        with self.lock:
            return self._fence_state_locked()

    def consume_reset(self) -> bool:
        with self.lock:
            was = self._reset_seen
            self._reset_seen = False
            return was

    def _read_locked(self, limit: int = 4 << 20, *, clear_reset_seen: bool = False) -> Tuple[List[dict], Optional[tuple], dict]:
        start_offset = self.offset
        was_before = self._reset_seen
        notify = None
        out: List[dict] = []
        out_ends: List[Optional[int]] = []
        try:
            f = open(self.path, "rb")
        except OSError:
            env = {
                "entries": out,
                "entry_ends": out_ends,
                "start_offset": start_offset,
                "offset": self.offset,
                "fgen": self.fgen,
                "reset_epoch": self._reset_epoch,
                "reset_id": self._reset_id,
                "reset_offset": self._reset_offset,
                "was_reset": was_before,
            }
            self._last_read_envelope = env
            if clear_reset_seen:
                self._reset_seen = False
            return out, None, env
        with f:
            was_reset, size, notify = self._validate_open_file_locked(f, self.offset)
            if not was_reset and size != self.offset:
                while self.offset < size:
                    f.seek(self.offset)
                    data = f.read(limit)
                    if not data:
                        break
                    end = data.rfind(b"\n")
                    if end < 0:
                        if len(data) < limit:
                            break  # incomplete line still being written
                        # Single line longer than `limit`: scan forward in bounded chunks until its newline
                        # and skip it so subsequent valid lines are never permanently blocked.
                        skip_pos = self.offset + len(data)
                        found_nl = False
                        while True:
                            chunk = f.read(limit)
                            if not chunk:
                                break
                            nl = chunk.find(b"\n")
                            if nl >= 0:
                                skip_pos += nl + 1
                                found_nl = True
                                break
                            skip_pos += len(chunk)
                        if not found_nl:
                            break  # oversized line still has no terminating newline yet
                        self.skipped_oversized += 1
                        self.offset = skip_pos
                        continue
                    pos = self.offset
                    self.offset += end + 1
                    for line in data[:end].split(b"\n"):
                        line_end = pos + len(line) + 1
                        pos = line_end
                        try:
                            value = json.loads(line)
                        except ValueError:
                            continue
                        if isinstance(value, dict):
                            out.append(value)
                            out_ends.append(line_end)
                    break
        env = {
            "entries": out,
            "entry_ends": out_ends,
            "start_offset": start_offset,
            "offset": self.offset,
            "fgen": self.fgen,
            "reset_epoch": self._reset_epoch,
            "reset_id": self._reset_id,
            "reset_offset": self._reset_offset,
            "was_reset": bool(was_before or was_reset),
        }
        self._last_read_envelope = env
        if clear_reset_seen:
            self._reset_seen = False
        return out, notify, env

    def read_envelope(self, limit: Optional[int] = None) -> dict:
        if type(self).read is Tail.read and "read" not in self.__dict__:
            with self.lock:
                out, notify, env = self._read_locked(
                    (4 << 20) if limit is None else limit, clear_reset_seen=True,
                )
            self._dispatch_reset_notify(notify)
            return dict(env, entries=out)
        with self.lock:
            start_offset = self.offset
            was_before = self._reset_seen
        entries = self.read() if limit is None else self.read(limit=limit)
        with self.lock:
            env = self._last_read_envelope
            if isinstance(env, dict):
                if self._reset_epoch == env.get("reset_epoch"):
                    self._reset_seen = False
                return dict(env, entries=entries)
            return {
                "entries": [],
                "entry_ends": [],
                "start_offset": start_offset,
                "offset": self.offset,
                "fgen": self.fgen,
                "reset_epoch": self._reset_epoch,
                "reset_id": self._reset_id,
                "reset_offset": self._reset_offset,
                "was_reset": bool(was_before or True),
            }

    def read(self, limit: int = 4 << 20) -> List[dict]:
        with self.lock:
            out, notify, _ = self._read_locked(limit, clear_reset_seen=False)
        self._dispatch_reset_notify(notify)
        return out


# Claude Code (2.1.3xx) records a pasted prompt as <pasted_content id="..">..</pasted_content id="..">
_PASTED = re.compile(r'</?pasted_content(?:\s+id="[^"]*")?\s*>')


def _unwrap(text: str) -> str:
    return _PASTED.sub("", text).strip() if "pasted_content" in text else text


def prompt_text(entry: dict) -> Optional[str]:
    """Text of a real user prompt, or None for tool results / meta entries."""
    if entry.get("type") != "user" or entry.get("isMeta") or entry.get("isSidechain"):
        return None
    content = (entry.get("message") or {}).get("content")
    if isinstance(content, str):
        return _unwrap(content)
    if isinstance(content, list):
        if any(isinstance(c, dict) and c.get("type") == "tool_result" for c in content):
            return None
        texts = [c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text"]
        return _unwrap("\n".join(texts)) if texts else None
    return None


@dataclass
class Turn:
    prompt: Optional[str]
    origin: Optional[str]
    reply: str
    error: bool = False
    prompts: List[str] = field(default_factory=list)
    started: Optional[float] = None  # epoch seconds of the turn's first entry
    prompt_digests: List[tuple] = field(default_factory=list)  # [(prompt_full_sha256, probe_sha256), ...]


_HEX64 = re.compile(r"^[0-9a-f]{64}$")


def entry_prompt_digests(entry: dict, raw_text: Optional[str]) -> tuple:
    """Return pre-redaction (prompt_full_sha256, probe_sha256) for a user prompt entry.
    Uses projected metadata from remote_agent when present, else computes directly from raw local text."""
    full_h = entry.get("prompt_full_sha256")
    probe_h = entry.get("probe_sha256")
    full_ok = isinstance(full_h, str) and bool(_HEX64.match(full_h))
    probe_ok = isinstance(probe_h, str) and bool(_HEX64.match(probe_h))
    if full_ok and probe_ok:
        return full_h, probe_h
    if probe_ok and not full_ok:
        return None, probe_h
    return remote_agent.prompt_digests(raw_text or "")


_ISO_TS = re.compile(
    r"^(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2})(?:\.(\d+))?([Zz]|[+-]\d{2}:?\d{2})$"
)


def entry_time(entry: dict) -> Optional[float]:
    """Epoch seconds of an entry's ISO timestamp (including 9-digit nanoseconds), or None."""
    ts = entry.get("timestamp") or entry.get("created_at")  # agy steps carry created_at
    if not isinstance(ts, str):
        return None
    m = _ISO_TS.match(ts.strip())
    if not m:
        return None
    base, frac, tz = m.groups()
    base = base.replace(" ", "T")
    tz_norm = "+0000" if tz in ("Z", "z") else tz.replace(":", "")
    try:
        if frac is not None:
            # Truncate beyond 6 digits rather than rounding (avoids rolling .9999999 into second 60).
            us = frac[:6].ljust(6, "0")
            return datetime.strptime(f"{base}.{us}{tz_norm}", "%Y-%m-%dT%H:%M:%S.%f%z").timestamp()
        return datetime.strptime(f"{base}{tz_norm}", "%Y-%m-%dT%H:%M:%S%z").timestamp()
    except ValueError:
        return None


def _is_claude_interrupt(entry: dict, text: Optional[str]) -> bool:
    if isinstance(text, str):
        s = text.strip()
        if s.startswith("[Request interrupted by user") and s.endswith("]"):
            return True
    content = (entry.get("message") or {}).get("content")
    if isinstance(content, list):
        for c in content:
            if not isinstance(c, dict) or c.get("type") != "tool_result":
                continue
            if c.get("interrupted") is True:
                return True
            raw_c = c.get("content")
            if isinstance(raw_c, str) and raw_c.strip().startswith("[Request interrupted by user"):
                return True
    return False


class TurnTracker:
    def __init__(self):
        self._reset()

    def _reset(self):
        self.prompts: List[str] = []
        self.prompt_digests: List[tuple] = []
        self.origin = None
        self.after_tool: List[str] = []
        self.active = False
        self.started: Optional[float] = None

    def snapshot(self, *, redact_fn=None) -> Optional[dict]:
        """Serialize active unfinished turn state (redacted text, pre-redaction digests) for crash recovery."""
        if not self.active:
            return None
        red = redact_fn if callable(redact_fn) else (lambda s: s)
        return {
            "version": 1,
            "kind": "claude",
            "active": True,
            "prompts": [red(p) if isinstance(p, str) else p for p in self.prompts],
            "prompt_digests": [[f, p] for f, p in self.prompt_digests],
            "origin": self.origin,
            "after_tool": [red(t) if isinstance(t, str) else t for t in self.after_tool],
            "started": self.started,
        }

    def restore(self, snap: Optional[dict]) -> bool:
        """Restore active unfinished turn state from a version-1 snapshot."""
        self._reset()
        if (not isinstance(snap, dict) or snap.get("version") != 1
                or snap.get("kind") != "claude" or snap.get("active") is not True):
            return False
        self.prompts = [str(p) for p in (snap.get("prompts") or ()) if isinstance(p, str)]
        self.prompt_digests = [
            tuple(pair) for pair in (snap.get("prompt_digests") or ())
            if isinstance(pair, (list, tuple)) and len(pair) == 2
        ]
        orig = snap.get("origin")
        self.origin = orig if isinstance(orig, str) else None
        self.after_tool = [str(t) for t in (snap.get("after_tool") or ()) if isinstance(t, str)]
        started = snap.get("started")
        self.started = float(started) if isinstance(started, (int, float)) and not isinstance(started, bool) else None
        self.active = True
        return True

    def _finish(self, error=False, error_text=""):
        reply = "\n\n".join(t for t in self.after_tool if t.strip()).strip()
        if error and not reply:
            reply = error_text
        turn = Turn(self.prompts[0] if self.prompts else None, self.origin, reply, error, list(self.prompts),
                    self.started, list(self.prompt_digests))
        self._reset()
        return turn

    def feed(self, entry: dict) -> Optional[Turn]:
        if entry.get("isSidechain"):
            return None
        kind = entry.get("type")
        if kind == "user":
            text = prompt_text(entry)
            if _is_claude_interrupt(entry, text):
                self._reset()
                return None
            if text is not None:
                if self.started is None:
                    self.started = entry_time(entry)
                if not self.prompts:
                    self.origin = entry.get("turnOrigin") if isinstance(entry.get("turnOrigin"), str) else None
                self.prompts.append(text)
                self.prompt_digests.append(entry_prompt_digests(entry, text))
                self.active = True
            return None
        if kind == "assistant":
            message = entry.get("message") or {}
            if message.get("model") == "<synthetic>" and not entry.get("isApiErrorMessage"):
                return None  # Claude Code's own placeholder (e.g. "No response requested." at a fork point)
            if self.started is None:
                self.started = entry_time(entry)
            self.active = True
            content = message.get("content") or []
            if entry.get("isApiErrorMessage"):
                texts = [c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text"]
                return self._finish(error=True, error_text="\n".join(texts) or "API Error")
            for c in content if isinstance(content, list) else []:
                if not isinstance(c, dict):
                    continue
                if c.get("type") == "tool_use":
                    self.after_tool = []
                elif c.get("type") == "text" and c.get("text", "").strip():
                    self.after_tool.append(c["text"])
            return None
        if kind == "system" and entry.get("subtype") == "turn_duration":
            if not self.active:
                return None
            return self._finish()
        return None


def delivered(entries: List[dict], text: str) -> bool:
    """Did a prompt we typed show up (as a user prompt, or as a queued message while the session was busy)?"""
    probe = " ".join(text.split())[:60]
    if not probe:
        return False
    for e in entries:
        if e.get("type") == "queue-operation" and e.get("operation") == "enqueue":
            if probe in " ".join(str(e.get("content") or "").split()):
                return True
        candidate = prompt_text(e)
        if candidate and probe in " ".join(candidate.split()):
            return True
    return False


API_NET_ERRORS = ("ENOTFOUND", "ECONNRESET", "ECONNREFUSED", "ETIMEDOUT", "EAI_AGAIN", "socket hang up",
                  "fetch failed", "Connection error", "network")


def is_network_error(turn: Turn) -> bool:
    return turn.error and any(tok.lower() in turn.reply.lower() for tok in API_NET_ERRORS)


# ---------------------------------------------------------------- Codex and agy (remote_agent.py: what they write)
import remote_agent  # noqa: E402  (shared rules: prompts and models in codex / agy transcript lines)


class CodexTracker:
    """Codex rollout: a turn runs from event_msg task_started to task_complete (its last_agent_message is the reply)
    or turn_aborted. Commentary between tool calls is narration; only final_answer messages count."""

    def __init__(self):
        self._reset()

    def _reset(self):
        self.prompts: List[str] = []
        self.prompt_digests: List[tuple] = []
        self.final: List[str] = []
        self.error = ""
        self.active = False
        self._saw_task_started = False
        self.started: Optional[float] = None

    def snapshot(self, *, redact_fn=None) -> Optional[dict]:
        """Serialize active unfinished codex turn state (redacted text, pre-redaction digests)."""
        if not self.active:
            return None
        red = redact_fn if callable(redact_fn) else (lambda s: s)
        return {
            "version": 1,
            "kind": "codex",
            "active": True,
            "prompts": [red(p) if isinstance(p, str) else p for p in self.prompts],
            "prompt_digests": [[f, p] for f, p in self.prompt_digests],
            "final": [red(t) if isinstance(t, str) else t for t in self.final],
            "error": red(self.error) if isinstance(self.error, str) else "",
            "saw_task_started": bool(self._saw_task_started),
            "started": self.started,
        }

    def restore(self, snap: Optional[dict]) -> bool:
        """Restore active unfinished codex turn state from a version-1 snapshot."""
        self._reset()
        if (not isinstance(snap, dict) or snap.get("version") != 1
                or snap.get("kind") != "codex" or snap.get("active") is not True):
            return False
        self.prompts = [str(p) for p in (snap.get("prompts") or ()) if isinstance(p, str)]
        self.prompt_digests = [
            tuple(pair) for pair in (snap.get("prompt_digests") or ())
            if isinstance(pair, (list, tuple)) and len(pair) == 2
        ]
        self.final = [str(t) for t in (snap.get("final") or ()) if isinstance(t, str)]
        err = snap.get("error")
        self.error = err if isinstance(err, str) else ""
        self._saw_task_started = bool(snap.get("saw_task_started"))
        started = snap.get("started")
        self.started = float(started) if isinstance(started, (int, float)) and not isinstance(started, bool) else None
        self.active = True
        return True

    def _finish(self, reply, error=False):
        turn = Turn(self.prompts[0] if self.prompts else None, None, reply, error, list(self.prompts), self.started,
                    list(self.prompt_digests))
        self._reset()
        return turn

    def feed(self, entry: dict) -> Optional[Turn]:
        if entry.get("type") != "event_msg":
            return None
        p = entry.get("payload") or {}
        t = p.get("type")
        if t == "task_started":
            if not self.active or self._saw_task_started or self.final or self.error:
                self._reset()
                self.active, self.started = True, entry_time(entry)
            elif self.started is None:
                self.started = entry_time(entry)
            self._saw_task_started = True
            return None
        text = remote_agent.kind_prompt("codex", entry)
        if text is not None:
            if self.active and (self.final or self.error):
                self._reset()
            self.active = True
            if self.started is None:
                self.started = entry_time(entry)
            self.prompts.append(text)
            self.prompt_digests.append(entry_prompt_digests(entry, text))
            return None
        item = p.get("item") if t == "item_completed" else None
        if isinstance(item, dict) and item.get("type") == "AgentMessage" and item.get("phase") == "final_answer":
            self.active = True
            if self.started is None:
                self.started = entry_time(entry)
            self.final.append("\n".join(c.get("text") or "" for c in item.get("content") or [] if isinstance(c, dict)))
            return None
        if t == "error":
            self.active = True
            if self.started is None:
                self.started = entry_time(entry)
            self.error = str(p.get("message") or "error")
            return None
        if t == "task_complete":
            last_msg = (p.get("last_agent_message") or "").strip()
            if not self.active and not last_msg:
                return None
            reply = last_msg or "\n\n".join(x for x in self.final if x.strip())
            if not reply and self.error:
                return self._finish(self.error, error=True)
            return self._finish(reply)
        if t == "turn_aborted":
            if not self.active:
                return None
            return self._finish("\n\n".join(x for x in self.final if x.strip()) or "（这一轮被中断了，没有最终回复）")
        return None

    def flush(self) -> Optional[Turn]:
        """herdr has said idle for a while but the turn never closed in the rollout: post what there is."""
        if not self.active:
            return None
        if self.error and not self.final:
            return self._finish(self.error, error=True)
        return self._finish("\n\n".join(x for x in self.final if x.strip()) or "（这一轮没有文字回复）")


class AgyTracker:
    """agy transcript_full.jsonl: a turn starts at USER_INPUT; the first PLANNER_RESPONSE with text and no tool call
    is the reply and ends it (the model stops when it calls no tool). agy writes no end-of-turn line, so a turn
    that never got such a response is closed by flush() once herdr says the session is idle.

    A failed tool step (a GENERIC step with status ERROR, e.g. "file does not exist" or a refused permission) does not
    end the turn: the model reads the error and goes on. Ending the turn there posted a red card with the bare error,
    then the real reply a few seconds later. Only a failed model response ends it as an error; a tool error is kept
    for flush(), in case the session stops without replying, until the model's next response shows it went on. A
    successful sibling in the same batch of tool calls does not clear it: that says nothing about the failed call.
    (A remote tail carries only failed tool steps; successful tool output stays on the host.)"""

    def __init__(self):
        self._reset()

    def _reset(self):
        self.prompts: List[str] = []
        self.prompt_digests: List[tuple] = []
        self.after_tool: List[str] = []
        self.tool_error: Optional[str] = None
        self.active = False
        self._had_response = False
        self.started: Optional[float] = None

    def snapshot(self, *, redact_fn=None) -> Optional[dict]:
        """Serialize active unfinished agy turn state (redacted text, pre-redaction digests)."""
        if not self.active:
            return None
        red = redact_fn if callable(redact_fn) else (lambda s: s)
        return {
            "version": 1,
            "kind": "agy",
            "active": True,
            "prompts": [red(p) if isinstance(p, str) else p for p in self.prompts],
            "prompt_digests": [[f, p] for f, p in self.prompt_digests],
            "after_tool": [red(t) if isinstance(t, str) else t for t in self.after_tool],
            "tool_error": red(self.tool_error) if isinstance(self.tool_error, str) else None,
            "had_response": bool(self._had_response),
            "started": self.started,
        }

    def restore(self, snap: Optional[dict]) -> bool:
        """Restore active unfinished agy turn state from a version-1 snapshot."""
        self._reset()
        if (not isinstance(snap, dict) or snap.get("version") != 1
                or snap.get("kind") != "agy" or snap.get("active") is not True):
            return False
        self.prompts = [str(p) for p in (snap.get("prompts") or ()) if isinstance(p, str)]
        self.prompt_digests = [
            tuple(pair) for pair in (snap.get("prompt_digests") or ())
            if isinstance(pair, (list, tuple)) and len(pair) == 2
        ]
        self.after_tool = [str(t) for t in (snap.get("after_tool") or ()) if isinstance(t, str)]
        te = snap.get("tool_error")
        self.tool_error = te if isinstance(te, str) else None
        self._had_response = bool(snap.get("had_response"))
        started = snap.get("started")
        self.started = float(started) if isinstance(started, (int, float)) and not isinstance(started, bool) else None
        self.active = True
        return True

    def _finish(self, reply, error=False):
        turn = Turn(self.prompts[0] if self.prompts else None, None, reply, error, list(self.prompts), self.started,
                    list(self.prompt_digests))
        self._reset()
        return turn

    def feed(self, entry: dict) -> Optional[Turn]:
        t = entry.get("type")
        if t == "USER_INPUT":
            if not self.active or self._had_response or self.after_tool or self.tool_error:
                self._reset()
                self.active, self.started = True, entry_time(entry)
            prompt = remote_agent.kind_prompt("agy", entry) or ""
            self.prompts.append(prompt)
            self.prompt_digests.append(entry_prompt_digests(entry, prompt))
            return None
        if t == "PLANNER_RESPONSE":
            self.active = True
            self._had_response = True
            if self.started is None:
                self.started = entry_time(entry)
            content = str(entry.get("content") or "")
            if entry.get("status") not in (None, "DONE") or entry.get("error"):
                return self._finish(content.strip() or str(entry.get("error") or entry.get("status")), error=True)
            self.tool_error = None  # the model read the tool's error and went on: it is handled
            if entry.get("tool_calls"):
                self.after_tool = [content] if content.strip() else []
                return None
            if content.strip():
                return self._finish(content.strip())
            return None
        if entry.get("error") or entry.get("status") in ("ERROR", "FAILED"):
            if self.active:
                self._had_response = True
                self.tool_error = str(entry.get("error") or entry.get("status"))
        return None

    def flush(self) -> Optional[Turn]:
        if not self.active:
            return None
        text = "\n\n".join(x for x in self.after_tool if x.strip())
        if self.tool_error and not text:
            return self._finish(f"（这一轮没有文字回复，停下前最后一步出错：{self.tool_error}）", error=True)
        return self._finish(text or "（这一轮没有文字回复）")


def tracker_for(kind: str = "claude"):
    return CodexTracker() if kind == "codex" else AgyTracker() if kind == "agy" else TurnTracker()


def delivered_kind(kind: str, entries: List[dict], text: str) -> bool:
    """delivered() for any kind: Claude prompts / queued messages, or codex / agy user prompts."""
    if kind in (None, "claude"):
        return delivered(entries, text)
    probe = " ".join(text.split())[:60]
    return bool(probe) and any(probe in " ".join((remote_agent.kind_prompt(kind, e) or "").split()) for e in entries)
