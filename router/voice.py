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
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import common  # noqa: E402
import config  # noqa: E402

CLI = config.LARK_CLI
PROFILE = config.LARK_PROFILE
VOICE_DIR = HERE / "voice"


def _lark_env():
    env = {k: v for k, v in os.environ.items() if not k.startswith(("LARK", "FEISHU"))}
    if config.LARK_CONFIG_DIR:
        env["LARKSUITE_CLI_CONFIG_DIR"] = str(config.LARK_CONFIG_DIR)
    env.update(LARKSUITE_CLI_NO_UPDATE_NOTIFIER="1", LARKSUITE_CLI_NO_SKILLS_NOTIFIER="1")
    return env


def _lark(args, cwd=None, timeout=90):
    proc = subprocess.run([CLI, "--profile", PROFILE, *args], env=_lark_env(), cwd=cwd, capture_output=True, text=True,
                          timeout=timeout)
    if proc.returncode:
        detail = common.redact((proc.stderr or proc.stdout or "").strip())[:300]
        raise RuntimeError(f"lark-cli {args[:2]} failed (exit {proc.returncode}): {detail}")
    return json.loads(proc.stdout)


def download(message_id: str):
    """The voice message's audio file (as Lark stores it, opus) and its duration in ms."""
    data = _lark(["api", "GET", f"/open-apis/im/v1/messages/{message_id}", "--as", "bot"])
    item = (data.get("data") or {}).get("items", [{}])[0]
    if item.get("msg_type") != "audio":
        raise ValueError(f"message is {item.get('msg_type')}, not audio")
    content = json.loads((item.get("body") or {}).get("content") or "{}")
    VOICE_DIR.mkdir(exist_ok=True)
    rel = f"voice/{message_id}.opus"  # lark-cli only writes to cwd-relative paths
    _lark(["im", "+messages-resources-download", "--as", "bot", "--message-id", message_id, "--file-key",
           content["file_key"], "--type", "file", "--output", rel], cwd=HERE, timeout=120)
    return HERE / rel, int(content.get("duration") or 0)


def to_wav(path: Path) -> Path:
    out = path.with_suffix(".wav")
    try:
        subprocess.run([config.FFMPEG, "-loglevel", "error", "-y", "-i", str(path), "-ac", "1", "-ar", "16000", str(out)],
                       check=True, capture_output=True, text=True, timeout=120)
    except subprocess.CalledProcessError as exc:
        detail = common.redact((exc.stderr or exc.stdout or "").strip())[:300]
        raise RuntimeError(f"ffmpeg failed (exit {exc.returncode}): {detail}") from None
    return out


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
