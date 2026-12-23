"""scripts/check-outgoing.sh and the git hooks that call it, run against throwaway repos.

Offending values are assembled at runtime so this file passes the check itself.
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
NOREPLY = "1+octo@users.noreply.github.com"
PERSONAL = "someone@example.com"


def ip(*octets: int) -> str:
    return ".".join(str(octet) for octet in octets)


PRIVATE_IP = ip(10, 11, 12, 13)
IBAN = "DE" + "89" + "1" * 18
IBAN_SPACED = " ".join(["DE" + "89", "1111", "1111", "1111", "1111", "11"])
SESSION_LINK = "https://claude.ai/code/" + "session_abc"


class Repo:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.env.update(
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_CONFIG_SYSTEM=os.devnull,
            GIT_AUTHOR_NAME="octo",
            GIT_AUTHOR_EMAIL=NOREPLY,
            GIT_COMMITTER_NAME="octo",
            GIT_COMMITTER_EMAIL=NOREPLY,
        )
        path.mkdir()
        self.git("init", "-q", "-b", "main")
        for directory in ("scripts", ".githooks"):
            shutil.copytree(ROOT / directory, path / directory)
        self.git("add", ".")
        self.git("commit", "-q", "-m", "base")
        self.base = self.git("rev-parse", "HEAD").stdout.strip()

    def run(self, *cmd: str, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            cmd,
            cwd=self.path,
            env=self.env | env,
            capture_output=True,
            text=True,
            check=False,
        )

    def git(self, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
        result = self.run("git", *args, **env)
        assert result.returncode == 0, result.stderr
        return result

    def commit(
        self,
        content: str = "ok",
        message: str = "change",
        name: str = "file.txt",
        **env: str,
    ) -> None:
        (self.path / name).write_text(content + "\n")
        self.git("add", name)
        self.git("commit", "-q", "-m", message, **env)

    def check(self) -> subprocess.CompletedProcess[str]:
        return self.run("scripts/check-outgoing.sh", f"{self.base}..HEAD")


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    return Repo(tmp_path / "repo")


@pytest.mark.parametrize(
    "content",
    [
        "host 192.168.1.10 and 10.0.0.1 and 192.0.2.7",
        "iban DE00 1111 1111 1111 1111 11 or DE00111111111111111111",
        'version = "' + PRIVATE_IP + '"',
        "nvidia-curand==" + PRIVATE_IP,
        "public address 203.0.113.5, release 110.1.2.3",
        r"text = 'Konto\nDE00 1111 1111 1111 1111 11'",
    ],
)
def test_placeholders_and_version_numbers_pass(repo: Repo, content: str) -> None:
    repo.commit(content, "change\n\nCo-Authored-By: Claude <noreply@anthropic.com>")
    result = repo.check()
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    ("content", "finding"),
    [
        (f"url http://{PRIVATE_IP}:8000", "private IP address"),
        (f"192.168.1.10,{PRIVATE_IP}.", "private IP address"),
        (ip(172, 20, 0, 5), "private IP address"),
        (ip(192, 168, 178, 20), "private IP address"),
        (f"iban={IBAN}", "IBAN"),
        (f"IBAN: {IBAN_SPACED}", "IBAN"),
        ("H=${H:-" + PRIVATE_IP + "}", "private IP address"),
        (r"x = 'host\n" + PRIVATE_IP + "'", "private IP address"),
        (r"x = 'host\t" + PRIVATE_IP + "'", "private IP address"),
        (f"192.168.1.1-{PRIVATE_IP}", "private IP address"),
        (r"x = 'Konto\n" + IBAN + "'", "IBAN"),
        (r"x = 'Konto\t" + IBAN_SPACED + "'", "IBAN"),
    ],
)
def test_bad_added_line_fails_without_printing_the_value(
    repo: Repo, content: str, finding: str
) -> None:
    repo.commit(content)
    result = repo.check()
    assert result.returncode == 1
    assert f"{finding} in added line of file.txt" in result.stderr
    for value in (PRIVATE_IP, IBAN, IBAN_SPACED):
        assert value not in result.stderr


def test_wheel_versions_pass_only_in_uv_lock(repo: Repo) -> None:
    wheel = f'url = "https://example.com/pkg-{PRIVATE_IP}-py3-none-any.whl"'
    repo.commit(wheel, name="uv.lock")
    result = repo.check()
    assert result.returncode == 0, result.stderr

    repo.commit(wheel)
    assert repo.check().returncode == 1


@pytest.mark.parametrize(
    ("tool", "argument", "hook"),
    [
        ("git", "--diff-merges=remerge", False),
        ("git", "--format=%B", False),
        ("git", "diff", True),
        ("git", "var", True),
        ("sed", "-E", False),
        ("grep", "-E", False),
        ("grep", "-i", False),
    ],
)
def test_failing_tool_fails_the_check(
    repo: Repo, tmp_path: Path, tool: str, argument: str, hook: bool
) -> None:
    repo.commit(PRIVATE_IP, SESSION_LINK)
    real = shutil.which(tool)
    shim = tmp_path / "bin" / tool
    shim.parent.mkdir()
    shim.write_text(
        "#!/usr/bin/env bash\n"
        f'for arg in "$@"; do [[ $arg == "{argument}" ]] && exit 128; done\n'
        f'exec "{real}" "$@"\n'
    )
    shim.chmod(0o755)
    message = tmp_path / "message"
    message.write_text("change\n")
    args = ["--commit-msg", str(message)] if hook else [f"{repo.base}..HEAD"]
    path = f"{shim.parent}{os.pathsep}{os.environ['PATH']}"
    result = repo.run("scripts/check-outgoing.sh", *args, PATH=path)
    # Neither "clean" (0) nor "findings" (1): the check itself broke.
    assert result.returncode not in (0, 1), result.stderr


def test_unreadable_commit_message_fails(repo: Repo, tmp_path: Path) -> None:
    result = repo.run(
        "scripts/check-outgoing.sh", "--commit-msg", str(tmp_path / "missing")
    )
    assert result.returncode != 0


@pytest.mark.parametrize(
    ("message", "env", "finding"),
    [
        ("change", {"GIT_AUTHOR_EMAIL": PERSONAL}, "author e-mail"),
        ("change", {"GIT_COMMITTER_EMAIL": PERSONAL}, "committer e-mail"),
        ("change", {"GIT_AUTHOR_EMAIL": "noreply@github.com"}, "author e-mail"),
        (f"change\n\nCo-authored-by: A <{PERSONAL}>", {}, "Co-authored-by"),
        (f"change\n\n{SESSION_LINK}", {}, "session link"),
    ],
)
def test_bad_commit_metadata_fails(
    repo: Repo, message: str, env: dict[str, str], finding: str
) -> None:
    repo.commit(message=message, **env)
    result = repo.check()
    assert result.returncode == 1
    assert finding in result.stderr


def test_github_as_committer_passes(repo: Repo) -> None:
    repo.commit(GIT_COMMITTER_EMAIL="noreply@github.com")
    assert repo.check().returncode == 0


def test_value_removed_by_a_later_commit_still_fails(repo: Repo) -> None:
    repo.commit(PRIVATE_IP)
    repo.commit("removed")
    assert repo.check().returncode == 1


def test_merge_commit_reports_only_its_own_changes(repo: Repo) -> None:
    repo.git("checkout", "-q", "-b", "topic")
    repo.commit()
    repo.git("checkout", "-q", "main")
    (repo.path / "other.txt").write_text(PRIVATE_IP + "\n")
    repo.git("add", "other.txt")
    repo.git("commit", "-q", "-m", "already public")
    repo.base = repo.git("rev-parse", "HEAD").stdout.strip()
    repo.git("checkout", "-q", "topic")
    repo.git("merge", "-q", "--no-commit", "main")
    repo.git("commit", "-q", "-m", "merge")
    assert repo.check().returncode == 0

    (repo.path / "file.txt").write_text(PRIVATE_IP + "\n")
    repo.git("add", "file.txt")
    repo.git("commit", "-q", "--amend", "--no-edit")
    assert repo.check().returncode == 1


def test_invalid_range_fails(repo: Repo) -> None:
    assert repo.run("scripts/check-outgoing.sh", "no-such-ref..HEAD").returncode != 0


@pytest.mark.parametrize(
    ("content", "message", "env"),
    [
        (PRIVATE_IP, "change", {}),
        ("ok", SESSION_LINK, {}),
        ("ok", "change", {"GIT_AUTHOR_EMAIL": PERSONAL}),
    ],
)
def test_commit_msg_hook_rejects(
    repo: Repo, content: str, message: str, env: dict[str, str]
) -> None:
    repo.git("config", "core.hooksPath", ".githooks")
    (repo.path / "file.txt").write_text(content + "\n")
    repo.git("add", "file.txt")
    assert repo.run("git", "commit", "-q", "-m", message, **env).returncode != 0
    assert repo.git("rev-parse", "HEAD").stdout.strip() == repo.base


def test_pre_push_hook(repo: Repo, tmp_path: Path) -> None:
    repo.git("init", "-q", "--bare", str(tmp_path / "remote.git"))
    repo.git("remote", "add", "origin", str(tmp_path / "remote.git"))
    repo.git("config", "core.hooksPath", ".githooks")
    repo.git("push", "-q", "origin", "main")

    repo.git("checkout", "-q", "-b", "topic")
    repo.commit()
    repo.git("push", "-q", "origin", "topic")

    # Bypass commit-msg so that only pre-push can stop it.
    (repo.path / "file.txt").write_text(PRIVATE_IP + "\n")
    repo.git("commit", "-q", "--no-verify", "-am", "bad")
    result = repo.run("git", "push", "origin", "topic")
    assert result.returncode != 0
    assert "private IP address" in result.stderr

    repo.git("push", "-q", "origin", "--delete", "topic")
