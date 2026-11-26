#!/usr/bin/env python3
"""Look for credentials in a directory before it is committed (used by scripts/sync-export.sh).

  secretscan.py DIR

Regex rules for private keys, cloud and API tokens, and assignments that look like real secrets. Placeholders such
as <APP_SECRET> or "xxx" are ignored. Prints path:line: rule for every hit (not the value). Exit 1 on any hit.
Use gitleaks or trufflehog as well when they are installed; this is the floor, not a replacement.
"""
import re
import sys
from pathlib import Path

RULES = [
    ("private-key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("aws-access-key", re.compile(r"\b(AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("github-token", re.compile(r"\b(ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}\b|\bgithub_pat_[A-Za-z0-9_]{40,}")),
    ("openai-anthropic-key", re.compile(r"\bsk-(ant-|proj-)?[A-Za-z0-9_-]{20,}")),
    ("google-api-key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("slack-token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}")),
    ("lark-tenant-token", re.compile(r"\b[tu]-[a-z0-9]{30,}\b")),
    ("assigned-secret", re.compile(
        r"""(?i)\b(app_?secret|secret|password|passwd|api_?key|access_?token|token)\b["']?\s*[:=]\s*["']([^"'<>\s]{12,})["']""")),
]
# Fake values the redaction tests feed in on purpose. A hit is skipped only when the matched text itself is one of
# these (or, for a key header, the line is the tests' three-line dummy key).
FAKE = ("abcdefghij", "s3cr3t-value", "must-not-be-retained", "AKIAABCDEFGHIJKLMNOP", "supersecretvalue",
        "eyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0", "t-g1044ab1234567890abcdefghijklmnopqrst")
FAKE_LINE = ("PRIVATE KEY-----\\nabc\\n-----END",)
PLACEHOLDER = re.compile(r"(?i)^(x+|\*+|\.+|placeholder|changeme|your[-_].*|example.*|dummy.*|fake.*|test.*|secret-?\d*)$")


def main():
    root = Path(sys.argv[1])
    hits = 0
    for f in sorted(root.rglob("*")):
        if not f.is_file() or ".git" in f.relative_to(root).parts:
            continue
        try:
            text = f.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for n, line in enumerate(text.splitlines(), 1):
            for name, rx in RULES:
                m = rx.search(line)
                if not m:
                    continue
                if name == "assigned-secret" and PLACEHOLDER.match(m.group(2)):
                    continue
                if any(x in m.group(0) for x in FAKE) or any(x in line for x in FAKE_LINE):
                    continue
                print(f"{f.relative_to(root)}:{n}: {name}")
                hits += 1
    print(f"secretscan: {hits} hit(s)", file=sys.stderr)
    sys.exit(1 if hits else 0)


if __name__ == "__main__":
    main()
