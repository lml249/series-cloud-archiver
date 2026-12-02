#!/usr/bin/env python3
"""Fail closed on real-looking private paths, addresses, and credentials."""

from __future__ import annotations

import ast
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable


_REAL_PATH = re.compile(
    r"/volume\d+(?:/|$)|/Users/[A-Za-z0-9._-]+(?:/|$)|"
    r"/mnt/[A-Za-z0-9._-]+(?:/|$)|/downloads/[A-Za-z0-9._-]+(?:/|$)"
)
_PRIVATE_IP = re.compile(
    r"\b(?:10|192\.168|172\.(?:1[6-9]|2[0-9]|3[01]))\.\d{1,3}\.\d{1,3}\b"
)
_SECRET_KEY = (
    r"token|cookie|password|passwd|api[_-]?key|secret|pickcode|"
    r"authorization|access[_-]?key|access[_-]?token|refresh[_-]?token"
)
_SECRET_ASSIGNMENT = re.compile(
    rf"""(?ix)
    (?<![A-Za-z0-9_-])
    ["']?(?:{_SECRET_KEY})["']?
    \s*[:=]\s*
    (?:[furbFURB]*["'])?
    (?P<value>[A-Za-z0-9_./+=:@-]{{16,}})
    """
)
_KNOWN_PREFIX_CREDENTIALS = (
    re.compile(r"(?P<value>gh[pousr]_[A-Za-z0-9_]{20,})"),
    re.compile(r"(?P<value>AKIA[A-Z0-9]{16})"),
    re.compile(r"(?P<value>AIza[A-Za-z0-9_-]{30,})"),
    re.compile(r"(?P<value>sk-(?:proj-)?[A-Za-z0-9_-]{20,})"),
)
_BEARER_CREDENTIAL = re.compile(
    r"(?i)\bBearer\s+(?P<value>[A-Za-z0-9._=+/-]{16,})"
)
_PLACEHOLDER_MARKERS = (
    "example",
    "placeholder",
    "replace-with",
    "replace_me",
    "replace-me",
    "changeme",
    "change-me",
    "dummy",
    "fake",
    "redacted",
    "local-test",
    "test-token",
)
_PLACEHOLDER_PREFIXES = ("secret-", "your-", "sample-")
_REFERENCE_PREFIXES = (
    "args.",
    "config.",
    "environ.",
    "kwargs.",
    "os.",
    "self.",
    "settings.",
)
_EXCLUDED_ROOTS = {
    ".agents",
    ".runtime",
    ".venv",
    "artifacts",
    "backups",
    "data",
    "logs",
    "node_modules",
    "outputs",
    "reports",
    "venv",
}
_EXCLUDED_PARTS = {
    ".git",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    "__pycache__",
}


@dataclass(frozen=True)
class Finding:
    path: Path
    line: int
    kind: str
    message: str

    def render(self) -> str:
        return f"{self.path}:{self.line}: {self.message}"


def _is_placeholder(value: str) -> bool:
    normalized = value.strip("\"'").lower()
    return (
        not normalized
        or normalized.startswith(("$", "<"))
        or normalized.startswith(_PLACEHOLDER_PREFIXES)
        or any(marker in normalized for marker in _PLACEHOLDER_MARKERS)
    )


def _looks_like_secret(value: str) -> bool:
    normalized = value.strip("\"'")
    lowered = normalized.lower()
    if len(normalized) < 16 or _is_placeholder(normalized):
        return False
    if lowered.startswith(("http://", "https://", "/")):
        return False
    if lowered.startswith(_REFERENCE_PREFIXES):
        return False
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]*", normalized) and (
        "_" in normalized or "." in normalized
    ):
        return False
    return True


def _line_findings(path: Path, text: str, *, base_line: int = 1) -> list[Finding]:
    findings: list[Finding] = []
    for offset, line in enumerate(text.splitlines() or [text]):
        line_number = base_line + offset
        if _REAL_PATH.search(line):
            findings.append(Finding(path, line_number, "real_path", "real-looking local path"))
        if _PRIVATE_IP.search(line):
            findings.append(Finding(path, line_number, "private_ip", "private IP address"))
        secret_found = any(
            not _is_placeholder(match.group("value"))
            for pattern in _KNOWN_PREFIX_CREDENTIALS
            for match in pattern.finditer(line)
        )
        if not secret_found:
            secret_found = any(
                _looks_like_secret(match.group("value"))
                for match in _BEARER_CREDENTIAL.finditer(line)
            )
        if not secret_found:
            secret_found = any(
                _looks_like_secret(match.group("value"))
                for match in _SECRET_ASSIGNMENT.finditer(line)
            )
        if secret_found:
            findings.append(Finding(path, line_number, "secret", "high-confidence credential"))
    return findings


def _constant_string(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _constant_string(node.left)
        right = _constant_string(node.right)
        if left is not None and right is not None:
            return left + right
    return None


def _python_constant_findings(path: Path, text: str) -> list[Finding]:
    try:
        tree = ast.parse(text, filename=str(path))
    except SyntaxError:
        return []

    findings: list[Finding] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Constant, ast.BinOp)):
            continue
        value = _constant_string(node)
        if value is None:
            continue
        findings.extend(
            _line_findings(path, value, base_line=getattr(node, "lineno", 1))
        )
    return findings


def scan_text(path: Path, text: str) -> list[Finding]:
    findings = _line_findings(path, text)
    if path.suffix == ".py":
        findings.extend(_python_constant_findings(path, text))
    return list(dict.fromkeys(findings))


def _is_scannable(relative_path: Path) -> bool:
    return (
        bool(relative_path.parts)
        and relative_path.parts[0] not in _EXCLUDED_ROOTS
        and not any(part in _EXCLUDED_PARTS for part in relative_path.parts)
        and not relative_path.name.startswith("._")
    )


def repository_paths(root: Path) -> list[Path]:
    command = ["git", "ls-files", "-co", "--exclude-standard", "-z"]
    try:
        completed = subprocess.run(
            command,
            cwd=root,
            check=True,
            capture_output=True,
        )
    except (FileNotFoundError, subprocess.CalledProcessError):
        candidates = (path for path in root.rglob("*") if path.is_file())
    else:
        candidates = (
            root / item.decode("utf-8")
            for item in completed.stdout.split(b"\0")
            if item
        )
    return sorted(
        path
        for path in candidates
        if path.is_file() and _is_scannable(path.relative_to(root))
    )


def scan_paths(paths: Iterable[Path], *, root: Path) -> list[Finding]:
    findings: list[Finding] = []
    for path in paths:
        try:
            payload = path.read_bytes()
            if b"\0" in payload:
                continue
            text = payload.decode("utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        relative_path = path.relative_to(root)
        findings.extend(scan_text(relative_path, text))
    return findings


def main() -> int:
    root = Path(__file__).resolve().parent.parent
    findings = scan_paths(repository_paths(root), root=root)
    if not findings:
        return 0
    for finding in findings:
        print(finding.render())
    print("Public safety scan failed. Replace private values with approved placeholders.")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
