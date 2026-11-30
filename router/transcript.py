"""Read Claude Code session transcripts (~/.claude/projects/<cwd-mangled>/<sessionId>.jsonl).

Read new bytes every 2 s from a byte offset, keep a trailing half line for next time. A turn ends at a
`system` entry with subtype `turn_duration` (CLI 2.1.x) or an assistant entry flagged isApiErrorMessage. The reply is
the assistant text after the turn's last tool call; earlier text is narration. Sidechain (subagent) entries are skipped.
Checked against local 2.1.330 transcripts: CLI sessions write turn_duration, user prompts carry turnOrigin
(human/peer/task_notification), busy sessions log queue-operation enqueue entries with the queued text.
"""
import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import List, Optional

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
    """Incremental JSONL reader. offset only advances past complete lines."""

    def __init__(self, path: Path, offset: Optional[int] = None):
        self.path = Path(path)
        if offset is None:  # attach at the end: never replay history
            try:
                offset = self.path.stat().st_size
            except OSError:
                offset = 0
        self.offset = offset

    def read(self, limit: int = 4 << 20) -> List[dict]:
        try:
            size = self.path.stat().st_size
        except OSError:
            return []
        if size < self.offset:  # rewritten file: start over from its end, do not replay
            self.offset = size
            return []
        if size == self.offset:
            return []
        with open(self.path, "rb") as f:
            f.seek(self.offset)
            data = f.read(limit)
        end = data.rfind(b"\n")
        if end < 0:
            return []
        self.offset += end + 1
        out = []
        for line in data[:end].split(b"\n"):
            try:
                value = json.loads(line)
            except ValueError:
                continue
            if isinstance(value, dict):
                out.append(value)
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


def entry_time(entry: dict) -> Optional[float]:
    """Epoch seconds of an entry's ISO timestamp ("2026-11-20T05:38:56.115Z"), or None."""
    ts = entry.get("timestamp") or entry.get("created_at")  # agy steps carry created_at
    if not isinstance(ts, str):
        return None
    ts = ts.replace("Z", "+0000")
    for fmt in ("%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%dT%H:%M:%S%z"):
        try:
            return datetime.strptime(ts, fmt).timestamp()
        except ValueError:
            continue
    return None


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
        if self.started is None and kind in ("user", "assistant"):
            self.started = entry_time(entry)
        if kind == "user":
            text = prompt_text(entry)
            if text is not None:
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
        self.started: Optional[float] = None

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
            if not self.active:
                self._reset()
                self.active, self.started = True, entry_time(entry)
            return None
        text = remote_agent.kind_prompt("codex", entry)
        if text is not None:
            self.active = True
            if self.started is None:
                self.started = entry_time(entry)
            self.prompts.append(text)
            self.prompt_digests.append(entry_prompt_digests(entry, text))
            return None
        item = p.get("item") if t == "item_completed" else None
        if isinstance(item, dict) and item.get("type") == "AgentMessage" and item.get("phase") == "final_answer":
            self.final.append("\n".join(c.get("text") or "" for c in item.get("content") or [] if isinstance(c, dict)))
            return None
        if t == "error":
            self.error = str(p.get("message") or "error")
            return None
        if t == "task_complete":
            reply = (p.get("last_agent_message") or "").strip() or "\n\n".join(x for x in self.final if x.strip())
            if not reply and self.error:
                return self._finish(self.error, error=True)
            return self._finish(reply)
        if t == "turn_aborted":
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
        self.started: Optional[float] = None

    def _finish(self, reply, error=False):
        turn = Turn(self.prompts[0] if self.prompts else None, None, reply, error, list(self.prompts), self.started,
                    list(self.prompt_digests))
        self._reset()
        return turn

    def feed(self, entry: dict) -> Optional[Turn]:
        t = entry.get("type")
        if t == "USER_INPUT":
            if not self.active:
                self._reset()
                self.active, self.started = True, entry_time(entry)
            prompt = remote_agent.kind_prompt("agy", entry) or ""
            self.prompts.append(prompt)
            self.prompt_digests.append(entry_prompt_digests(entry, prompt))
            return None
        if t == "PLANNER_RESPONSE":
            self.active = True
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
