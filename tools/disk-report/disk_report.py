#!/usr/bin/env python3
"""disk-report: `df` output as JSON, with a usage threshold.

Python rewrite of the classic Bash one-liner:

    df -hP | awk 'NR>1 && $5+0 >= 85 {print $6, $5}'

Differences that matter in production:
  * uses `df -P -k` (POSIX format, 1K blocks) so numbers are exact and one line per mount,
    even when a device name is long enough to wrap in plain `df -h`;
  * skips pseudo filesystems (tmpfs, overlay, squashfs ...) unless --all is given;
  * prints JSON (or a table) instead of free text, so other tools can consume it;
  * exit code: 0 = all below threshold, 2 = at least one mount at/above it, 1 = df failed.

Standard library only.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections.abc import Callable
from dataclasses import asdict, dataclass

# Read-only images (snap packages are squashfs, mounted via FUSE as "snapfuse") are always 100% full by design.
PSEUDO_FS = {"tmpfs", "devtmpfs", "overlay", "squashfs", "snapfuse", "fuse.snapfuse", "proc", "sysfs", "cgroup",
             "cgroup2", "none", "udev"}


@dataclass
class Mount:
    filesystem: str
    size_kb: int
    used_kb: int
    avail_kb: int
    use_pct: int
    mountpoint: str
    over_threshold: bool = False


def run_df() -> str:
    """Return the raw output of `df -P -k`. Isolated so tests can replace it."""
    return subprocess.run(["df", "-P", "-k"], capture_output=True, text=True, check=True).stdout


def parse_df(text: str) -> list[Mount]:
    """Parse POSIX `df -P -k` output. Mount points may contain spaces, so split at most 5 times."""
    mounts: list[Mount] = []
    for line in text.strip().splitlines()[1:]:  # skip the header
        parts = line.split(None, 5)
        if len(parts) != 6:
            continue  # malformed line: ignore rather than crash
        fs, size, used, avail, pct, mnt = parts
        try:
            mounts.append(Mount(fs, int(size), int(used), int(avail), int(pct.rstrip("%")), mnt))
        except ValueError:
            continue  # "-" values appear for some remote/pseudo mounts
    return mounts


def is_pseudo(m: Mount) -> bool:
    return m.filesystem in PSEUDO_FS or m.size_kb == 0


def evaluate(mounts: list[Mount], threshold: int, include_all: bool = False) -> list[Mount]:
    out = []
    for m in mounts:
        if not include_all and is_pseudo(m):
            continue
        m.over_threshold = m.use_pct >= threshold
        out.append(m)
    return sorted(out, key=lambda m: m.use_pct, reverse=True)


def human(kb: int) -> str:
    size = float(kb)
    for unit in ("K", "M", "G", "T"):
        if size < 1024:
            return f"{size:.0f}{unit}"
        size /= 1024
    return f"{size:.1f}P"


def render_table(mounts: list[Mount]) -> str:
    w = max([len("MOUNT"), *(len(m.mountpoint) for m in mounts)])
    rows = [f"{'MOUNT':<{w}} {'SIZE':>6} {'USED':>6} {'AVAIL':>6} {'USE%':>5}  STATUS"]
    for m in mounts:
        status = "ALERT" if m.over_threshold else "ok"
        rows.append(f"{m.mountpoint:<{w}} {human(m.size_kb):>6} {human(m.used_kb):>6} "
                    f"{human(m.avail_kb):>6} {m.use_pct:>4}%  {status}")
    return "\n".join(rows)


def main(argv: list[str] | None = None, df: Callable[[], str] = run_df) -> int:
    ap = argparse.ArgumentParser(description="Report disk usage per mount as JSON or a table.")
    ap.add_argument("--threshold", type=int, default=85, help="alert at or above this use%% (default 85)")
    ap.add_argument("--json", action="store_true", help="print JSON instead of a table")
    ap.add_argument("--all", action="store_true", help="include tmpfs/overlay and other pseudo filesystems")
    args = ap.parse_args(argv)

    try:
        mounts = evaluate(parse_df(df()), args.threshold, args.all)
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f"disk-report: could not run df: {exc}", file=sys.stderr)
        return 1

    alerts = [m for m in mounts if m.over_threshold]
    if args.json:
        print(json.dumps({"threshold": args.threshold, "alerts": len(alerts),
                          "mounts": [asdict(m) for m in mounts]}, indent=2))
    else:
        print(render_table(mounts))
    return 2 if alerts else 0


if __name__ == "__main__":
    sys.exit(main())
