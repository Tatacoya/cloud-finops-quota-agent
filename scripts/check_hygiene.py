"""Pre-commit / CI repository hygiene and hardcoded-secret scanner.

Scans tracked (or non-ignored) repository files for forbidden artifacts (such as
``.env`` files, private keys, Terraform state, or service-account JSON keys) and
common hardcoded credential patterns. Exits non-zero on any finding.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

FORBIDDEN_FILENAMES = {
    ".env",
    "terraform.tfvars",
    "terraform.tfstate",
    "terraform.tfstate.backup",
    "deployment_metadata.json",
    "uv.lock",
}

FORBIDDEN_SUFFIXES = {".pem", ".key", ".p12", ".pfx", ".tfstate", ".db", ".sqlite", ".sqlite3"}

SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private_key_block", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----")),
    ("gcp_api_key", re.compile(r"\bAIza[0-9A-Za-z\-_]{35}\b")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("github_pat", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{36,}\b")),
    ("github_fine_grained_pat", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{22,}\b")),
    ("service_account_json", re.compile(r'"type"\s*:\s*"service_account"')),
    (
        "hardcoded_secret_assignment",
        re.compile(
            r"""(?i)\b(?:api_key|client_secret|private_key|webhook_token|db_password)\s*=\s*["']"""
            r"""(?!your-|example|placeholder|changeme|REDACTED|\$\{|<)[A-Za-z0-9\-_./+=]{16,}["']"""
        ),
    ),
)

SKIP_DIRS = {".git", ".venv", "venv", "__pycache__", ".pytest_cache", ".ruff_cache", ".terraform"}


def _candidate_files() -> list[Path]:
    """Return git-tracked + untracked non-ignored files, falling back to a safe walk."""
    try:
        out = subprocess.check_output(
            ["git", "ls-files", "--cached", "--others", "--exclude-standard"],
            cwd=REPO_ROOT,
            text=True,
            stderr=subprocess.DEVNULL,
        )
        return sorted(REPO_ROOT / line for line in out.splitlines() if line.strip())
    except (subprocess.SubprocessError, FileNotFoundError):
        files: list[Path] = []
        for path in REPO_ROOT.rglob("*"):
            if any(part in SKIP_DIRS for part in path.parts):
                continue
            if path.is_file():
                files.append(path)
        return sorted(files)


def scan_repository() -> list[str]:
    """Return a list of human-readable hygiene violations (empty means clean)."""
    findings: list[str] = []
    for path in _candidate_files():
        if not path.is_file():
            continue
        rel = path.relative_to(REPO_ROOT).as_posix()
        if path.name in FORBIDDEN_FILENAMES:
            findings.append(f"{rel}: forbidden file name '{path.name}'")
            continue
        if path.suffix.lower() in FORBIDDEN_SUFFIXES:
            findings.append(f"{rel}: forbidden file extension '{path.suffix}'")
            continue

        try:
            content = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue

        for lineno, line in enumerate(content.splitlines(), start=1):
            for label, pattern in SECRET_PATTERNS:
                if pattern.search(line):
                    # Allow regex pattern definitions inside this scanner itself.
                    if rel == "scripts/check_hygiene.py" and "re.compile" in line:
                        continue
                    findings.append(f"{rel}:{lineno}: matched {label}")
    return findings


def main() -> None:
    findings = scan_repository()
    if findings:
        print("HYGIENE CHECK FAILED:")
        for item in findings:
            print(f"  - {item}")
        sys.exit(1)
    print("HYGIENE CHECK PASSED: 0 forbidden files or hardcoded secrets detected.")


if __name__ == "__main__":
    main()
