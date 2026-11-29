"""Settings for the Lark <-> Claude Code bridge on the Mac. Copy this file to router/config.py and fill it in.

router/config.py is yours (not in the repository). Nothing secret goes in either file: the App Secret lives only in
lark-cli's own store (`lark-cli config init --app-secret-stdin`), and a speech-to-text key, if any, in its own
chmod-600 file (ASR_KEY_FILE). The tests load this file, never your config.py, so keep every name here.

The server bridge's config.py is not written by hand: `server_deploy.py push` renders it from this one
(server_bridge.render_config), together with router/clusters.json (copy clusters.example.json).
"""
from pathlib import Path

# Lark: your bot (an app in the Lark / Feishu developer console with the permissions in the README)
LARK_CLI = "/opt/homebrew/bin/lark-cli"  # absolute path: the detached bridge does not use your shell's PATH
LARK_PROFILE = "bridge"                  # the lark-cli profile name you gave `lark-cli config init --name`
LARK_CONFIG_DIR = str(Path.home() / ".config" / "lark-bridge-cli")  # LARKSUITE_CLI_CONFIG_DIR of that profile
LARK_BRAND = "lark"                       # "lark" (Lark, international) or "feishu" (Feishu); picks the host netcheck probes
APP_ID = "cli_example0000"               # your bot's App ID (public); the App Secret is in lark-cli's store only
USER_OPEN_ID = "ou_example"              # your own open_id under this app (the bridge accepts nobody else)
BOT_NAME = "bridge-bot"                  # your bot's display name: @-detection before its own id is learned

# Claude Code
CLAUDE = "/opt/homebrew/bin/claude"      # absolute path
WORKDIR = Path.home() / "lark-cc-bridge" / "frontdesk"  # the front desk's folder (its --resume is per folder)
PARENT_SESSION = ""                      # optional: a session id the front desk's first turn forks from
CLAUDE_PERMISSION_ARGS = ["--dangerously-skip-permissions"]  # same mode as your interactive sessions
FRONTDESK_MODEL, FRONTDESK_EFFORT = "claude-opus-5-5", "xhigh"      # every front desk turn
NEW_SESSION_MODEL, NEW_SESSION_EFFORT = "claude-opus-5-5", "xhigh"  # spawn_session.py / spawn_worker.py defaults

# Front desk engine (the user switches in DM with /frontdesk claude|agy; this is only the default)
FRONTDESK_KIND = "claude"                # "claude" or "agy"
AGY = ""                                 # absolute path of agy; empty: found on PATH (or ~/.local/bin/agy)
FRONTDESK_AGY_MODEL, FRONTDESK_AGY_EFFORT = "gemini-4-neon", "xhigh"  # every agy front desk turn
FRONTDESK_AGY_TIMEOUT = 7200             # seconds before an agy turn is stopped (claude turns have no limit)
# FRONTDESK_MEMORY_DIR = ""              # optional: the Claude front desk's memory folder, merged into the agy rules;
#                                          default: Claude Code's memory folder of WORKDIR (~/.claude/projects/<WORKDIR>/memory)

# Codex and agy sessions (spawn_session.py --kind codex|agy): passed on that session's command line only
NEW_CODEX_MODEL, NEW_CODEX_EFFORT = "gpt-6.2-astra", "xhigh"
NEW_AGY_MODEL, NEW_AGY_EFFORT = "gemini-4-neon", "xhigh"
CODEX_EXTRA_ARGS = ["-c", "check_for_update_on_startup=false"]
AGY_EXTRA_ARGS = []

# Groups (second layer: on when ../herdr.local.json is valid; see router/herdr_config.py)
ENABLE_TEST_INJECTION = False            # production stays False; only explicit True at startup polls router/inject/
STYLE_SKIP_GROUPS = ()                   # group_style.py: session groups (e.g. "w1/name") left exactly as they are
# USER_LARK_CONFIG_DIR = ""              # optional: lark-cli folder holding the owner's authorization for Lark tags;
#                                          default: LARK_CONFIG_DIR here (the server derives its front desk node's folder)
WORKDOC_FOLDER_TOKEN = ""                # optional Drive folder (shared with you) to create work docs in
REDACT_FILES = []                        # extra local key files whose exact values are masked before posting

# LaunchAgents (autostart.py): folders put first on their PATH, e.g. [Path.home() / "<python distribution>/bin"]
EXTRA_PATH = []

# Voice messages (optional)
FFMPEG = "ffmpeg"
ASR_MODULE = ""                          # a local module of yours with transcribe(wav_path) -> str; "" = off
ASR_KEY_FILE = None                      # its key file, if any (chmod 600; masked in everything posted)

# Optional: your site's access control under ssh (router/access_gate.py). {} = plain ssh. Shape:
# ACCESS_GATE = {
#     "name": "SSH 访问控制",                  # how you call it (shown in notices)
#     "prefix": "gate:",                       # its refusal line on ssh's stderr starts with this
#     "refused_exit": 126,                     # its exit status for a refusal
#     "refusals": [["approval_required", "approval required"], ["renew_required", "renewal required"]],  # [kind, needle...]
#     "status_command": ["gate", "status", "--json"],   # optional: JSON with "auth_time" (the Mac's links)
#     "renew_command": ["gate", "renew"],               # optional: /renew on the server runs it once
#     "renew_words": [],                                # optional: more DM words for /renew
#     "notices": {}, "server_notices": {}, "renew_reply": "",  # optional wording (see access_gate.py)
# }
ACCESS_GATE = {}

# Remote sessions: the hosts whose groups this Mac bridge owns, from router/clusters.json (groups_by: mac).
# A missing or broken clusters.json means none (the safe side: never two owners).
try:
    import clusters as _clusters
    REMOTE_GROUPS = _clusters.safe_owned("mac")
except ImportError:
    REMOTE_GROUPS = []
