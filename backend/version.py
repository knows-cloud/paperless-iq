"""The running app version."""

from __future__ import annotations

import importlib.metadata
from pathlib import Path


def _get_app_version() -> str:
    """Read the package version from installed metadata or pyproject.toml fallback."""
    try:
        return importlib.metadata.version("paperless-iq")
    except importlib.metadata.PackageNotFoundError:
        import tomllib
        pyproject = Path(__file__).parent.parent / "pyproject.toml"
        with open(pyproject, "rb") as f:
            return tomllib.load(f)["project"]["version"]
