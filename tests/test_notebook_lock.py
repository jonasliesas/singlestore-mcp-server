"""The notebook environment's pins (notebook_constraints.txt) match uv.lock, cover notebook_kernel.PACKAGES, and give
the packages the app itself uses the app's version."""
from __future__ import annotations

import re
import tomllib
from pathlib import Path

from singlestore_mcp import notebook_kernel

ROOT = Path(__file__).resolve().parents[1]
_norm = lambda n: re.sub(r"[-_.]+", "-", n).lower()  # noqa: E731


def _lock() -> dict[str, str]:
    data = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    return {_norm(p["name"]): p["version"] for p in data["package"] if "version" in p}


def _pins() -> dict[str, str]:
    out = {}
    for line in notebook_kernel.CONSTRAINTS.read_text(encoding="utf-8").splitlines():
        if line.strip() and not line.startswith("#"):
            name, _, rest = line.partition("==")
            out[_norm(name)] = rest.split(";")[0].strip()
    return out


def test_the_notebook_group_is_the_package_list():
    group = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["dependency-groups"]["notebook"]
    assert sorted(map(_norm, group)) == sorted(map(_norm, notebook_kernel.PACKAGES))


def test_the_pins_match_uv_lock_and_cover_every_package():
    pins, lock = _pins(), _lock()
    assert {_norm(p) for p in notebook_kernel.PACKAGES} <= set(pins)
    wrong = {n: (v, lock.get(n)) for n, v in pins.items() if lock.get(n) != v}
    assert not wrong, f"run `python scripts/lock_notebook.py` after `uv lock`: {wrong}"


def test_a_package_in_both_environments_has_one_version():
    # uv.lock holds one version per package, so a pin in the notebook file is the app's version when the app has it
    data = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    counts: dict[str, int] = {}
    for p in data["package"]:
        counts[_norm(p["name"])] = counts.get(_norm(p["name"]), 0) + 1
    assert not [n for n in _pins() if counts.get(n, 0) > 1]
