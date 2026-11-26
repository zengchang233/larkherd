#!/usr/bin/env python3
"""Scan a directory for words that must never be published (a local block list kept outside the repository).

  blockscan.py --blocklist FILE DIR [--summary]

FILE: one entry per line, case-insensitive; `re:` starts a Python regular expression; `#` starts a comment.
Prints every hit as path:line: entry (the matched text itself is not printed). Exit 1 when anything matched.
Binary files are checked too (as latin-1), so a word inside an image or archive is not missed.
"""
import argparse
import re
import sys
from collections import Counter
from pathlib import Path


def load(path):
    pats = []
    for raw in Path(path).read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("re:"):
            pats.append((line, re.compile(line[3:], re.I)))
        else:
            pats.append((line, re.compile(re.escape(line), re.I)))
    return pats


def scan(root, pats):
    hits = []
    for f in sorted(Path(root).rglob("*")):
        if not f.is_file() or ".git" in f.relative_to(root).parts:
            continue
        rel = f.relative_to(root)
        data = f.read_bytes()
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            text = data.decode("latin-1")
        for label, rx in pats:
            if rx.search(str(rel)):
                hits.append((str(rel), 0, label))
        for n, line in enumerate(text.splitlines(), 1):
            for label, rx in pats:
                if rx.search(line):
                    hits.append((str(rel), n, label))
    return hits


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--blocklist", required=True)
    ap.add_argument("--summary", action="store_true", help="counts per file and per entry instead of every line")
    ap.add_argument("dir")
    a = ap.parse_args()
    hits = scan(Path(a.dir), load(a.blocklist))
    if a.summary:
        for (f, c) in Counter(h[0] for h in hits).most_common():
            print(f"{c:5d}  {f}")
        print("---")
        for (e, c) in Counter(h[2] for h in hits).most_common():
            print(f"{c:5d}  {e}")
    else:
        for f, n, e in hits:
            print(f"{f}:{n}: {e}")
    print(f"blockscan: {len(hits)} hit(s)", file=sys.stderr)
    sys.exit(1 if hits else 0)


if __name__ == "__main__":
    main()
