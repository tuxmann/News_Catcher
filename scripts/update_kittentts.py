#!/usr/bin/env python3
"""Install the latest KittenTTS release into this project's virtualenv.

KittenML/KittenTTS stopped shipping new builds as the ``kittentts`` GitHub
wheel after 0.8.1. Current releases are the ``kittenml`` package on PyPI
(same repository: https://github.com/KittenML/KittenTTS). This script
compares that release with the latest GitHub wheel and installs whichever
version is newer, then rewrites the KittenTTS line in requirements.txt.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import urllib.request
from pathlib import Path

REPO = "KittenML/KittenTTS"
PYPI_PACKAGE = "kittenml"
ROOT = Path(__file__).resolve().parents[1]
VENV_PYTHON = ROOT / ".venv" / "bin" / "python"
REQUIREMENTS = ROOT / "requirements.txt"
VERSION_RE = re.compile(r"(\d+(?:\.\d+)+)")


def _get_json(url: str) -> dict:
    request = urllib.request.Request(url, headers={"User-Agent": "NewsCatcher-update-kittentts"})
    with urllib.request.urlopen(request, timeout=60) as response:
        return json.load(response)


def _version_key(version: str) -> tuple[int, ...]:
    match = VERSION_RE.search(version)
    if not match:
        return (0,)
    return tuple(int(part) for part in match.group(1).split("."))


def _installed_version(python: Path, package: str) -> str | None:
    result = subprocess.run(
        [str(python), "-m", "pip", "show", package],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return None
    for line in result.stdout.splitlines():
        if line.startswith("Version:"):
            return line.split(":", 1)[1].strip()
    return None


def _latest_pypi() -> tuple[str, str]:
    data = _get_json(f"https://pypi.org/pypi/{PYPI_PACKAGE}/json")
    version = data["info"]["version"]
    return version, f"{PYPI_PACKAGE}=={version}"


def _latest_github_wheel() -> tuple[str, str] | None:
    data = _get_json(f"https://api.github.com/repos/{REPO}/releases/latest")
    version = data.get("tag_name") or ""
    for asset in data.get("assets") or []:
        name = asset.get("name") or ""
        url = asset.get("browser_download_url") or ""
        if name.endswith(".whl") and "kittentts" in name and url:
            return version, f"kittentts @ {url}"
    return None


def _rewrite_requirements(requirement: str) -> None:
    text = REQUIREMENTS.read_text(encoding="utf-8")
    lines = text.splitlines(keepends=True)
    replaced = False
    new_lines: list[str] = []
    for line in lines:
        stripped = line.lstrip()
        if stripped.startswith("kittentts") or stripped.startswith("kittenml"):
            newline = "\n" if line.endswith("\n") else ""
            new_lines.append(f"{requirement}{newline}")
            replaced = True
        else:
            new_lines.append(line)
    if not replaced:
        if new_lines and not new_lines[-1].endswith("\n"):
            new_lines[-1] += "\n"
        new_lines.append(f"{requirement}\n")
    REQUIREMENTS.write_text("".join(new_lines), encoding="utf-8")


def main() -> int:
    python = VENV_PYTHON if VENV_PYTHON.is_file() else Path(sys.executable)
    if not python.is_file():
        print(f"No Python interpreter at {python}", file=sys.stderr)
        return 1

    print(f"Using {python}")
    before_wheel = _installed_version(python, "kittentts")
    before_pypi = _installed_version(python, PYPI_PACKAGE)
    print(f"Installed kittentts: {before_wheel or 'not installed'}")
    print(f"Installed {PYPI_PACKAGE}: {before_pypi or 'not installed'}")

    pypi_version, pypi_req = _latest_pypi()
    print(f"Latest PyPI {PYPI_PACKAGE}: {pypi_version}")
    github = _latest_github_wheel()
    if github:
        print(f"Latest GitHub kittentts wheel: {github[0]}")
    else:
        print("Latest GitHub release has no kittentts wheel")

    candidates = [(pypi_version, pypi_req, PYPI_PACKAGE)]
    if github:
        candidates.append((github[0], github[1], "kittentts"))
    version, requirement, package = max(candidates, key=lambda item: _version_key(item[0]))
    print(f"Selecting {package} {version}")
    print(f"Installing {requirement}")

    subprocess.run(
        [str(python), "-m", "pip", "install", "--upgrade", requirement],
        check=True,
    )
    _rewrite_requirements(requirement)

    after = _installed_version(python, package)
    print(f"Updated {package} to {after}")
    print(f"requirements.txt now pins: {requirement}")
    if package == PYPI_PACKAGE:
        print(
            "Import path for this release is `from kittenml import KittenTTS`. "
            "The previous `kittentts` 0.8.1 wheel is left installed."
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
