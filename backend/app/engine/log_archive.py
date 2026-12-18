"""Bounded JSONL archives. Only canonical session UUID filenames are managed."""
import hashlib
import json
import os
import re
import stat
import threading
import time
from pathlib import Path
from uuid import UUID

from app.engine.maintenance import LogPolicy

MIB = 1024**2
ARCHIVE = re.compile(r"([0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12})\.jsonl(?:\.1)?")


def reverse_lines(file, budget: int):
    """Read backwards in 64 KiB blocks, skipping oversized fragments at the boundary."""
    pos = file.seek(0, os.SEEK_END)
    stop = max(0, pos - budget)
    partial = b""
    while pos > stop:
        length = min(pos - stop, 65536)
        pos -= length
        file.seek(pos)
        parts = file.read(length).split(b"\n")
        parts[-1] += partial
        partial = parts[0]
        if len(partial) > 65536:
            partial = b""
        yield from reversed(parts[1:])
    if not pos and partial:
        yield partial


class LogArchive:
    def __init__(self, directory: Path):
        self.directory = directory
        self.lock = threading.Lock()
        self.written = 0

    def paths(self, uid):
        path = self.directory / f"{UUID(str(uid))}.jsonl"
        return path, path.with_suffix(".jsonl.1")

    def append(self, item, policy: LogPolicy):
        data = (json.dumps(item, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
        path, previous = self.paths(item["session_uuid"])
        with self.lock:
            self.directory.mkdir(parents=True, exist_ok=True)
            if self.directory.is_symlink():
                raise ValueError("Unsafe log directory")
            try:
                info = path.lstat()
            except FileNotFoundError:
                info = None
            if info:
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ValueError("Unsafe log file")
                if info.st_size + len(data) > policy.file_mib * MIB:
                    path.replace(previous)
                    self.written = max(self.written, MIB)
            fd = os.open(path, os.O_APPEND | os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "ab") as f:
                f.write(data)
            self.written += len(data)

    def tail(self, uid, limit, source, level):
        items = []
        if self.directory.is_symlink():
            return []
        for path in self.paths(uid):
            try:
                info = path.lstat()
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    continue
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
            except FileNotFoundError:
                continue
            with os.fdopen(fd, "rb") as file:
                for line in reverse_lines(file, 32 * MIB):
                    try:
                        item = json.loads(line)
                    except (ValueError, RecursionError):
                        continue
                    if not isinstance(item, dict):
                        continue
                    if source and item.get("source") != source:
                        continue
                    if level and item.get("level") != level:
                        continue
                    items.append(item)
                    if len(items) >= limit:
                        break
            if len(items) >= limit:
                break
        return items[::-1]

    def inspect(self, policy: LogPolicy, active: set[str], *, apply=False, expected=None):
        """Protect active files. Age first, then oldest inactive files over quota."""
        with self.lock:
            if self.directory.is_symlink():
                raise ValueError("Unsafe log directory")
            entries = []
            if self.directory.is_dir():
                for p in self.directory.iterdir():
                    match = ARCHIVE.fullmatch(p.name)
                    if not match:
                        continue
                    try:
                        info = p.lstat()
                    except FileNotFoundError:
                        continue
                    if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                        entries.append((info.st_mtime_ns, p, info, match[1]))
            total = sum(entry[2].st_size for entry in entries)
            cutoff = time.time() - policy.days * 86400
            freed = protected = 0
            candidates = []
            digest = hashlib.sha256()
            for _, p, info, uid in sorted(entries):
                if uid in active:
                    protected += 1
                    continue
                if not (info.st_mtime < cutoff or total - freed > policy.total_mib * MIB):
                    continue
                candidates.append((p, info))
                digest.update(f"{p.name}:{info.st_ino}:{info.st_mtime_ns}:{info.st_size}".encode())
                freed += info.st_size
            plan = dict(selected=len(candidates), selected_bytes=freed, token=digest.hexdigest())
            if expected is not None and expected != plan:
                raise RuntimeError("Selection changed")
            if apply:
                removed = removed_bytes = 0
                for p, info in candidates:
                    try:
                        current = p.lstat()
                        if (current.st_ino, current.st_mtime_ns, current.st_size, current.st_nlink) != (
                            info.st_ino, info.st_mtime_ns, info.st_size, 1
                        ):
                            continue
                        p.unlink()
                    except FileNotFoundError:
                        continue
                    removed += 1
                    removed_bytes += info.st_size
                plan.update(selected=removed, selected_bytes=removed_bytes)
                self.written = 0
            return dict(files=len(entries), size=total, protected=protected, **plan)
