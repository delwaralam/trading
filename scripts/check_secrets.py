#!/usr/bin/env python3
"""Block commits that contain secrets. Standard library only.

Usage:
  python3 scripts/check_secrets.py --staged     # used by the git pre-commit hook
  python3 scripts/check_secrets.py FILE...      # check specific files

Exit code 0 = clean, 1 = a secret or a forbidden file was found.
The output shows the file and line, never the secret itself.
"""
import re
import subprocess
import sys
from pathlib import Path

# Patterns for common secret formats. Each entry: (name, regex).
PATTERNS = [
    ("Anthropic API key", re.compile(r"sk-ant-[A-Za-z0-9_\-]{20,}")),
    ("Telegram bot token", re.compile(r"(?<!\d)\d{8,12}:[A-Za-z0-9_\-]{30,}")),
    ("Alpaca key id header", re.compile(r"APCA-API-(KEY-ID|SECRET-KEY)\s*[:=]")),
    ("Private key block", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("Assigned secret", re.compile(
        r"(?i)\b(api[_-]?key|secret|token|password|passwd)\b\s*[:=]\s*['\"]?[A-Za-z0-9_\-]{16,}")),
]

# Files that must never be committed, whatever their content.
FORBIDDEN_NAMES = re.compile(r"(^|/)(\.env(\..*)?|.*\.env|bot/config\.json)$")
FORBIDDEN_EXT = (".db", ".db-journal", ".db-wal", ".db-shm")

# Lines that show a placeholder, not a real secret.
PLACEHOLDER = re.compile(r"(?i)(your[-_ ]|example|placeholder|xxxx|<.*>|\.\.\.)")


def staged_files():
    out = subprocess.run(["git", "diff", "--cached", "--name-only", "--diff-filter=ACM"],
                         capture_output=True, text=True, check=True).stdout
    return [line for line in out.splitlines() if line]


def staged_content(path):
    # Scan what will be committed, not the working copy. Read bytes: images and other
    # binary files are not UTF-8, and a secret inside them is still found as text.
    return subprocess.run(["git", "show", f":{path}"],
                          capture_output=True).stdout.decode("utf-8", errors="replace")


def scan(path, text):
    problems = []
    if FORBIDDEN_NAMES.search(path) or path.endswith(FORBIDDEN_EXT):
        problems.append(f"{path}: forbidden file (secrets or runtime data)")
        return problems
    for lineno, line in enumerate(text.splitlines(), 1):
        if PLACEHOLDER.search(line):
            continue
        for name, rx in PATTERNS:
            if rx.search(line):
                problems.append(f"{path}:{lineno}: looks like a {name}")
                break
    return problems


def main(argv):
    if argv[:1] == ["--staged"]:
        paths = staged_files()
        pairs = [(p, staged_content(p)) for p in paths]
    else:
        paths = argv
        pairs = []
        for p in paths:
            f = Path(p)
            if f.exists() and f.is_file():
                pairs.append((p, f.read_text(errors="replace")))
            elif FORBIDDEN_NAMES.search(p):
                pairs.append((p, ""))

    problems = []
    for path, text in pairs:
        problems.extend(scan(path, text))

    if problems:
        print("Commit blocked: possible secrets or forbidden files found.")
        for p in problems:
            print("  " + p)
        print("Remove the secret, or use an environment variable instead.")
        return 1
    print(f"Secret check passed ({len(pairs)} file(s)).")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
