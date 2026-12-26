"""The module map generator (scripts/gen-module-map.py), run against a throwaway repository."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "gen-module-map.py"

MODULE = '''"""Does a thing.

More text.
"""

class Public: ...

class _Private: ...

async def run() -> None: ...

def _helper() -> None:
    def nested() -> None: ...
'''


def test_gen_module_map(tmp_path: Path) -> None:
    # A git hook exports GIT_DIR, which would point git back at the real repository.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, env=env, check=True)
    for folder in ("scripts", "docs", "backend/alembic/versions"):
        (tmp_path / folder).mkdir(parents=True)
    shutil.copy(SCRIPT, tmp_path / "scripts")
    (tmp_path / "backend" / "mod.py").write_text(MODULE)
    (tmp_path / "backend" / "bare.py").write_text("x = 1\n")
    (tmp_path / "backend" / "empty.py").write_text("")
    (tmp_path / "backend" / "alembic" / "versions" / "001.py").write_text("x = 1\n")

    def run(*args: str) -> subprocess.CompletedProcess[str]:
        command = [sys.executable, str(tmp_path / "scripts" / SCRIPT.name), *args]
        return subprocess.run(command, check=False, env=env, capture_output=True, text=True)

    assert run("--check").returncode == 1  # no map yet
    assert run().returncode == 0
    assert run("--check").returncode == 0

    text = (tmp_path / "docs" / "MODULE_MAP.md").read_text()
    assert "## `backend/mod.py`\n\nDoes a thing.\n\nLines: 13. Public: `Public`, `run()`\n" in text
    assert "## `backend/bare.py`\n\n(no module docstring)\n\nLines: 1. Public: none\n" in text
    assert "empty.py" not in text
    assert "001.py" not in text

    (tmp_path / "backend" / "mod.py").write_text(MODULE + "\n")
    stale = run("--check")
    assert stale.returncode == 1
    assert "docs/MODULE_MAP.md is stale" in stale.stderr
    usage_error = 2
    assert run("--chek").returncode == usage_error
