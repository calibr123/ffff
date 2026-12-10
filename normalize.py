"""Rewrites bot/handlers/__init__.py and bot/services/__init__.py from the
files actually present in each package.

A GitHub web upload can drop folder structure, and the Dockerfile rebuilds the
tree from flat files in that case. The old rebuild emptied both ``__init__.py``
files, which broke ``handlers.access.router`` at import time and silently lost
any module the hard-coded list did not name. Generating the re-exports from the
directory means a new handler (like ``mm``) ships without touching the
Dockerfile.
"""

from __future__ import annotations

import sys
from pathlib import Path

PACKAGES = ("handlers", "services")


def write_init(package_dir: Path, package: str) -> list[str]:
    modules = sorted(
        path.stem for path in package_dir.glob("*.py") if path.stem != "__init__"
    )
    if not modules:
        return []

    body = [
        "from __future__ import annotations",
        "",
        f"from bot.{package} import {', '.join(modules)}",
        "",
        "__all__ = [" + ", ".join(f'"{name}"' for name in modules) + "]",
        "",
    ]
    (package_dir / "__init__.py").write_text("\n".join(body), encoding="utf-8")
    return modules


def main(root: Path) -> int:
    bot_dir = root / "bot"
    if not bot_dir.is_dir():
        print(f"no bot/ package under {root}", file=sys.stderr)
        return 1

    for package in PACKAGES:
        package_dir = bot_dir / package
        if not package_dir.is_dir():
            continue
        modules = write_init(package_dir, package)
        print(f"{package}: {', '.join(modules) if modules else 'empty'}")
    return 0


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1] if len(sys.argv) > 1 else "/app")))
