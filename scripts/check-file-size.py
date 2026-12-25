#!/usr/bin/env python3
"""Fail on Python files over 600 lines and TSX files over 400 lines (D-40).

Legacy files are listed with their exact size in file-size-allowlist.txt, so an entry
follows its file down and the file cannot grow back.
"""

import subprocess
import sys
from pathlib import Path

LIMITS = {".py": 600, ".tsx": 400}
ALLOWLIST = "scripts/file-size-allowlist.txt"


def read_allowlist(root: Path) -> dict[str, int]:
    """Parse ``<lines> <path>`` entries; ``#`` starts a comment line."""
    entries: dict[str, int] = {}
    for line in (root / ALLOWLIST).read_text(encoding="utf-8").splitlines():
        if line.strip() and not line.startswith("#"):
            size, path = line.split(maxsplit=1)
            entries[path] = int(size)
    return entries


def source_sizes(root: Path) -> dict[str, int]:
    """Line count of every checked file git tracks or would add."""
    listed = subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.split("\0")
    return {
        name: len((root / name).read_bytes().splitlines())
        for name in listed
        if Path(name).suffix in LIMITS and (root / name).is_file()
    }


def find_problems(sizes: dict[str, int], allowed: dict[str, int]) -> list[str]:
    problems: list[str] = []
    for path, size in sorted(sizes.items()):
        limit = LIMITS[Path(path).suffix]
        entry = allowed.get(path)
        if entry is None:
            if size > limit:
                problems.append(f"{path}: {size} lines, limit {limit}. Split the file.")
        elif size <= limit:
            problems.append(f"{path}: within the limit of {limit}. Remove its allowlist entry.")
        elif size > entry:
            problems.append(f"{path}: grew from {entry} to {size} lines. Put new code elsewhere.")
        elif size < entry:
            problems.append(f"{path}: shrank to {size} lines. Lower its allowlist entry.")
    problems += [
        f"{path}: listed in the allowlist but not found. Remove the entry."
        for path in sorted(allowed.keys() - sizes.keys())
    ]
    return problems


def main() -> int:
    root = Path(__file__).resolve().parent.parent
    problems = find_problems(source_sizes(root), read_allowlist(root))
    for problem in problems:
        print(problem, file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
