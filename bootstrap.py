"""Zero-setup dependency bootstrapper for the remote-assistant bot.

Drop-in usage — put these two lines at the very top of ``bot.py``, before any
third-party import::

    import bootstrap
    bootstrap.ensure_requirements()

Then ``python bot.py`` installs anything missing (discord.py, pyautogui,
opencv-python, psutil, pyperclip, ...) and continues on its own.

Run manually:  python bootstrap.py
"""

from __future__ import annotations

import re
import subprocess
import sys
from importlib import metadata
from pathlib import Path

DEFAULT_REQUIREMENTS = Path(__file__).with_name("requirements.txt")

_SPEC_RE = re.compile(
    r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)"
    r"\s*(?:\[[^\]]*\])?"
    r"\s*(?:(==|>=|<=|~=|!=|>|<)\s*([^\s#;]+))?"
)


class Requirement:
    __slots__ = ("name", "op", "version", "raw")

    def __init__(self, name: str, op: str | None, version: str | None, raw: str) -> None:
        self.name = name
        self.op = op
        self.version = version
        self.raw = raw

    def __repr__(self) -> str:  # pragma: no cover - debug helper
        return f"Requirement({self.raw!r})"


def _parse_requirements(path: Path) -> list[Requirement]:
    if not path.is_file():
        print(f"[bootstrap] no {path.name} found, skipping dependency check")
        return []

    parsed: list[Requirement] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if not line or line.startswith("-"):
            continue
        match = _SPEC_RE.match(line)
        if not match:
            continue
        name, op, version = match.groups()
        parsed.append(Requirement(name, op, version, line))
    return parsed


def _version_tuple(value: str) -> tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", value))


def _compare(left: str, op: str, right: str) -> bool:
    lhs, rhs = _version_tuple(left), _version_tuple(right)
    length = max(len(lhs), len(rhs))
    lhs += (0,) * (length - len(lhs))
    rhs += (0,) * (length - len(rhs))
    if op in ("==", "~="):
        return lhs >= rhs if op == "~=" else lhs == rhs
    if op == ">=":
        return lhs >= rhs
    if op == "<=":
        return lhs <= rhs
    if op == ">":
        return lhs > rhs
    if op == "<":
        return lhs < rhs
    if op == "!=":
        return lhs != rhs
    return True


def is_satisfied(req: Requirement) -> bool:
    try:
        installed = metadata.version(req.name)
    except metadata.PackageNotFoundError:
        return False
    except Exception:  # noqa: BLE001 - broken metadata should not hard-fail startup
        return False
    if req.op and req.version:
        return _compare(installed, req.op, req.version)
    return True


def _run_pip(specs: list[str]) -> bool:
    cmd = [sys.executable, "-m", "pip", "install", "--disable-pip-version-check", *specs]
    try:
        return subprocess.run(cmd).returncode == 0
    except FileNotFoundError:
        return _ensure_pip() and subprocess.run(cmd).returncode == 0


def _ensure_pip() -> bool:
    try:
        return subprocess.run([sys.executable, "-m", "ensurepip", "--upgrade"]).returncode == 0
    except FileNotFoundError:
        return False


def ensure_requirements(path: Path | str | None = None, auto_exit: bool = True) -> list[str]:
    """Install every requirement that is missing or too old.

    Returns the list of specs it attempted to install. Raises SystemExit when
    installation still fails and ``auto_exit`` is True.
    """
    req_path = Path(path) if path else DEFAULT_REQUIREMENTS
    requirements = _parse_requirements(req_path)
    missing = [req for req in requirements if not is_satisfied(req)]
    if not missing:
        return []

    specs = [req.raw for req in missing]
    print(f"[bootstrap] installing {len(specs)} missing package(s): {', '.join(specs)}")
    ok = _run_pip(specs)
    if not ok and _ensure_pip():
        ok = _run_pip(specs)

    still_missing = [req.raw for req in requirements if not is_satisfied(req)]
    if still_missing:
        quoted = " ".join(f'"{spec}"' for spec in still_missing)
        message = (
            "[bootstrap] automatic install failed for: " + ", ".join(still_missing) + "\n"
            f'Install manually with:\n    "{sys.executable}" -m pip install {quoted}'
        )
        print(message)
        if auto_exit:
            raise SystemExit(1)
        return specs

    print("[bootstrap] all dependencies ready")
    return specs


if __name__ == "__main__":
    ensure_requirements()
