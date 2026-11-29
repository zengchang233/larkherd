"""Environment policy for every process the bridge starts.

The bridge may be launched from inside a Claude Code session (terminal, herdr pane or the desktop app). Children
must not inherit that session's identity: CLAUDECODE, CLAUDE_CODE_SESSION_ID, the cross-session messaging socket and
token, host auth hand-offs, HERDR_PANE_ID and friends would make every remote turn act as the launching session.

This is an allowlist, not a denylist: hosts keep adding new identity variables. Model and effort overrides are kept
(kept on purpose); user settings in ~/.claude/settings.json still apply as usual.
Importing this module has no side effects and it imports nothing from the bridge or config.
"""
import os
from typing import Dict, Mapping, Optional

KEEP = frozenset({
    "HOME", "USER", "LOGNAME", "SHELL", "PATH", "LANG", "TMPDIR", "TERM", "TZ", "EDITOR", "VISUAL",
    # network: corporate proxies and CA bundles must survive, or claude/lark-cli cannot reach their APIs
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "all_proxy", "no_proxy",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS", "REQUESTS_CA_BUNDLE",
    # model / effort choices (not identity)
    "ANTHROPIC_MODEL", "ANTHROPIC_SMALL_FAST_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL", "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL", "CLAUDE_CODE_SUBAGENT_MODEL", "CLAUDE_CODE_EFFORT_LEVEL", "MAX_THINKING_TOKENS",
    # where the user keeps Claude config, if relocated
    "CLAUDE_CONFIG_DIR",
    # bridge's own knobs
    "BRIDGE_PYTHON",
})
KEEP_PREFIXES = ("LC_",)
EXPLICIT_LOCALE_KEYS = frozenset({
    "LC_ALL", "LC_CTYPE", "LC_NUMERIC", "LC_TIME", "LC_COLLATE", "LC_MONETARY",
    "LC_MESSAGES", "LC_PAPER", "LC_NAME", "LC_ADDRESS", "LC_TELEPHONE", "LC_MEASUREMENT", "LC_IDENTIFICATION",
})
MANIFEST_ENV_CEILING = KEEP | EXPLICIT_LOCALE_KEYS

# Never kept even if someone adds them to KEEP by mistake.
IDENTITY_PREFIXES = ("CLAUDECODE", "CLAUDE_CODE_SESSION", "CLAUDE_CODE_MESSAGING", "CLAUDE_CODE_HOST",
                     "CLAUDE_CODE_CHILD", "CLAUDE_CODE_SDK", "CLAUDE_AGENT_SDK", "CLAUDE_PID", "HERDR_")


def clean_env(base: Optional[Mapping[str, str]] = None, extra: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    """Return a fresh environment for a detached bridge child."""
    base = os.environ if base is None else base
    env = {}
    for key, value in base.items():
        if key.startswith(IDENTITY_PREFIXES):
            continue
        if key in KEEP or key.startswith(KEEP_PREFIXES):
            env[key] = value
    env.setdefault("PATH", "/usr/bin:/bin:/usr/sbin:/sbin")
    if extra:
        env.update(extra)
    return env


def dropped_keys(base: Optional[Mapping[str, str]] = None):
    """Names (never values) of variables clean_env removes; for local diagnostics."""
    base = os.environ if base is None else base
    kept = clean_env(base)
    return sorted(k for k in base if k not in kept)
