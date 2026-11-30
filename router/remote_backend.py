"""Remote sessions (in tmux or in herdr on the server) as a second backend for the group bridge.

Remote groups default to output-only (`input_open` off) until the group owner explicitly runs `/input on`. Write
methods in `RemoteAdapter` (`prompt`, `type_text`, `keys`, `relaunch`, `move_to_herdr`) forward authorized owner
actions to `remote_agent.py` over the authenticated host link, where target-side identity, menu-state, and control-char
checks are enforced again.

  RemoteBackend   one HostLink per host (remote.py), latest snapshot per host, tails, screen requests, auto-join
  RemoteAdapter   the HerdrAdapter-shaped view groups.py uses for remote sessions (pane ids "host-a:%0")
  CompositeAdapter  herdr first, remote second; routes by pane id
"""
import contextlib
import itertools
import json
import os
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Dict, List, Optional

import access_gate
import attachments
import common
import registry
import remote
import remote_agent
from herdr_adapter import AdapterError, Binding

HERE = common.HERE
STATE = HERE / "remote_state.json"
STATS = HERE / "remote-links.json"
SYNC_FLAG = HERE / "sync.now"
SCREEN_WAIT = 8.0

REMOTE_HELP = (
    "这个群对应 {host} 上（herdr 或 tmux 里）的一个 Claude Code 会话。它每做完一轮，回复贴到这里；停在选项上时，把选项贴出来。\n"
    "默认「只出不进」：群里的消息不会打进它的终端。群主发 /input on 开放打字，/input off 关掉。\n"
    "开放以后（只认群主本人）：\n"
    "· @机器人 加内容：打进它的终端执行（输入框里有没发出去的草稿时不打，会告诉你）\n"
    "· 它卡在选项上：@机器人 数字 选第几项；/type 内容 填自定义答案；/esc 取消\n"
    "· /esc 中断  /enter 回车  /keys Down Enter 按键  /exit 结束会话并解散群\n"
    "· /discard 清掉输入框里没发出去的草稿（比如 /esc 中断后被放回输入框的那句）\n"
    "· /model 名字、/effort 级别：换这个会话的模型和推理强度（用同一个会话号在原窗格里重开，上下文不丢）；"
    "不带参数看当前组合，随时可用\n"
    "· 断线、重启期间发的消息不会补执行，恢复后请看一眼再发\n"
    "· 发图片或文件：先发，再 @机器人 说要做什么，10 分钟内的下一条会带上（图片 10MB、文件 100MB 以内；"
    "不收可执行程序和安装包，暂不支持视频）。"
    "由服务器自己从飞书下载到 `~/.lark-inbox/日期/`（保留 7 天，不经过电脑）。图片、PDF、文本会话用 Read 就能看；"
    "Word、Excel、PPT 要服务器上有能打开它的工具\n"
    "· /status 状态、模型、会话号和屏幕最后 12 行；/screen 整屏（仅群主，随时可用）"
    "\n消息分三级：🔴 要你处理（红色卡片，会 @ 你：等你选、卡住、要你动手）；🟢 结果（绿色卡片，一轮做完的结论，不 @）；"
    "⚪ 记录（灰色小字，派活转贴、系统提示、中途进度，连着的会合成一条，长原文点「展开全文」看）。\n"
)

def gate_notices() -> dict:
    """How a refusal of the site's ssh access control is worded in a group ({host}, {line}): config.ACCESS_GATE
    "notices" when given, else generic text naming the gate by its configured name."""
    g = access_gate.name()
    base = {
        "renew_required": f"⚠️ {g}要求重新批准，{{host}} 暂时失联：{{line}}\n按它的提示批准后，我会重新连上。",
        "approval_required": f"⚠️ {g}需要你批准，{{host}} 暂时失联：{{line}}",
        "signed_out": f"⚠️ {g}的登录过期，{{host}} 暂时失联。请在电脑上重新登录它。",
        "client_outdated": f"⚠️ {g}的版本太旧，{{host}} 暂时失联。请在电脑上更新它。",
        "blocked": f"⛔ {g}报告账号或设备被冻结，已停止连接 {{host}}。请联系权限管理员。",
        "no_access": f"⛔ {g}说你没有 {{host}} 的权限，已停止连接。",
        "confirmation_required": f"⚠️ {g}扣下了一个要你确认的操作：{{line}}",
        "refused": f"⚠️ {g}拒绝了连接 {{host}}：{{line}}",
    }
    return {k: access_gate.notice("notices", k, v) for k, v in base.items()}


NOTICES = {
    "disconnected": "⚠️ 和 {host} 的连接断了，正在自动重连。会话本身不受影响，连上以后接着贴，断开期间的回复会补上。",
}


_UNSET = object()


class RemoteTail:
    """transcript.Tail-shaped view of one remote transcript; offset only advances when read() hands entries over."""

    _RESET_SEQ = itertools.count(1)

    def __init__(self, backend, label, sid, path, fgen=None, offset=None, since=None, kind="claude"):
        self.backend, self.label, self.sid, self.path = backend, label, sid, path
        self.fgen, self.offset, self.since = fgen, offset, since
        self.kind = kind or "claude"
        self.queue: List[tuple] = []     # (fgen, start, end, items, is_skipped)
        self.lock = threading.Lock()
        self.notes: List[str] = []
        self._committed_watermarks: Dict[str, int] = {}
        self._skip_prefix: Optional[tuple] = None  # (fgen, next_start, target_end, remaining_items)
        self._reset_seen = False
        self._reset_epoch = 0
        self._reset_seq = 0
        self._reset_offset: Optional[int] = None
        self._reset_fgen: Optional[str] = fgen
        self._reset_id: Optional[str] = None
        self._reset_observer = None
        self._last_read_envelope: Optional[dict] = None

    def set_reset_observer(self, fn) -> None:
        """Attach an off-lock callback invoked after both `RemoteBackend.lock` and `RemoteTail.lock`
        are released (never holds state locks across disk/fence/network I/O)."""
        with self.lock:
            self._reset_observer = fn

    def reconcile_reset(self, offset: Optional[int], fgen: Optional[str],
                        reset_id: Optional[str] = None, *,
                        expected_epoch=_UNSET,
                        expected_reset_id=_UNSET,
                        expected_reset_seq=_UNSET,
                        ledger_reset_seq: Optional[int] = None,
                        same_writer_instance: bool = False) -> tuple:
        """Atomically compare-and-apply an authoritative ledger reset boundary under `self.lock`.
        Rejects stale snapshots when a newer live reset arrived since capture or when this reader
        already holds a strictly newer reset sequence from the same writer instance. Invalidates
        any superseded read envelope and returns `(applied, resend_req, fence_state_tuple)`."""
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
                self.queue
                or self._skip_prefix is not None
                or self._committed_watermarks
                or self._last_read_envelope is not None
                or (offset is not None and self.offset != offset)
                or (fgen and self.fgen != fgen)
                or (rid_str and self._reset_id != rid_str)
            )
            self.queue.clear()
            self._skip_prefix = None
            self._committed_watermarks.clear()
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
            req = None
            if self.backend is not None:
                req = {"op": "tail", "sid": self.sid, "path": self.path, "fgen": self.fgen,
                       "offset": self.offset, "since": self.since, "kind": self.kind}
            return (True, req, self._fence_state_locked())

    @property
    def reset_epoch(self) -> int:
        with self.lock:
            return self._reset_epoch

    def cursor_state(self) -> tuple:
        """Atomically return `(reset_epoch, offset, fgen)` under `self.lock`."""
        with self.lock:
            return (self._reset_epoch, self.offset, self.fgen)

    def _fence_state_locked(self) -> tuple:
        return (
            self._reset_epoch,
            self._reset_offset,
            self._reset_fgen if self._reset_epoch > 0 else self.fgen,
            self._reset_seen,
            self._reset_id,
            self.fgen,
            self._reset_seq,
        )

    def fence_state(self) -> tuple:
        """Atomically return `(reset_epoch, reset_offset, reset_fgen, reset_seen, reset_id,
        live_fgen, reset_seq)` under `self.lock`. `reset_offset` preserves the reset event's safe
        boundary independently of provisional read advances in `self.offset`."""
        with self.lock:
            return self._fence_state_locked()

    def request(self):
        with self.lock:
            return {"op": "tail", "sid": self.sid, "path": self.path, "fgen": self.fgen, "offset": self.offset,
                    "since": self.since, "kind": self.kind}

    def _reconcile_chunk_locked(self, ev_fgen, ev_start: Optional[int], ev_end, items: list, *,
                                is_skipped: bool = False):
        """Reconcile one replay/live event against `_committed_watermarks` and contiguous `_skip_prefix`.
        Returns `(keep, eff_start, eff_items, failed_closed_wm)`."""
        if not ev_fgen or ev_fgen not in self._committed_watermarks or not isinstance(ev_end, int):
            return True, ev_start, items, None
        wm = self._committed_watermarks[ev_fgen]
        if ev_end <= wm:
            if self._skip_prefix is not None and self._skip_prefix[0] == ev_fgen:
                sf, next_start, target_end, rem = self._skip_prefix
                if ev_end >= target_end:
                    self._skip_prefix = None
                elif next_start is not None and rem >= 0:
                    if ev_start is None or ev_start == next_start:
                        new_rem = rem - len(items)
                        if new_rem >= 0:
                            self._skip_prefix = (sf, ev_end, target_end, new_rem)
                        else:
                            self._skip_prefix = (sf, None, target_end, -1)
                    elif ev_end <= next_start:
                        pass  # stale duplicate of already-consumed bytes
                    else:
                        self._skip_prefix = (sf, None, target_end, -1)
            return False, ev_start, [], None
        # ev_end > wm
        if ev_start is not None and ev_start >= wm:
            if self._skip_prefix is not None and self._skip_prefix[0] == ev_fgen:
                self._skip_prefix = None
            return True, ev_start, items, None
        if ev_start is not None and ev_start < wm:
            sp = self._skip_prefix
            if sp is not None and sp[0] == ev_fgen:
                self._skip_prefix = None
                _, next_start, target_end, rem = sp
                if (not is_skipped and target_end == wm and next_start is not None
                        and ev_start == next_start and 0 <= rem <= len(items)):
                    return True, target_end, list(items[rem:]), None
            return False, ev_start, [], wm
        # ev_start is None and ev_end > wm (legacy event without start offset)
        if self._skip_prefix is not None and self._skip_prefix[0] == ev_fgen:
            _, next_start, target_end, rem = self._skip_prefix
            self._skip_prefix = None
            if (not is_skipped and target_end == wm and next_start is not None
                    and 0 <= rem <= len(items)):
                return True, target_end, list(items[rem:]), None
            return False, ev_start, [], wm
        return True, ev_start, items, None

    def _advance_checkpoint_locked(self, offset: Optional[int], fgen: Optional[str] = None, *,
                                   start_offset: Optional[int] = None, entry_count: Optional[int] = None) -> Optional[dict]:
        if offset is None:
            return None
        resend_req = None
        cur_fgen = self.fgen
        eff_fgen = fgen if fgen is not None else cur_fgen
        prev_offset = self.offset
        prev_wm = self._committed_watermarks.get(eff_fgen) if eff_fgen else None
        if eff_fgen and prev_wm is not None and offset < prev_wm:
            return None
        if eff_fgen and (prev_wm is None or offset > prev_wm):
            self._committed_watermarks[eff_fgen] = offset
        if (eff_fgen and start_offset is not None and isinstance(entry_count, int) and entry_count >= 0
                and prev_offset == start_offset and offset > start_offset
                and (prev_wm is None or offset > prev_wm)):
            self._skip_prefix = (eff_fgen, start_offset, offset, entry_count)
        elif prev_wm is None or offset > prev_wm:
            self._skip_prefix = None
        kept = []
        need_refresh_wm = False
        for batch in self.queue:
            if len(batch) >= 6:
                b_fgen, b_start, b_end, b_items, b_skipped, b_ends = batch[:6]
            elif len(batch) >= 5:
                b_fgen, b_start, b_end, b_items, b_skipped = batch[:5]
                b_ends = [None] * len(b_items)
            else:
                b_fgen, b_start, b_end, b_items = batch[:4]
                b_skipped = False
                b_ends = [None] * len(b_items)
            keep, eff_start, eff_items, failed_wm = self._reconcile_chunk_locked(
                b_fgen, b_start, b_end, b_items, is_skipped=b_skipped,
            )
            if failed_wm is not None:
                need_refresh_wm = True
            if keep:
                trim = len(b_items) - len(eff_items)
                eff_ends = b_ends[trim:] if trim > 0 else b_ends
                kept.append((b_fgen, eff_start, b_end, eff_items, b_skipped, eff_ends))
        self.queue = kept
        if (not cur_fgen or not eff_fgen or cur_fgen == eff_fgen) and (
                self.offset is None or self.offset < offset or need_refresh_wm):
            if self.offset is None or self.offset < offset:
                self.offset = offset
            if eff_fgen:
                self.fgen = eff_fgen
            resend_req = {"op": "tail", "sid": self.sid, "path": self.path, "fgen": self.fgen,
                          "offset": self.offset, "since": self.since, "kind": self.kind}
        return resend_req

    def commit_advance_checkpoint(self, offset: Optional[int], fgen: Optional[str] = None, *,
                                  start_offset: Optional[int] = None, entry_count: Optional[int] = None,
                                  expected_reset_epoch: Optional[int] = None) -> tuple:
        """Atomically verify `expected_reset_epoch` and `fgen` under `self.lock` before reconciling
        committed watermarks and queued replay batches.
        Returns `(committed, resend_req, fence_state_tuple)` without network I/O."""
        with self.lock:
            if expected_reset_epoch is not None and self._reset_epoch != expected_reset_epoch:
                return (False, None, self._fence_state_locked())
            if fgen and self.fgen and self.fgen != fgen:
                return (False, None, self._fence_state_locked())
            resend_req = self._advance_checkpoint_locked(
                offset, fgen=fgen, start_offset=start_offset, entry_count=entry_count,
            )
            return (True, resend_req, self._fence_state_locked())

    def advance_checkpoint(self, offset: Optional[int], fgen: Optional[str] = None, *,
                           start_offset: Optional[int] = None, entry_count: Optional[int] = None,
                           notify: bool = True, expected_reset_epoch: Optional[int] = None) -> Optional[dict]:
        """Atomically reconcile subscription offset and queued replay batches with an already-committed
        `(fgen, offset)` checkpoint: drop replayed batches for the same `fgen` with `end <= offset`,
        trim a contiguous segmented or coalesced replay crossing `offset`, fail closed on discontinuous
        overlaps, preserve all later batches and different-`fgen` resets, and refresh the remote watch cursor."""
        if offset is None:
            return None
        with self.lock:
            if expected_reset_epoch is not None and self._reset_epoch != expected_reset_epoch:
                return None
            resend_req = self._advance_checkpoint_locked(
                offset, fgen=fgen, start_offset=start_offset, entry_count=entry_count,
            )
        if notify and resend_req is not None:
            self.send_request(resend_req)
        return resend_req

    def send_request(self, req: Optional[dict]) -> None:
        if req is None or self.backend is None:
            return
        link = getattr(self.backend, "links", {}).get(self.label)
        if link is not None and callable(getattr(link, "_send", None)):
            try:
                link._send(req)
            except Exception:
                pass

    def consume_reset(self) -> bool:
        with self.lock:
            was = self._reset_seen
            self._reset_seen = False
            return was

    def _dispatch_side_effects(self, reset_notify, resend_req) -> None:
        if reset_notify is not None:
            obs, ep, rid, at, fg, seq = reset_notify
            try:
                try:
                    obs(ep, rid, at, fg, reset_seq=seq)
                except TypeError:
                    obs(ep, rid, at, fg)
            except Exception:
                pass
        if resend_req is not None:
            self.send_request(resend_req)

    def on_event(self, ev, *, defer_side_effects: bool = False):
        resend_req = None
        reset_notify = None
        with self.lock:
            kind = ev.get("ev")
            if kind == "entries":
                ev_fgen = ev.get("fgen")
                ev_start = ev.get("start") if isinstance(ev.get("start"), int) else None
                ev_end = ev.get("end")
                items = list(ev.get("items") or [])
                raw_ends = ev.get("item_ends")
                if isinstance(raw_ends, list) and len(raw_ends) == len(items):
                    norm_ends = [e if isinstance(e, int) and not isinstance(e, bool) else None for e in raw_ends]
                else:
                    norm_ends = [None] * len(items)
                if ev.get("attached") and self.offset is None:
                    self.fgen, self.offset = ev_fgen, ev_end
                    return (None, None) if defer_side_effects else None
                keep, eff_start, eff_items, failed_wm = self._reconcile_chunk_locked(
                    ev_fgen, ev_start, ev_end, items, is_skipped=False,
                )
                if failed_wm is not None:
                    if not self.fgen or not ev_fgen or self.fgen == ev_fgen:
                        if self.offset is None or self.offset < failed_wm:
                            self.offset = failed_wm
                        if ev_fgen:
                            self.fgen = ev_fgen
                        resend_req = {"op": "tail", "sid": self.sid, "path": self.path, "fgen": self.fgen,
                                      "offset": self.offset, "since": self.since, "kind": self.kind}
                elif keep:
                    trim = len(items) - len(eff_items)
                    eff_ends = norm_ends[trim:] if trim > 0 else norm_ends
                    self.queue.append((ev_fgen, eff_start, ev_end, eff_items, False, eff_ends))
            elif kind == "reset":
                self.queue.clear()
                self._skip_prefix = None
                self._reset_seen = True
                self._reset_epoch += 1
                self._reset_seq = next(self._RESET_SEQ)
                old_fgen = self.fgen
                ev_old_fgen = ev.get("old_fgen")
                ev_fgen = ev.get("fgen")
                ev_at = ev.get("at")
                for fg in (old_fgen, ev_old_fgen, ev_fgen):
                    if fg:
                        self._committed_watermarks.pop(fg, None)
                self.fgen, self.offset = ev_fgen, ev_at
                self._reset_offset = ev_at
                self._reset_fgen = ev_fgen
                self._reset_id = uuid.uuid4().hex[:16]
                if callable(self._reset_observer):
                    reset_notify = (
                        self._reset_observer, self._reset_epoch, self._reset_id,
                        ev_at, ev_fgen, self._reset_seq,
                    )
                self.notes.append("记录文件被替换或截断，从新位置接着读，中间的内容可能没贴出来。")
            elif kind == "skipped":
                ev_fgen = ev.get("fgen")
                ev_start = ev.get("start") if isinstance(ev.get("start"), int) else None
                ev_end = ev.get("end")
                keep, eff_start, _, failed_wm = self._reconcile_chunk_locked(
                    ev_fgen, ev_start, ev_end, [], is_skipped=True,
                )
                if failed_wm is not None:
                    if not self.fgen or not ev_fgen or self.fgen == ev_fgen:
                        if self.offset is None or self.offset < failed_wm:
                            self.offset = failed_wm
                        if ev_fgen:
                            self.fgen = ev_fgen
                        resend_req = {"op": "tail", "sid": self.sid, "path": self.path, "fgen": self.fgen,
                                      "offset": self.offset, "since": self.since, "kind": self.kind}
                elif keep:
                    self.queue.append((ev_fgen, eff_start, ev_end, [], True, []))
                    self.notes.append(f"跳过了一行过长的记录（{ev.get('bytes')} 字节）。")
        if defer_side_effects:
            return (reset_notify, resend_req)
        self._dispatch_side_effects(reset_notify, resend_req)

    def drop_queue(self):
        """Connection restarted: the agent re-reads from the committed offset, so queued batches would repeat."""
        with self.lock:
            self.queue.clear()

    def _drain_read_locked(self, *, clear_reset_seen: bool = False) -> tuple:
        was_reset = self._reset_seen
        epoch = self._reset_epoch
        reset_id = self._reset_id
        reset_offset = self._reset_offset
        start_offset = self.offset
        batches, self.queue = self.queue, []
        out = []
        out_ends = []
        for batch in batches:
            vals = batch[:6]
            fgen, _start, end, items = vals[:4]
            b_ends = vals[5] if len(vals) >= 6 else [None] * len(items)
            self.fgen, self.offset = fgen, end
            out.extend(items)
            out_ends.extend(b_ends)
        env = {
            "entries": out,
            "entry_ends": out_ends,
            "start_offset": start_offset,
            "offset": self.offset,
            "fgen": self.fgen,
            "reset_epoch": epoch,
            "reset_id": reset_id,
            "reset_offset": reset_offset,
            "was_reset": was_reset,
        }
        self._last_read_envelope = env
        if clear_reset_seen:
            self._reset_seen = False
        return out, env

    def read(self, limit: int = 0) -> List[dict]:
        """Atomically drain queued batches and advance `(fgen, offset)` under `self.lock` so a concurrent
        reset can never be overwritten by an older detached batch."""
        with self.lock:
            out, _ = self._drain_read_locked(clear_reset_seen=False)
        return out

    def read_envelope(self, limit: Optional[int] = None) -> dict:
        """Return an atomic read envelope `(entries, entry_ends, start_offset, offset, fgen, reset_epoch,
        reset_id, reset_offset, was_reset)` provenance-bound to the exact reset epoch drained by `read()`."""
        if type(self).read is RemoteTail.read and "read" not in self.__dict__:
            with self.lock:
                entries, env = self._drain_read_locked(clear_reset_seen=True)
                return dict(env, entries=entries)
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
                "start_offset": self.offset,
                "offset": self.offset,
                "fgen": self.fgen,
                "reset_epoch": self._reset_epoch,
                "reset_id": self._reset_id,
                "reset_offset": self._reset_offset,
                "was_reset": True,
            }


REMEMBER_BATCH_MAX_RECORDS = 50
REMEMBER_BATCH_MAX_BYTES = 60000


def iter_remember_batches(records, max_records=REMEMBER_BATCH_MAX_RECORDS, max_bytes=REMEMBER_BATCH_MAX_BYTES):
    """Yield slices of `records` so each {"op":"remember","records":batch} wire frame stays within
    both count and byte caps using the exact same encoder as HostLink._send()."""
    if max_records < 1:
        return
    batch = []
    for rec in records:
        cand = batch + [rec]
        encoded = remote.encode_frame({"op": "remember", "records": cand})
        if len(cand) <= max_records and len(encoded) <= max_bytes:
            batch = cand
            continue
        if batch:
            yield batch
            batch = []
        single = remote.encode_frame({"op": "remember", "records": [rec]})
        if len(single) <= max_bytes:
            batch = [rec]
    if batch:
        yield batch


class RemoteBackend:
    def __init__(self, hosts: Dict[str, str], *, owner: str = common.USER_OPEN_ID, send=common.send, log=common.log,
                 link_factory=remote.HostLink, state_path: Path = STATE, registry_path: Path = None,
                 clock=time.time, stats_path: Path = STATS, run=subprocess.run, notices: dict = None,
                 fetch_here=(), commit_writer=None, initial_state: dict = None):
        self.hosts = dict(hosts)
        self.notices = {**NOTICES, **gate_notices(), **(notices or {})}  # the server bot words refusals its own way
        # Hosts whose pictures and files this side fetches from Lark itself and hands over on stdin: the server bot's
        # hosts outside its own cluster (they hold no credentials of that bot, and the Mac bot is not in its groups).
        self.fetch_here = set(fetch_here or ())
        self.owner, self.send, self.log, self.clock = owner, send, log, clock  # send = DM to the owner
        self.run = run  # subprocess.run for writes (one ssh command each)
        self.state_path, self.registry_path, self.stats_path = Path(state_path), registry_path, Path(stats_path)
        self._commit_writer = commit_writer
        self.lock = threading.RLock()
        self._state_save_lock = threading.Lock()
        self._state_seq = 0
        self._saved_state_seq = 0
        self._life_lock = threading.Lock()
        self._threads: List[threading.Thread] = []
        self._stop: Optional[threading.Event] = None
        self._started = False
        self._closed = False
        self.snapshots: Dict[str, dict] = {}
        self.host_state: Dict[str, dict] = {lb: {"status": "connecting"} for lb in self.hosts}
        self.tails: Dict[str, RemoteTail] = {}       # sid -> tail
        self.states: Dict[str, dict] = {}            # sid -> last {"ev": "state"}
        self.screens: Dict[str, dict] = {}           # req -> response
        self.screen_events: Dict[str, threading.Event] = {}
        self.req_ids = itertools.count(1)
        self.state = dict(initial_state) if isinstance(initial_state, dict) else common.read_json(self.state_path, {})
        self.links = {lb: link_factory(lb, target, self.on_event, self.log) for lb, target in self.hosts.items()}

    def reload_state(self, data: dict):
        with self.lock:
            self.state = dict(data) if isinstance(data, dict) else {}
            self._state_seq += 1
            self._saved_state_seq = self._state_seq

    def _write_state_snapshot(self, snapshot: dict):
        if self._commit_writer is not None:
            self._commit_writer(self.state_path, snapshot)
        else:
            common.write_json(self.state_path, snapshot)

    def _persist_state(self, target_seq: int) -> None:
        """Serialize remote_state.json commits strictly in sequence order without holding self.lock
        across disk/fence I/O, skipping snapshots already superseded by a newer committed sequence."""
        with self._state_save_lock:
            with self.lock:
                if self._saved_state_seq >= target_seq:
                    return
                snap = json.loads(json.dumps(self.state))
                snap_seq = self._state_seq
            self._write_state_snapshot(snap)
            with self.lock:
                if snap_seq > self._saved_state_seq:
                    self._saved_state_seq = snap_seq

    def _write_stats_snapshot(self, snapshot: dict):
        if self._commit_writer is not None:
            self._commit_writer(self.stats_path, snapshot)
        else:
            common.write_json(self.stats_path, snapshot)

    # ------------------------------------------------------------ lifecycle
    def start(self, stop: threading.Event):
        with self._life_lock:
            if self._closed or self._started:
                return
            self._started = True
            self._stop = stop
            threads = []
            for link in self.links.values():
                t = threading.Thread(target=self._run_link, args=(link,), daemon=True, name=f"remote-{link.label}")
                threads.append(t)
            threads.append(threading.Thread(target=self._stats_loop, args=(stop,), daemon=True, name="remote-stats"))

            def closer():
                stop.wait()
                for link in self.links.values():
                    try:
                        link.close()
                    except Exception:
                        pass
            threads.append(threading.Thread(target=closer, daemon=True, name="remote-closer"))
            self._threads = threads
        for t in threads:
            t.start()

    def stop_and_join(self, timeout: float = 10.0) -> bool:
        ok = True
        eff = 10.0 if timeout is None else max(0.0, float(timeout))
        deadline = time.monotonic() + eff
        with self._life_lock:
            self._closed = True
            stop = self._stop
            threads = list(self._threads)
        if stop is not None:
            stop.set()
        for link in self.links.values():
            try:
                if link.close() is False:
                    ok = False
            except Exception:
                ok = False
        cur = threading.current_thread()
        for t in threads:
            if t is not cur and t.ident is not None:
                try:
                    t.join(timeout=max(0.0, deadline - time.monotonic()))
                    if t.is_alive():
                        ok = False
                except Exception:
                    ok = False
        for link in self.links.values():
            rem = max(0.0, deadline - time.monotonic())
            saj = getattr(link, "stop_and_join", None)
            if callable(saj):
                try:
                    if saj(timeout=rem) is False:
                        ok = False
                except TypeError:
                    try:
                        if saj() is False:
                            ok = False
                    except Exception:
                        ok = False
                except Exception:
                    ok = False
                continue
            jp = getattr(link, "join_pingers", None)
            if callable(jp):
                try:
                    if jp(timeout=rem) is False:
                        ok = False
                except TypeError:
                    try:
                        if jp() is False:
                            ok = False
                    except Exception:
                        ok = False
                except Exception:
                    ok = False
        return ok

    def _run_link(self, link):
        link.run()  # returns only on a refusal that needs the user, or on close

    def _stats_loop(self, stop):
        while not stop.wait(60):
            try:
                self._write_stats_snapshot({"updated": self.clock(),
                                            "hosts": {lb: lk.stats for lb, lk in self.links.items()}})
            except Exception as exc:
                self.log(f"remote stats save stopped: {exc}")
                break

    # ------------------------------------------------------------ events from the agents
    def on_event(self, label, ev):
        kind = ev.get("ev")
        save_seq = None
        deferred_tail_effects = None
        with self.lock:
            if kind == "hello":
                self.host_state[label] = {"status": "connected", "since": self.clock()}
                if label in self.snapshots:
                    self.snapshots[label]["stale"] = True
                for tail in self.tails.values():
                    if tail.label == label:
                        tail.drop_queue()
                        self.links[label]._send(tail.request())
                for sid in [s for s, t in self.tails.items() if t.label == label]:
                    self.states.pop(sid, None)
                records = list((self.state.get(label) or {}).get("remember", {}).values())
                for batch in iter_remember_batches(records):
                    self.links[label]._send({"op": "remember", "records": batch})
            elif kind == "sessions":
                first = label not in self.snapshots or self.snapshots[label].get("stale")
                self.snapshots[label] = {"sessions": ev.get("sessions") or [], "at": self.clock(),
                                         "gen": ev.get("gen")}
                if first:  # first list after (re)connecting: bind now instead of at the next minute's sync
                    try:
                        SYNC_FLAG.touch()
                    except OSError:
                        pass
                changed_auto = self._auto_join(label, ev.get("sessions") or [], save=False)
                changed_rem = self._remember(label, ev.get("sessions") or [], save=False)
                if changed_auto or changed_rem:
                    save_seq = self._state_seq
            elif kind == "refused":
                self.host_state[label] = {"status": "refused", "kind": ev.get("kind"), "line": ev.get("line")}
                if ev.get("notify", True):  # gated links: the leader DMs once per gateway (server_bridge)
                    text = self.notices.get(ev.get("kind"), self.notices["refused"]).format(host=label,
                                                                                             line=ev.get("line"))
                    self.send(f"【远端 {label}】{text}", user_id=self.owner)
            elif kind in ("entries", "reset", "skipped"):
                tail = self.tails.get(ev.get("sid"))
                if tail and tail.label == label:
                    if hasattr(tail, "_dispatch_side_effects"):
                        deferred_tail_effects = (tail, tail.on_event(ev, defer_side_effects=True))
                    else:
                        tail.on_event(ev)
            elif kind == "state":
                self.states[ev.get("sid")] = ev
            elif kind == "screen":
                req = str(ev.get("req"))
                self.screens[req] = ev
                done = self.screen_events.get(req)
                if done:
                    done.set()
            elif kind == "error":
                self.log(f"remote {label}: agent error {ev.get('code')}")
        if deferred_tail_effects is not None:
            tail_obj, (reset_notify, resend_req) = deferred_tail_effects
            tail_obj._dispatch_side_effects(reset_notify, resend_req)
        if save_seq is not None:
            self._persist_state(save_seq)
    def fetch_and_push(self, label, refs) -> list:
        """A host that cannot fetch from Lark itself (fetch_here): download the files here with this side's bot
        (server-app.json on the server), hand them over on stdin (filepush), remove the local copies. -> the entries for
        the prompt's "stored"; AdapterError when any step fails (nothing was typed)."""
        import shutil
        import filepush
        import remote_agent
        transit = Path.home() / ".cache" / "lark-bridge" / "server" / "transit" / uuid.uuid4().hex[:12]
        try:
            remote_agent._ensure_managed_hierarchy(str(Path.home() / ".cache"), ("lark-bridge", "server", "transit"))
            got, why = remote_agent.fetch_attachments(str(Path.home()), refs, which="server", inbox=str(transit))
            if why:
                raise AdapterError("remote_not_sent:" + why)
            entries, why = filepush.push(self.run, self.hosts[label],
                                         [{"path": e["path"], "kind": e["kind"], "name": e.get("name")} for e in got],
                                         label=label, day=refs[0]["day"])
        finally:  # the bytes only passed through the server
            shutil.rmtree(transit, ignore_errors=True)
        if why:
            raise AdapterError("remote_not_sent:" + why)
        return entries

    def link_state(self, label) -> dict:
        link = self.links.get(label)
        st = (link.stats.get("state") if link else None) or ""
        if st.startswith("refused:"):
            hs = self.host_state.get(label) or {}
            return {"status": "refused", "kind": st.split(":", 1)[1], "line": hs.get("line")}
        return {"status": "connected" if st == "connected" else "disconnected"}

    def unknown_hosts(self) -> set:
        """Hosts whose current session list we do not know: their groups must not count as missing."""
        return {lb for lb in self.hosts if lb not in self.snapshots or self.link_state(lb)["status"] != "connected"}

    # ------------------------------------------------------------ auto-join (decision 1)
    def _auto_join(self, label, sessions, save=True):
        with self.lock:
            host = self.state.setdefault(label, {})
            known = set(host.get("known") or [])
            fresh = [r for r in sessions if r.get("sid") and r["sid"] not in known]
            if host.get("baseline_done") and not fresh:
                return False
            # REMOTE_GROUPS: the hosts whose new sessions get groups by themselves. On the Mac every connected host is in
            # it; the server bridge connects all nodes but auto-groups only the listed ones (clusters.json auto_group).
            # Others only by /group in a DM.
            listed = common.setting("REMOTE_GROUPS")
            auto = listed is None or label in listed
            if not host.get("baseline_done"):  # the first list after enabling, even an empty one
                host["baseline_done"] = True
                host["preexisting"] = sorted(r["sid"] for r in fresh)
                if fresh and auto:
                    names = "、".join(f"{r.get('name') or r['sid'][:8]}（{r.get('cwd')}）" for r in fresh)
                    self.send(f"【远端 {label}】自动接入已开启。下面这些会话在开启前就在跑，没有自动建群：{names}。"
                              f"要接哪个，就私信我 /group {label}/名字。以后新开的会话会自动建群（只出不进）。",
                              user_id=self.owner)
            else:
                for r in fresh if auto else []:
                    name = self.display_name(label, r, sessions)
                    title = os.path.basename((r.get("cwd") or "").rstrip("/")) or "远端会话"
                    if (registry.find(f"{label}/{name}", "", self.registry_path) or {}).get("doing"):
                        title = ""  # spawn_session.py --host wrote the task name already: keep it
                    registry.upsert(f"{label}/{name}", f"{label}:{r.get('cwd')}", title, path=self.registry_path)
                    self.log(f"remote {label}: new session {name} ({r['sid'][:8]}) registered for a group")
                try:
                    SYNC_FLAG.touch()
                except OSError:
                    pass
            host["known"] = sorted(known | {r["sid"] for r in fresh})
            self._state_seq += 1
            seq = self._state_seq
        if save:
            self._persist_state(seq)
        return True

    REMEMBER_KEEP = 7 * 86400

    def _remember(self, label, sessions, save=True):
        """Identity of every session seen (pid, kernel start time, pane, sid): lets the agent keep recognising it if
        Claude Code's session file disappears while the session runs (remote_agent.discover)."""
        with self.lock:
            host = self.state.setdefault(label, {})
            book = host.setdefault("remember", {})
            now, changed = int(time.time()), False
            for r in sessions:
                if not r.get("sid") or r.get("procStart") is None or r.get("bare") or r.get("agent", "claude") != "claude":
                    continue  # only Claude sessions in tmux / herdr are recognised again without their session file
                entry = {k: r.get(k) for k in ("pid", "sid", "name", "cwd", "kind", "entrypoint", "version", "tmux",
                                               "procStart")}
                old = book.get(r["sid"]) or {}
                if {k: v for k, v in old.items() if k != "seen"} != entry or now - old.get("seen", 0) > 3600:
                    book[r["sid"]] = dict(entry, seen=now)
                    changed = True
            for sid in [k for k, v in book.items() if now - v.get("seen", 0) > self.REMEMBER_KEEP]:
                del book[sid]
                changed = True
            if changed:
                self._state_seq += 1
                seq = self._state_seq
            else:
                seq = None
        if changed and save and seq is not None:
            self._persist_state(seq)
        return changed

    def remembered(self, label, sid):
        return ((self.state.get(label) or {}).get("remember") or {}).get(sid)

    @staticmethod
    def display_name(label, rec, sessions):
        name = rec.get("name") or f"{rec.get('agent') or 'claude'}-{str(rec.get('sid'))[:6]}"
        same = [r for r in sessions if (r.get("name") or f"{r.get('agent') or 'claude'}-{str(r.get('sid'))[:6]}") == name]
        return name if len(same) <= 1 else f"{name}-{str(rec.get('sid'))[:6]}"

    # ------------------------------------------------------------ requests to the agents
    def open_tail(self, label, sid, path, fgen=None, offset=None, since=None, kind="claude") -> RemoteTail:
        with self.lock:
            tail = self.tails.get(sid)
            if tail is None or tail.path != path:
                tail = RemoteTail(self, label, sid, path, fgen, offset, since, kind)
                self.tails[sid] = tail
            link = self.links.get(label)
        if link:
            link._send(tail.request())
        return tail

    def write(self, label, req, run=None, timeout=45, write_guard=None) -> dict:
        """One write as its own short ssh command (the request and the text travel on stdin).
        Payload/command preparation stays off-lock; `write_guard` (when given) protects actual submission."""
        target = self.hosts[label]
        body = remote.payload() + (json.dumps(req, ensure_ascii=False) + "\n").encode("utf-8")
        cmd = remote.command(target)
        run = run or self.run
        guard = write_guard if callable(write_guard) else contextlib.nullcontext
        try:
            if callable(write_guard) and RemoteAdapter._accepts_write_guard(run):
                res = run(cmd, input=body, capture_output=True, timeout=timeout,
                          start_new_session=remote.SSH_OWN_SESSION, write_guard=write_guard)
            else:
                with guard():
                    res = run(cmd, input=body, capture_output=True, timeout=timeout,
                              start_new_session=remote.SSH_OWN_SESSION)
        except subprocess.TimeoutExpired:
            return {"stage": "unknown", "reason": "ssh_timeout"}
        except OSError:
            return {"stage": "not_sent", "reason": "ssh_unavailable"}
        kind, line = remote.classify(res.returncode, res.stderr.decode("utf-8", "replace"))
        result = None
        for raw in res.stdout.decode("utf-8", "replace").splitlines():
            try:
                ev = json.loads(raw)
            except ValueError:
                continue
            if isinstance(ev, dict) and ev.get("ev") == "result":
                result = ev
        if result is not None:
            return result
        if kind:
            return {"stage": "not_sent", "reason": f"gate:{kind}", "line": common.redact(line)}
        return {"stage": "unknown", "reason": f"no_result:{common.redact(line)[:80]}"}

    def screen_event(self, label, sid, lines=None, wait=SCREEN_WAIT) -> Optional[dict]:
        req = str(next(self.req_ids))
        done = threading.Event()
        with self.lock:
            self.screen_events[req] = done
        self.links[label]._send({"op": "screen", "sid": sid, "req": req, "lines": lines})
        done.wait(wait)
        with self.lock:
            self.screen_events.pop(req, None)
            ev = self.screens.pop(req, None)
        if not isinstance(ev, dict) or ev.get("error"):
            return None
        if ev.get("sid") is not None and ev.get("sid") != sid:
            return None
        return ev

    def screen(self, label, sid, lines=None, wait=SCREEN_WAIT) -> Optional[str]:
        ev = self.screen_event(label, sid, lines=lines, wait=wait)
        return ev.get("text") if isinstance(ev, dict) else None


class RemoteAdapter:
    """HerdrAdapter-shaped, read-only. Bindings: session "remote", workspace_id = host label, pane "label:%N"."""

    def __init__(self, backend: RemoteBackend):
        self.backend = backend

    def owns(self, pane_id: str) -> bool:
        return isinstance(pane_id, str) and pane_id.split(":", 1)[0] in self.backend.hosts

    def _records(self):
        out = []
        with self.backend.lock:
            for label, snap in self.backend.snapshots.items():
                sessions = snap.get("sessions") or []
                for r in sessions:
                    if not r.get("sid") or not (r.get("pane") or r.get("bare")):
                        continue
                    out.append((label, r, self.backend.display_name(label, r, sessions)))
        return out

    @staticmethod
    def pane_of(r):
        """A bare ssh session has no pane: "ssh:<pid>" names it (nothing is ever typed there)."""
        return r.get("pane") or f"ssh:{r.get('pid')}"

    def list_agents(self) -> List[dict]:
        agents = []
        for label, r, name in self._records():
            kind = r.get("agent") or "claude"
            sid = "" if r.get("provisional") else r["sid"]  # codex / agy before their first prompt
            if kind == "claude":
                path = remote_transcript(label, r.get("cwd"), r["sid"])
            else:
                path = f"remote:{label}:{r['transcript']}" if r.get("transcript") and sid else ""
            agents.append({"name": name, "workspace_id": label, "pane_id": f"{label}:{self.pane_of(r)}",
                           "terminal_id": r.get("tmux") or self.pane_of(r),
                           "agent_status": self._status(label, r["sid"]), "agent": kind, "bare": bool(r.get("bare")),
                           "agent_session": {"agent": kind, "kind": "id", "value": sid} if sid else None,
                           "session_info": {"sessionId": sid, "cwd": r.get("cwd"), "name": name},
                           "transcript": path, "remote": True})
        return agents

    def _find(self, pane_id):
        for label, r, name in self._records():
            if f"{label}:{self.pane_of(r)}" == pane_id:
                return label, r, name
        return None

    def bind(self, pane_id: str) -> Binding:
        found = self._find(pane_id)
        if not found:
            raise AdapterError("not_expected_claude_agent")
        label, r, _ = found
        return Binding("remote", label, pane_id, str(r.get("tmux") or self.pane_of(r)),
                       "pid" if r.get("provisional") else "id", r["sid"], int(r.get("pid") or 0),
                       r.get("agent") or "claude")

    def _check(self, binding: Binding):
        found = self._find(binding.pane_id)
        if not found or found[1].get("sid") != binding.native_session_value or \
                int(found[1].get("pid") or 0) != binding.pid:
            raise AdapterError("agent_identity_changed")
        return found

    def _status(self, label, sid) -> str:
        st = self.backend.link_state(label)
        if st.get("status") == "refused":
            return f"refused:{st.get('kind')}"
        if st.get("status") != "connected":
            return "disconnected"
        ev = self.backend.states.get(sid)
        return (ev or {}).get("status") or "unknown"

    def status(self, binding: Binding) -> str:
        label = binding.workspace_id
        if self.backend.link_state(label).get("status") != "connected":
            return self._status(label, binding.native_session_value)  # keep the last snapshot while offline
        self._check(binding)
        return self._status(label, binding.native_session_value)

    def read(self, binding: Binding, lines: int = 45) -> str:
        label, sid = binding.workspace_id, binding.native_session_value
        ev = self.backend.states.get(sid) or {}
        if ev.get("status") == "blocked" and ev.get("screen"):
            return ev["screen"]  # pushed with the state change; no extra command per check
        if self.backend.link_state(label).get("status") != "connected":
            raise AdapterError("remote_unavailable")
        self._check(binding)
        text = self.backend.screen(label, sid, lines)
        if text is None:
            raise AdapterError("remote_unavailable")
        return "\n".join(common.redact(text).rstrip("\n").splitlines()[-lines:])  # /status asks for the last 12, /screen for 45

    def read_for_trust(self, binding: Binding, lines: int = 45) -> Optional[str]:
        """Return a source-validated remote screen eligible for automatic folder-trust approval,
        or None when offline, binding changed, trust_screen_safe is absent/False, or local redaction
        alters the text. Never crops, calls broad splitlines(), or re-strips ANSI."""
        if type(lines) is not int or not 1 <= lines <= 500:
            return None
        label, sid = binding.workspace_id, binding.native_session_value
        if self.backend.link_state(label).get("status") != "connected":
            return None
        try:
            self._check(binding)
        except AdapterError:
            return None
        ev = self.backend.states.get(sid)
        if (isinstance(ev, dict) and ev.get("status") == "blocked"
                and isinstance(ev.get("screen"), str) and ev.get("screen")):
            if ev.get("trust_screen_safe") is not True:
                return None
            text = ev["screen"]
        else:
            screen_ev_fn = getattr(self.backend, "screen_event", None)
            if not callable(screen_ev_fn):
                return None
            res = screen_ev_fn(label, sid, lines)
            if not isinstance(res, dict) or res.get("trust_screen_safe") is not True:
                return None
            text = res.get("text")
            if not isinstance(text, str) or not text:
                return None
        if common.redact(text) != text:
            return None
        return text

    def open_tail(self, g: dict, offset=None, fgen=None):
        label, path = parse_remote_transcript(g["transcript"])
        return self.backend.open_tail(label, g.get("session_id"), path, fgen, offset, since=g.get("created"),
                                      kind=g.get("kind") or "claude")

    def unknown_hosts(self) -> set:
        return self.backend.unknown_hosts()

    def notice(self, status: str, host: str) -> Optional[str]:
        notices = getattr(self.backend, "notices", None) or dict(NOTICES, **gate_notices())
        if status == "disconnected":
            return notices["disconnected"].format(host=host)
        if status.startswith("refused:"):
            st = self.backend.link_state(host)
            return notices.get(status.split(":", 1)[1], notices["refused"]).format(host=host, line=st.get("line"))
        return None

    def alive(self, binding: Binding) -> bool:
        """Still in the host's current session list (only meaningful while connected)."""
        try:
            self._check(binding)
            return True
        except AdapterError:
            return False

    # writes (step 3). Who may write, and when, is decided in groups.py (_remote_gate) before any of these runs.
    KEYS = frozenset({"up", "down", "left", "right", "enter", "esc", "tab", "shift+tab", "space", "backspace",
                      "y", "n", *"123456789"})

    @staticmethod
    def _accepts_write_guard(fn) -> bool:
        import inspect
        try:
            return "write_guard" in inspect.signature(fn).parameters
        except (TypeError, ValueError):
            return False

    def _backend_write(self, label: str, req: dict, *, timeout: int, write_guard=None) -> dict:
        fn = self.backend.write
        if callable(write_guard):
            if self._accepts_write_guard(fn):
                return fn(label, req, timeout=timeout, write_guard=write_guard)
            with write_guard():
                return fn(label, req, timeout=timeout)
        return fn(label, req, timeout=timeout)

    def _write(self, binding: Binding, action: str, *, write_guard=None, **payload) -> dict:
        label = binding.workspace_id
        if self.backend.link_state(label).get("status") != "connected":
            raise AdapterError("remote_unavailable")
        _, r, _ = self._check(binding)
        if r.get("bare"):
            raise AdapterError("remote_not_sent:bare_ssh_session")
        req = {"op": "hello", "mode": "send", "action": action, "sid": binding.native_session_value,
               "pid": binding.pid, "pane": r["pane"], "req": uuid.uuid4().hex[:12], "label": label}
        known = self.backend.remembered(label, binding.native_session_value)
        if known:
            req["remember"] = known
        req.update(payload)
        files = payload.get("files") or []
        n_doc = sum(1 for f in files if f.get("kind") == "file")  # up to 100 MB each, Lark -> server
        timeout = 45 + 30 * (len(files) - n_doc) + 150 * n_doc + (90 if action == "relaunch" else 0)
        res = self._backend_write(label, req, timeout=timeout, write_guard=write_guard)
        stage, reason = res.get("stage"), str(res.get("reason") or "")
        if stage == "submitted":
            return res
        if stage == "not_sent":
            raise AdapterError("remote_not_sent:" + reason)
        raise AdapterError("delivery_unknown:" + reason)

    def clear_draft(self, binding, *, write_guard=None):
        return self._write(binding, "clear_draft", write_guard=write_guard)

    def move_to_herdr(self, binding, *, write_guard=None) -> dict:
        """/move-herdr for a session in a bare ssh window (remote_agent.move_to_herdr does the work on the host)."""
        label = binding.workspace_id
        if self.backend.link_state(label).get("status") != "connected":
            raise AdapterError("remote_unavailable")
        _, r, _ = self._check(binding)
        if not r.get("bare"):
            raise AdapterError("remote_not_sent:not_bare")
        res = self._backend_write(
            label,
            {"op": "hello", "mode": "move_herdr", "sid": r["sid"], "pid": r.get("pid"),
             "procStart": r.get("procStart"), "label": label, "req": uuid.uuid4().hex[:12]},
            timeout=200, write_guard=write_guard,
        )
        stage, reason = res.get("stage"), str(res.get("reason") or "")
        if stage == "submitted":
            return res
        if stage == "not_sent":
            raise AdapterError("remote_not_sent:" + reason)
        raise AdapterError("delivery_unknown:" + reason)

    def relaunch(self, binding, *, name, sid, model=None, effort=None, human, write_guard=None):
        """/model or /effort: the host exits the idle session and starts the same session id again in its pane with
        the new --model / --effort (remote_agent.relaunch). sid is checked there against the session itself."""
        if human is not True:
            raise AdapterError("human_input_required")
        return self._write(binding, "relaunch", model=model, effort=effort, write_guard=write_guard)

    def prompt(self, binding, text, files=None, who="群主", write_guard=None):
        """files: picture and file references (message id, file key; a file also its kind and name); the remote host
        downloads them from Lark itself."""
        try:
            text = remote_agent.sanitize_terminal_text(text, action="prompt")
        except ValueError as exc:
            code = str(exc)
            raise AdapterError("invalid_prompt" if code == "empty_text" else code) from None
        extra = {}
        if files:
            if len(files) > attachments.MAX_REMOTE_FILES:
                raise AdapterError("remote_not_sent:too_many_files")
            day = time.strftime("%Y%m%d")
            refs = [dict({"message_id": f["message_id"], "file_key": f["file_key"], "index": int(f["index"]),
                          "day": day}, **({"kind": "file", "name": f["name"]} if f.get("kind") == "file" else {}))
                    for f in files]
            extra["files_note"] = attachments.remote_note_head(list(files), who)
            if binding.workspace_id in self.backend.fetch_here:
                extra["stored"] = self.backend.fetch_and_push(binding.workspace_id, refs)
            else:
                extra["files"] = refs
        return self._write(binding, "prompt", text=text, write_guard=write_guard, **extra)

    def send_keys(self, binding, keys, *, human, require_blocked=False, expected_menu=None, write_guard=None):
        if human is not True:
            raise AdapterError("human_input_required")
        norm = []
        for k in keys or []:
            k = str(k).lower()
            k = "esc" if k == "escape" else k
            if k not in self.KEYS:
                raise AdapterError("key_not_allowed")
            norm.append(k)
        if not norm:
            raise AdapterError("invalid_keys")
        if expected_menu is not None and not remote_agent.validate_expected_menu_spec(expected_menu):
            raise AdapterError("bad_expected_menu")
        extra = {}
        if require_blocked or expected_menu is not None:
            extra["require_blocked"] = True
        if expected_menu is not None:
            extra["expected_menu"] = expected_menu
        return self._write(binding, "keys", keys=norm, write_guard=write_guard, **extra)

    def type_text(self, binding, text, *, human, expected_menu=None, write_guard=None):
        if human is not True:
            raise AdapterError("human_input_required")
        if expected_menu is not None and not remote_agent.validate_expected_menu_spec(expected_menu):
            raise AdapterError("bad_expected_menu")
        try:
            text = remote_agent.sanitize_terminal_text(text, action="type")
        except ValueError as exc:
            code = str(exc)
            raise AdapterError("invalid_prompt" if code == "empty_text" else code) from None
        st = self._status(binding.workspace_id, binding.native_session_value)
        if st in ("idle", "done", "working"):
            raise AdapterError("not_in_menu")
        extra = {"expected_menu": expected_menu} if expected_menu is not None else {}
        return self._write(binding, "type", text=text, write_guard=write_guard, **extra)


def remote_transcript(label, cwd, sid) -> str:
    import re
    return f"remote:{label}:~/.claude/projects/{re.sub(r'[^A-Za-z0-9]', '-', cwd or '')}/{sid}.jsonl"


def parse_remote_transcript(value: str):
    _, label, path = value.split(":", 2)
    return label, path


class CompositeAdapter:
    """herdr for local panes, RemoteAdapter for "label:%N" panes. A herdr failure still aborts the sync, as before."""

    def __init__(self, local, remote_adapter: RemoteAdapter):
        self.local, self.remote = local, remote_adapter

    def _pick(self, pane_id):
        return self.remote if self.remote.owns(pane_id) else self.local

    def list_agents(self):
        return list(self.local.list_agents()) + self.remote.list_agents()

    def bind(self, pane_id):
        return self._pick(pane_id).bind(pane_id)

    def status(self, binding):
        return self._pick(binding.pane_id).status(binding)

    def read(self, binding, lines=45):
        return self._pick(binding.pane_id).read(binding, lines)

    def read_for_trust(self, binding, lines=45):
        target = self._pick(binding.pane_id)
        reader = getattr(target, "read_for_trust", None)
        return reader(binding, lines) if callable(reader) else None

    def prompt(self, binding, text, write_guard=None, **kw):
        target = self._pick(binding.pane_id)
        if write_guard is not None:
            if RemoteAdapter._accepts_write_guard(target.prompt):
                return target.prompt(binding, text, write_guard=write_guard, **kw)
            with write_guard():
                return target.prompt(binding, text, **kw)
        return target.prompt(binding, text, **kw)

    def send_keys(self, binding, keys, *, human, require_blocked=False, expected_menu=None, write_guard=None):
        target = self._pick(binding.pane_id)
        kw = {"human": human}
        if require_blocked or expected_menu is not None:
            kw["require_blocked"] = True
        if expected_menu is not None:
            kw["expected_menu"] = expected_menu
        if write_guard is not None:
            if RemoteAdapter._accepts_write_guard(target.send_keys):
                kw["write_guard"] = write_guard
                return target.send_keys(binding, keys, **kw)
            with write_guard():
                return target.send_keys(binding, keys, **kw)
        return target.send_keys(binding, keys, **kw)

    def relaunch(self, binding, write_guard=None, **kw):
        target = self._pick(binding.pane_id)
        if write_guard is not None:
            if RemoteAdapter._accepts_write_guard(target.relaunch):
                return target.relaunch(binding, write_guard=write_guard, **kw)
            with write_guard():
                return target.relaunch(binding, **kw)
        return target.relaunch(binding, **kw)

    def argv_of(self, pid):
        return self.local.argv_of(pid)

    def native_info(self, kind, pid, cwd=None):
        return self.local.native_info(kind, pid, cwd)  # local codex / agy only; remote ones come with their record

    def resume_session(self, *a, write_guard=None, **kw):
        if write_guard is not None and RemoteAdapter._accepts_write_guard(self.local.resume_session):
            return self.local.resume_session(*a, write_guard=write_guard, **kw)
        return self.local.resume_session(*a, **kw)

    def server_fingerprint(self):
        """The local herdr server's (groups.GroupManager notices a herdr restart by it); remote hosts have none."""
        fp = getattr(self.local, "server_fingerprint", None)
        return fp() if fp else None

    def type_text(self, binding, text, *, human, expected_menu=None, write_guard=None):
        target = self._pick(binding.pane_id)
        kw = {"human": human}
        if expected_menu is not None:
            kw["expected_menu"] = expected_menu
        if write_guard is not None:
            if RemoteAdapter._accepts_write_guard(target.type_text):
                kw["write_guard"] = write_guard
                return target.type_text(binding, text, **kw)
            with write_guard():
                return target.type_text(binding, text, **kw)
        return target.type_text(binding, text, **kw)

    def open_tail(self, g, offset=None, fgen=None):
        return self.remote.open_tail(g, offset, fgen)

    def notice(self, status, host):
        return self.remote.notice(status, host)

    def alive(self, binding):
        return self.remote.alive(binding)

    def clear_draft(self, binding, *, write_guard=None):
        if not self.remote.owns(binding.pane_id):
            raise AdapterError("not_supported_here")
        return self.remote.clear_draft(binding, write_guard=write_guard)

    def move_to_herdr(self, binding, *, write_guard=None):
        if not self.remote.owns(binding.pane_id):
            raise AdapterError("not_supported_here")
        return self.remote.move_to_herdr(binding, write_guard=write_guard)

    def unknown_hosts(self):
        return self.remote.unknown_hosts()


def build(local_adapter, stop: threading.Event, log=common.log):
    """CompositeAdapter when REMOTE_GROUPS lists hosts (config.py); otherwise the local adapter unchanged."""
    labels = common.setting("REMOTE_GROUPS") or []
    if not labels:
        return local_adapter
    table = remote.hosts()
    hosts = {lb: table[lb] for lb in labels if lb in table}
    if not hosts:
        return local_adapter
    backend = RemoteBackend(hosts, log=log)
    backend.start(stop)
    log("remote groups on for %s (typing only after /input on in each group)" % ", ".join(hosts))
    return CompositeAdapter(local_adapter, RemoteAdapter(backend))
