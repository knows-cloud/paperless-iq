"""The file-size guard (scripts/check-file-size.py), run against a throwaway repository."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "check-file-size.py"


@pytest.mark.parametrize(
    ("files", "allowlist", "expected"),
    [
        ({"a.py": 600, "b.tsx": 400, "c.ts": 900}, "", None),
        ({"a.py": 601}, "", "a.py: 601 lines, limit 600"),
        ({"b.tsx": 401}, "", "b.tsx: 401 lines, limit 400"),
        ({"a.py": 700}, "# legacy\n700 a.py\n", None),
        ({"a.py": 701}, "700 a.py\n", "a.py: grew from 700 to 701"),
        ({"a.py": 650}, "700 a.py\n", "a.py: shrank to 650"),
        ({"a.py": 600}, "700 a.py\n", "a.py: within the limit"),
        ({}, "700 gone.py\n", "gone.py: listed in the allowlist but not found"),
    ],
)
def test_check_file_size(tmp_path: Path, files: dict[str, int], allowlist: str, expected: str | None) -> None:
    # A git hook exports GIT_DIR, which would point git back at the real repository.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, env=env, check=True)
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    shutil.copy(SCRIPT, scripts)
    (scripts / "file-size-allowlist.txt").write_text(allowlist)
    for name, lines in files.items():
        (tmp_path / name).write_text("x\n" * lines)

    command = [sys.executable, str(scripts / SCRIPT.name)]
    result = subprocess.run(command, check=False, env=env, capture_output=True, text=True)

    assert result.returncode == (0 if expected is None else 1), result.stderr
    assert (expected or "") in result.stderr
