#!/usr/bin/env python3
"""Independent systemd ExecCondition for both protected update markers.

Install outside either exchangeable source tree only after review.
A clear result is not an update lock or permission to start a writer.
"""

from __future__ import annotations

import argparse
import os
import stat
from pathlib import Path


def marker_present(path: Path) -> bool:
    """Check the marker inode, including broken links and special files."""
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("invalid marker path")
    for parent in path.parents:
        info = parent.lstat()
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != 0
            or info.st_mode & 0o022
        ):
            raise ValueError("unsafe marker parent")
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def evaluate(updater: Path, fence: Path) -> int:
    """Return systemd condition code: clear 0, pending 1, unsafe 255."""
    try:
        first = marker_present(updater)
        second = marker_present(fence)
    except (OSError, ValueError):
        return 255
    return int(first or second)


def main() -> int:
    """Require explicit protected directories; never change markers."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--updater-dir", required=True, type=Path)
    parser.add_argument("--fence-dir", required=True, type=Path)
    args = parser.parse_args()
    if os.geteuid() != 0 or args.updater_dir == args.fence_dir:
        return 255
    result = evaluate(
        args.updater_dir / "pending-update",
        args.fence_dir / ".svt-update-pending",
    )
    print(
        {
            0: "BOOT_GUARD_CLEAR",
            1: "BOOT_GUARD_PENDING",
            255: "BOOT_GUARD_UNSAFE",
        }[result],
        flush=True,
    )
    return result


if __name__ == "__main__":
    raise SystemExit(main())
