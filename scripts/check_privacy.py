#!/usr/bin/env python3
"""Scan plugin repository files for accidental personal info, secrets, or real server profiles."""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKIP_DIRS = {".git", "lrworkspace", "__pycache__", "tasks", "state", "results", "bin", "dist"}
TEXT_SUFFIXES = {".md", ".py", ".json", ".yaml", ".yml", ".svg", ".sh", ".ps1", ".toml", ".txt", ".template"}

# Patterns for secrets, personal paths, private server identifiers, and emails/IPs.
RULES: list[tuple[str, re.Pattern[str]]] = [
    ("private_key_header", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("api_token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr|sk|AKIA)[A-Za-z0-9_-]{16,}\b")),
    ("email_address", re.compile(r"\b[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}\b")),
    ("ipv4_address", re.compile(r"\b(?!127\.0\.0\.1\b|0\.0\.0\.0\b)(?:\d{1,3}\.){3}\d{1,3}\b")),
    ("uuid", re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)),
    ("windows_user_path", re.compile(r"[A-Za-z]:\\Users\\(?!<|%|\$)[A-Za-z0-9_.-]+")),
    ("unix_home_user_path", re.compile(r"/(?:home|share/home|public/home|data01)/(?!\$USER\b|<)[A-Za-z0-9_.-]+")),
    ("personal_marker", re.compile(r"\b(?:zhuchenglong|zhanglab|zcl-bio|biowork|Human_Macaca|T2T_genome|Lamprey|LGALS|ONT_splice)\b", re.I)),
    ("hardcoded_drive_project", re.compile(r"\b[dD]:\\(?:biowork|project|work)\\")),
]

# Files that legitimately document generic example formats or excluded paths.
ALLOWLIST_SUBSTRINGS = (
    "example.com",
    "user@host",
    "Check for private",
    "personal_marker",
    "windows_user_path",
    "unix_home_user_path",
)


def main() -> None:
    issues: list[str] = []

    # 1. Ensure no real server profiles exist in servers/
    servers_dir = ROOT / "skills" / "lrw-bio-orchestrator" / "servers"
    if servers_dir.is_dir():
        for p in sorted(servers_dir.glob("*.md")):
            if p.name != "README.md":
                issues.append(f"[FORBIDDEN_FILE] {p.relative_to(ROOT)} (private server profile should not be shipped)")

    # 2. Scan text files
    for fp in sorted(ROOT.rglob("*")):
        if not fp.is_file():
            continue
        rel_parts = fp.relative_to(ROOT).parts
        if any(part in SKIP_DIRS for part in rel_parts):
            continue
        if fp.name == "check_privacy.py":
            continue
        if fp.suffix.lower() not in TEXT_SUFFIXES and fp.name not in (".gitignore", ".gitmodules", "LICENSE"):
            continue
        try:
            raw = fp.read_bytes()
            if raw.startswith(b"\xef\xbb\xbf"):
                issues.append(f"[BOM] {fp.relative_to(ROOT)}")
            txt = raw.decode("utf-8")
        except Exception as exc:
            issues.append(f"[READ_ERROR] {fp.relative_to(ROOT)}: {exc}")
            continue

        for lineno, line in enumerate(txt.splitlines(), 1):
            if any(tok in line for tok in ALLOWLIST_SUBSTRINGS):
                continue
            for label, rx in RULES:
                m = rx.search(line)
                if m:
                    issues.append(f"[{label}] {fp.relative_to(ROOT)}:{lineno} -> {m.group(0)}")

    if issues:
        print(f"PRIVACY AUDIT FAILED ({len(issues)} issue(s)):")
        for it in issues:
            print("  " + it)
        sys.exit(1)
    print("PRIVACY_AUDIT_PASSED (0 issues found)")


if __name__ == "__main__":
    main()
