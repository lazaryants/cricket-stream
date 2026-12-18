"""One-off maintenance for v1.0.x. Run via .venv/bin/python - from backend."""
import asyncio
import os
import re
import stat
import sys
import time
from pathlib import Path

from sqlalchemy import text
from app.core.database import engine

NAME = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}\.jsonl")


def clean(directory, apply=False):
    if directory.resolve() != directory:
        raise RuntimeError("Unexpected symlink in archive path")
    cutoff = time.time() - 30 * 86400
    count = size = 0
    fd = os.open(directory, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for name in os.listdir(fd):
            if not NAME.fullmatch(name):
                continue
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode) or info.st_mtime >= cutoff or info.st_nlink != 1:
                continue
            if apply:
                os.unlink(name, dir_fd=fd)
            count += 1
            size += info.st_size
    finally:
        os.close(fd)
    return count, size


async def main():
    if Path.cwd() != Path("/opt/cricket-stream/backend") or os.geteuid() == 0:
        sys.exit("Run as stream from /opt/cricket-stream/backend")
    apply = sys.argv[1:] == ["--apply"]
    engine.echo = False
    async with engine.begin() as conn:
        # Never race a manual start or supervisor transition. Do not wait on a busy DB.
        await conn.execute(text("LOCK TABLE streams, stream_sessions IN SHARE MODE NOWAIT"))
        for table in ("streams", "stream_sessions"):
            busy = await conn.scalar(text(
                f"SELECT EXISTS(SELECT 1 FROM {table} WHERE upper(status::text) "
                "IN ('STARTING','RUNNING','RESTARTING','STOPPING'))"
            ))
            if busy:
                sys.exit("Active streams or sessions found. Nothing removed.")
        n, size = clean(Path.cwd().parent / "var/session-logs", apply)
        print("Deleted" if apply else "Would delete", n, "files,", round(size / 2**30, 2), "GiB")
    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
