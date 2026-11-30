"""Voice messages for the bridge (optional): fetch the message's audio from Lark as the bot, convert it to 16 kHz mono
WAV (needs ffmpeg), and hand it to the speech-to-text module named by config.ASR_MODULE: a local module of yours
(not in the repository) with `transcribe(wav_path) -> str`; its key file, if any, goes in config.ASR_KEY_FILE (masked
in everything the bridge posts). Without ASR_MODULE voice messages are not transcribed.

  python voice.py <message_id>      transcribe a Lark voice message (test)
  python voice.py --file <path>     transcribe a local audio file (test)
"""
import importlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import common  # noqa: E402
import config  # noqa: E402
from envpolicy import clean_env  # noqa: E402

CLI = config.LARK_CLI
PROFILE = config.LARK_PROFILE
VOICE_DIR = HERE / "voice"
KEEP_DAYS = 7
VOICE_INPUT_CAP = 10 * 1024 * 1024
VOICE_WAV_CAP = 100 * 1024 * 1024
VOICE_TOTAL_CAP = 100 * 1024 * 1024
_MID_RE = re.compile(r"om_[A-Za-z0-9_]{1,80}")
_FILE_KEY_RE = re.compile(r"[A-Za-z0-9_.-]{1,200}")


def _valid_mid(message_id: str) -> str:
    if not isinstance(message_id, str) or not _MID_RE.fullmatch(message_id):
        raise ValueError("bad_message_id")
    return message_id


def _lark_env():
    return common.lark_env()


def _lark(args, cwd=None, timeout=90, max_file_bytes=None):
    cmd = [CLI, "--profile", PROFILE, *args]
    if max_file_bytes is not None:
        cmd = common.wrap_fsize_argv(cmd, max_file_bytes)
    proc = subprocess.run(cmd, env=_lark_env(), cwd=cwd, capture_output=True, text=True,
                          timeout=timeout)
    if proc.returncode:
        detail = common.redact((proc.stderr or proc.stdout or "").strip())[:300]
        raise RuntimeError(f"lark-cli {args[:2]} failed (exit {proc.returncode}): {detail}")
    return json.loads(proc.stdout)


def cleanup(days: int = KEEP_DAYS, now: float = None):
    cur = time.time() if now is None else now
    try:
        st_dir = os.lstat(VOICE_DIR)
    except OSError:
        return
    if not stat.S_ISDIR(st_dir.st_mode) or st_dir.st_uid != os.getuid():
        return
    for entry in VOICE_DIR.iterdir():
        if entry.name.startswith(".stage-"):
            continue
        try:
            st = os.lstat(entry)
            if stat.S_ISLNK(st.st_mode) or st.st_uid != os.getuid():
                continue
            if cur - st.st_mtime > days * 86400:
                if stat.S_ISDIR(st.st_mode):
                    shutil.rmtree(entry)
                elif stat.S_ISREG(st.st_mode):
                    os.unlink(entry)
        except OSError:
            pass


def _inspect_private_regular(path: Path, max_bytes: int, *, tighten: bool = False) -> int:
    flags = (os.O_RDONLY
             | getattr(os, "O_NOFOLLOW", 0)
             | getattr(os, "O_NONBLOCK", 0)
             | getattr(os, "O_CLOEXEC", 0))
    fd = os.open(str(path), flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_nlink != 1:
            raise ValueError("unsafe_voice_file")
        if st.st_size <= 0 or st.st_size > max_bytes:
            raise ValueError("voice_too_large" if st.st_size > max_bytes else "voice_empty")
        if tighten:
            os.fchmod(fd, 0o600)
        return st.st_size
    finally:
        os.close(fd)


def download(message_id: str):
    """The voice message's audio file (as Lark stores it, opus) and its duration in ms."""
    _valid_mid(message_id)
    data = _lark(["api", "GET", f"/open-apis/im/v1/messages/{message_id}", "--as", "bot"])
    items = (data.get("data") or {}).get("items") if isinstance(data, dict) else None
    item = items[0] if isinstance(items, list) and items and isinstance(items[0], dict) else {}
    if item.get("msg_type") != "audio":
        raise ValueError(f"message is {item.get('msg_type')}, not audio")
    try:
        content = json.loads((item.get("body") or {}).get("content") or "{}")
    except ValueError:
        content = {}
    if not isinstance(content, dict):
        raise ValueError("malformed_audio_content")
    file_key = content.get("file_key")
    if not isinstance(file_key, str) or not _FILE_KEY_RE.fullmatch(file_key) or ".." in file_key:
        raise ValueError("bad_file_key")
    raw_dur = content.get("duration", 0)
    if isinstance(raw_dur, bool):
        raise ValueError("bad_duration")
    try:
        duration = max(0, int(raw_dur or 0))
    except (TypeError, ValueError):
        raise ValueError("bad_duration") from None

    vdir = common.ensure_managed_dir(VOICE_DIR)
    cleanup()
    stage = vdir / f".stage-{uuid.uuid4().hex[:12]}"
    os.mkdir(stage, 0o700)
    os.chmod(stage, 0o700)
    stage_root = stage.resolve()
    run_cwd = vdir.parent
    rel = str((stage / f"{message_id}.opus").relative_to(run_cwd))
    try:
        out = _lark(["im", "+messages-resources-download", "--as", "bot", "--message-id", message_id, "--file-key",
                     file_key, "--type", "file", "--output", rel], cwd=run_cwd, timeout=120,
                    max_file_bytes=VOICE_INPUT_CAP)
        if out is not None and not isinstance(out, dict):
            raise RuntimeError("malformed_download_response")
        data_out = (out or {}).get("data")
        if data_out is not None and not isinstance(data_out, dict):
            raise RuntimeError("malformed_download_response")
        saved = (data_out or {}).get("saved_path")
        entries = list(stage.iterdir())
        if len(entries) != 1:
            raise ValueError("unexpected_voice_stage_contents")
        cand = entries[0]
        if cand.is_symlink() or stage_root not in cand.resolve().parents:
            raise ValueError("download_outside_voice_dir")
        if saved is not None:
            if not isinstance(saved, str) or not saved.strip():
                raise RuntimeError("malformed_download_response")
            raw_saved = Path(saved)
            sp = raw_saved if raw_saved.is_absolute() else (run_cwd / raw_saved)
            if sp.is_symlink():
                raise ValueError("download_outside_voice_dir")
            try:
                if sp.resolve(strict=True) != cand.resolve(strict=True):
                    raise ValueError("download_outside_voice_dir")
            except OSError:
                raise ValueError("download_outside_voice_dir") from None
        _inspect_private_regular(cand, VOICE_INPUT_CAP, tighten=True)
        final = vdir / f"{message_id}.opus"
        if final.is_symlink():
            raise ValueError("unsafe_voice_target")
        if final.exists():
            st_old = os.lstat(final)
            if not stat.S_ISREG(st_old.st_mode) or st_old.st_uid != os.getuid():
                raise ValueError("unsafe_voice_target")
        os.replace(cand, final)
        return final, duration
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def to_wav(path: Path) -> Path:
    src = Path(path)
    in_size = _inspect_private_regular(src, VOICE_INPUT_CAP, tighten=False)
    wav_cap = min(VOICE_WAV_CAP, VOICE_TOTAL_CAP - in_size)
    if wav_cap <= 0:
        raise ValueError("voice_too_large")
    out = src.with_suffix(".wav")
    if out.parent.is_symlink() or out.is_symlink():
        raise ValueError("unsafe_voice_target")
    if out.exists():
        st_old = os.lstat(out)
        if not stat.S_ISREG(st_old.st_mode) or st_old.st_uid != os.getuid():
            raise ValueError("unsafe_voice_target")
    stage = out.parent / f".stage-wav-{uuid.uuid4().hex[:12]}"
    os.mkdir(stage, 0o700)
    os.chmod(stage, 0o700)
    tmp_wav = stage / f"{src.stem}.wav"
    try:
        cmd = common.wrap_fsize_argv(
            [config.FFMPEG, "-loglevel", "error", "-y", "-i", str(src), "-ac", "1", "-ar", "16000", str(tmp_wav)],
            wav_cap,
        )
        try:
            subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=120, env=clean_env())
        except subprocess.CalledProcessError as exc:
            detail = common.redact((exc.stderr or exc.stdout or "").strip())[:300]
            raise RuntimeError(f"ffmpeg failed (exit {exc.returncode}): {detail}") from None
        except subprocess.TimeoutExpired:
            raise RuntimeError("ffmpeg timed out") from None
        entries = list(stage.iterdir())
        if len(entries) != 1 or entries[0].name != tmp_wav.name:
            raise ValueError("unexpected_wav_stage_contents")
        wav_size = _inspect_private_regular(tmp_wav, wav_cap, tighten=True)
        if in_size + wav_size > VOICE_TOTAL_CAP:
            raise ValueError("voice_too_large")
        os.replace(tmp_wav, out)
        return out
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def asr():
    """The speech-to-text module (config.ASR_MODULE), imported on first use."""
    name = str(getattr(config, "ASR_MODULE", "") or "")
    if not name:
        raise RuntimeError("no speech-to-text configured: set config.ASR_MODULE (see config.example.py)")
    return importlib.import_module(name)


def transcribe_wav(wav_path) -> str:
    return str(asr().transcribe(Path(wav_path)) or "").strip()


def transcribe_message(message_id: str) -> str:
    path, _ = download(message_id)
    return transcribe_wav(to_wav(path))


if __name__ == "__main__":
    if sys.argv[1] == "--file":
        print(transcribe_wav(to_wav(Path(sys.argv[2]))))
    else:
        print(transcribe_message(sys.argv[1]))
