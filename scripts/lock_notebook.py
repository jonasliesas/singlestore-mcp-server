"""Write src/singlestore_mcp/notebook_constraints.txt from uv.lock's ``notebook`` group.

Run after changing the notebook group in pyproject.toml (or upgrading packages):

    uv lock
    uv run --no-sync python scripts/lock_notebook.py

The desktop (notebook_kernel._install) and the server image (deploy/Dockerfile) install the notebook environment
with these pins; tests/test_notebook_lock.py checks the file matches uv.lock.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "src" / "singlestore_mcp" / "notebook_constraints.txt"
HEAD = ("# The notebook environment's pinned versions, exported from uv.lock (dependency group 'notebook').\n"
        "# Don't edit: run `uv lock` and `python scripts/lock_notebook.py`.\n")


def main() -> None:
    out = subprocess.run(["uv", "export", "--frozen", "--only-group", "notebook", "--no-hashes", "--no-emit-project",
                          "--no-header", "--no-annotate"], cwd=ROOT, check=True, capture_output=True, text=True).stdout
    lines = [ln for ln in out.splitlines() if ln.strip() and not ln.startswith("#")]
    OUT.write_text(HEAD + "\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    print(f"{OUT.relative_to(ROOT)}: {len(lines)} packages")


if __name__ == "__main__":
    main()
