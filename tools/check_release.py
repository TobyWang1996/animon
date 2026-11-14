"""Check a source release or Git index without printing sensitive values.

This is a local heuristic check, not a complete secret or privacy audit.
"""

from __future__ import annotations

import argparse
import ast
import re
import subprocess
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SKIP_DIRS = {".git", ".venv", "venv", "__pycache__", ".pytest_cache", ".mypy_cache"}
PRIVATE_DIRS = {"data", "audio_samples", "logs", "outbox", "backups", "pretrained_models", ".secrets"}
PRIVATE_NAMES = {"credentials.json", "token.json", "id_rsa", "id_ed25519"}
PRIVATE_SUFFIXES = {
    ".jsonl", ".log", ".key", ".pem", ".p12", ".pfx", ".wav", ".mp3",
    ".flac", ".ogg", ".m4a", ".aac", ".webm", ".pt", ".pth", ".onnx",
    ".safetensors", ".zip", ".pyc", ".pyo",
}
PATTERNS = {
    "provider credential": re.compile(
        r"\b(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|"
        r"github_pat_[A-Za-z0-9_]{20,}|(?:AKIA|ASIA)[A-Z0-9]{16}|"
        r"AIza[A-Za-z0-9_-]{30,}|xox[baprs]-[A-Za-z0-9-]{20,})"
    ),
    "private key": re.compile(r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----"),
    "URL with credentials": re.compile(r"https?://[^/\s:@]+:[^/\s@]+@"),
    "JWT-like token": re.compile(r"\beyJ[A-Za-z0-9_-]{12,}\.[A-Za-z0-9_-]{12,}\.[A-Za-z0-9_-]{12,}"),
    "personal absolute path": re.compile(
        r"(?:[A-Za-z]:[\\/](?:Users|Documents and Settings)[\\/][^\s\"']+|"
        r"/(?:home|Users|workspace)/[^\s\"']+)"
    ),
}
SENSITIVE_NAME = re.compile(
    r"api[_-]?key|access[_-]?token|auth[_-]?token|password|client[_-]?secret|secret[_-]?key|credential",
    re.I,
)
ENV_ASSIGNMENT = re.compile(r"^\s*(?:export\s+)?([A-Za-z_]\w*)\s*=\s*(.*?)\s*$")


def placeholder(value: str) -> bool:
    value = value.strip().strip("\"'").lower()
    return not value or value in {"none", "null", "test", "unused", "..."} or value.startswith(
        ("your_", "your-", "replace_", "example_", "placeholder", "<")
    )


def private_path(path: Path) -> bool:
    name = path.name.lower()
    return (
        (name == ".env" or name.startswith(".env.")) and name != ".env.example"
        or name in PRIVATE_NAMES
        or any(part.lower() in PRIVATE_DIRS for part in path.parts[:-1])
        or path.suffix.lower() in PRIVATE_SUFFIXES
        or re.search(r"\.(?:db|sqlite3?)(?:-.*)?$", name) is not None
    )


def inspect_text(path: Path, text: str) -> list[tuple[int, str]]:
    hits = set()
    for label, pattern in PATTERNS.items():
        for match in pattern.finditer(text):
            hits.add((text.count("\n", 0, match.start()) + 1, label))
    if path.suffix == ".py":
        try:
            tree = ast.parse(text)
        except SyntaxError as exc:
            hits.add((exc.lineno or 1, "Python syntax error"))
        else:
            for node in ast.walk(tree):
                if isinstance(node, (ast.Assign, ast.AnnAssign)):
                    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                    name = " ".join(ast.unparse(t) for t in targets)
                    value = node.value
                elif isinstance(node, ast.keyword):
                    name, value = node.arg or "", node.value
                else:
                    continue
                if (SENSITIVE_NAME.search(name) and isinstance(value, ast.Constant)
                        and isinstance(value.value, str) and not placeholder(value.value)):
                    hits.add((node.lineno, "literal credential assignment"))
    if path.name == ".env.example":
        for number, line in enumerate(text.splitlines(), 1):
            match = ENV_ASSIGNMENT.match(line)
            if match and SENSITIVE_NAME.search(match[1]) and not placeholder(match[2]):
                hits.add((number, "nonempty public credential template"))
    return sorted(hits)


def git_output(root: Path, *args: str) -> bytes:
    return subprocess.check_output(["git", "-C", str(root), *args], stderr=subprocess.DEVNULL)


def staged_files(root: Path):
    # Read the staged blob, not a potentially different working-tree version.
    git_output(root, "rev-parse", "--show-toplevel")
    entries = git_output(root, "ls-files", "--stage", "-z")
    for entry in entries.split(b"\0"):
        if not entry:
            continue
        header, raw_name = entry.split(b"\t", 1)
        mode, blob, stage = header.decode("ascii").split()
        name = raw_name.decode("utf-8")
        if stage != "0" or mode not in {"100644", "100755"}:
            yield Path(name), None
        else:
            yield Path(name), git_output(root, "cat-file", "blob", blob)


def directory_files(root: Path):
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root)
        if any(part in SKIP_DIRS for part in relative.parts):
            continue
        if path.is_symlink():
            yield relative, None
        elif path.is_file():
            yield relative, path.read_bytes()


def check(root: Path, staged: bool = False) -> tuple[int, int]:
    checked = failures = 0
    for path, raw in staged_files(root) if staged else directory_files(root):
        checked += 1
        issues = []
        if private_path(path):
            issues.append((0, "private/runtime file in release"))
        if raw is None:
            issues.append((0, "symlink, submodule, or unresolved index entry"))
        else:
            try:
                text = raw.decode("utf-8-sig")
            except UnicodeError:
                issues.append((0, "non-text file requires manual review"))
            else:
                issues.extend(inspect_text(path, text))
        for line, label in issues:
            failures += 1
            print(f"FAIL {path.as_posix()}:{line}: {label}")
    return checked, failures


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--path", type=Path, default=ROOT, help="release directory or repository root")
    parser.add_argument("--staged", action="store_true", help="scan all blobs in the Git index")
    args = parser.parse_args()
    try:
        checked, failures = check(args.path.resolve(), args.staged)
    except (OSError, subprocess.CalledProcessError, UnicodeError):
        print("ERROR: Cannot read candidates. For --staged, use a Git repository with staged files.")
        return 2
    if checked == 0:
        print("ERROR: No candidate files; nothing was checked.")
        return 2
    print(f"Checked {checked} files; {failures} findings. Values are never printed.")
    print("Scope: common patterns, literal assignments and private file names; no Git history or live credential validation.")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
