#!/usr/bin/env python3
"""
Check that every npm and Python package version a Dependabot PR introduces was
published at least MIN_AGE_DAYS ago.

Supply-chain attacks often rely on the gap between a malicious publish and the
community spotting it — a short quarantine limits exposure.  This script compares
the lockfiles of the PR branch with the base branch and asks the npm registry and
PyPI when each new version was published.

Fails closed: a version whose publish date cannot be determined is not "fine",
because Dependabot PRs can be merged automatically once this check is green.
"""
import json
import os
import subprocess
import sys
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

MIN_AGE_DAYS = int(os.environ.get("MIN_AGE_DAYS", "3"))
BASE_REF = os.environ.get("GITHUB_BASE_REF", "main")
NPM_LOCK = "frontend/package-lock.json"
UV_LOCK = "uv.lock"
PYPI = "https://pypi.org/simple"

Package = tuple[str, str]  # name, version


def fetch_json(url: str) -> dict:
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as exc:
            if exc.code < 500 and exc.code != 429:
                raise
            if attempt == 2:
                raise
        except (urllib.error.URLError, TimeoutError):
            if attempt == 2:
                raise
        time.sleep(2 * (attempt + 1))
    raise AssertionError("unreachable")


def parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def npm_published(name: str, version: str) -> datetime:
    data = fetch_json(f"https://registry.npmjs.org/{urllib.parse.quote(name, safe='@')}")
    return parse_time(data["time"][version])


def pypi_published(name: str, version: str) -> datetime:
    """Newest file counts: a wheel can be added to an old release later."""
    data = fetch_json(f"https://pypi.org/pypi/{urllib.parse.quote(name)}/{urllib.parse.quote(version)}/json")
    return max(parse_time(f["upload_time_iso_8601"]) for f in data["urls"])


def npm_packages(raw: str) -> tuple[set[Package], list[str]]:
    found: set[Package] = set()
    foreign: list[str] = []
    for key, pkg in json.loads(raw).get("packages", {}).items():
        if "node_modules/" not in key or pkg.get("link"):
            continue
        # Nested copies: node_modules/a/node_modules/@scope/b -> @scope/b.
        # "name" is set when the folder name is an alias for another package.
        name = pkg.get("name") or key.rsplit("node_modules/", 1)[1]
        found.add((name, pkg.get("version", "")))
        resolved = pkg.get("resolved")
        if resolved and not resolved.startswith("https://registry.npmjs.org/"):
            foreign.append(f"{name}@{pkg.get('version')} from {resolved}")
    return found, foreign


def uv_packages(raw: str) -> tuple[set[Package], list[str]]:
    found: set[Package] = set()
    foreign: list[str] = []
    for pkg in tomllib.loads(raw).get("package", []):
        source = pkg.get("source", {})
        if "virtual" in source or "editable" in source:
            continue  # this project itself
        found.add((pkg["name"], pkg["version"]))
        if source.get("registry") != PYPI:
            foreign.append(f"{pkg['name']}=={pkg['version']} from {source}")
    return found, foreign


def check(label: str, lockfile: str, parse, published) -> list[str]:
    base_raw = subprocess.check_output(["git", "show", f"origin/{BASE_REF}:{lockfile}"], text=True)
    with open(lockfile, encoding="utf-8") as fh:
        head_raw = fh.read()
    base, base_foreign = parse(base_raw)
    head, head_foreign = parse(head_raw)

    failures = [f"{entry}: not the official registry" for entry in head_foreign if entry not in base_foreign]
    changed = sorted(head - base)
    print(f"{label}: {len(changed)} new version(s) (min {MIN_AGE_DAYS}d)")
    now = datetime.now(timezone.utc)
    for name, version in changed:
        try:
            age = (now - published(name, version)).days
        except Exception as exc:  # noqa: BLE001 - every failure means "unknown age"
            print(f"  FAIL   {name} {version}  (publish date unknown: {exc!r})")
            failures.append(f"{name} {version}: publish date unknown")
            continue
        ok = age >= MIN_AGE_DAYS
        print(f"  {'OK  ' if ok else 'FAIL'}   {name} {version}  (published {age}d ago)")
        if not ok:
            failures.append(f"{name} {version}: published {age} day(s) ago (minimum: {MIN_AGE_DAYS})")
    print()
    return failures


def main() -> None:
    failures = check("npm", NPM_LOCK, npm_packages, npm_published)
    failures += check("Python", UV_LOCK, uv_packages, pypi_published)
    if failures:
        print("::error::One or more dependencies are too new or could not be verified:")
        for msg in failures:
            print(f"  * {msg}")
        print(f"\nWait until all versions are at least {MIN_AGE_DAYS} days old, then re-run this check.")
        sys.exit(1)
    print("All new versions passed the age check.")


if __name__ == "__main__":
    main()
