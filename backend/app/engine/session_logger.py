from __future__ import annotations

import os
from time import monotonic
from app.engine.noise import DTS, URL, NoiseFilter
from app.engine.log_archive import LogArchive
from app.engine.maintenance import policies
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import UUID

from app.engine.logs import log_buffer


DEFAULT_LOG_DIRECTORY = (
    Path(__file__).resolve().parents[3]
    / "var"
    / "session-logs"
)


class SessionLogger:
    """
    Дублирует сообщения в два хранилища:

    1. StreamLogBuffer:
       быстрые live-логи текущего потока;

    2. JSONL-файл:
       постоянная история конкретной StreamSession.

    Один пользовательский запуск соответствует одному UUID
    сессии. Автоматические перезапуски FFmpeg продолжают
    запись в тот же файл.
    """

    def __init__(
        self,
        directory: str | Path | None = None,
    ) -> None:
        configured_directory = (
            directory
            or os.getenv(
                "CRICKET_SESSION_LOG_DIR"
            )
            or DEFAULT_LOG_DIRECTORY
        )

        self.directory = Path(
            configured_directory
        )

        self.archive = LogArchive(self.directory)
        self.noise = NoiseFilter()
        self._next_error = 0.0

    def _normalize_uuid(
        self,
        session_uuid: UUID | str,
    ) -> str:
        """
        UUID повторно валидируется, чтобы значение нельзя
        было использовать для path traversal.
        """
        return str(
            UUID(str(session_uuid))
        )

    def path_for(
        self,
        session_uuid: UUID | str,
    ) -> Path:
        normalized_uuid = self._normalize_uuid(
            session_uuid
        )

        return (
            self.directory
            / f"{normalized_uuid}.jsonl"
        )

    def _detect_source(
        self,
        message: str,
    ) -> str:
        lowered = message.lower()

        if message.startswith("[streamlink]"):
            return "streamlink"

        if (
            message.startswith("[stderr]")
            or message.startswith("[stdout]")
            or "ffmpeg" in lowered
        ):
            return "ffmpeg"

        if (
            "automatic restart" in lowered
            or "supervisor" in lowered
        ):
            return "supervisor"

        return "engine"

    def _detect_level(
        self,
        message: str,
    ) -> str:
        lowered = message.lower()

        error_markers = (
            "error",
            "failed",
            "unexpectedly",
            "broken pipe",
            "connection reset",
            "connection refused",
            "timed out",
            "server returned 4",
            "server returned 5",
            "unreachable",
            "forbidden",
            "unauthorized",
            "fatal",
            "force killing",
        )

        warning_markers = (
            "warning",
            "reconnect",
            "deprecated",
            "dropping",
            "retry",
            "restart scheduled",
            "stopping",
            "exited",
        )

        if any(
            marker in lowered
            for marker in error_markers
        ):
            return "error"

        if any(
            marker in lowered
            for marker in warning_markers
        ):
            return "warning"

        return "info"

    def process_line(self, sid, uid, source, text):
        # Parse codec metadata in FFmpegProcess before calling this method.
        message = URL.sub("[URL]", text)[:8192]
        level = self._detect_level(message)
        if DTS.search(message) and level != "error":
            level = "warning"
        if not self.noise.accept(sid, uid, source, level, message,
                                 policies.for_stream(sid).verbose):
            return
        prefix = "[stderr]" if source == "ffmpeg" else "[streamlink]"
        self._emit(sid, uid, source, level, f"{prefix} {message}")

    def flush(self, force=False):
        for args in self.noise.due(force):
            self._emit(*args)

    def _emit(self, sid, uid, source, level, message):
        self.add(sid, uid, message, source=source, level=level)
        print(f"[{source}] stream={sid} {message}", flush=True)

    def add(self, stream_id: int, session_uuid: UUID | str, message: str, *,
            source: str | None = None, level: str | None = None) -> dict[str, Any]:
        message = URL.sub("[URL]", message)[:8192]
        log_buffer.add(stream_id, message, level=level,
                       source=source if source in ("ffmpeg", "streamlink") else None)
        item = {
            "time": datetime.now(timezone.utc).isoformat(),
            "stream_id": stream_id,
            "session_uuid": self._normalize_uuid(session_uuid),
            "source": source or self._detect_source(message),
            "level": level or self._detect_level(message),
            "message": message,
        }
        try:
            self.archive.append(item, policies.current.logs)
        except Exception as exc:
            if monotonic() >= self._next_error:
                print(f"[SESSION LOGGER] write failed: {exc}", flush=True)
                self._next_error = monotonic() + 60
        return item

    def get(self, session_uuid: UUID | str, *, limit: int = 100,
            source: str | None = None, level: str | None = None) -> list[dict[str, Any]]:
        return self.archive.tail(session_uuid, max(1, min(int(limit), 5000)), source, level)

    def exists(self, session_uuid: UUID | str) -> bool:
        return any(not p.is_symlink() and p.is_file() for p in self.archive.paths(session_uuid))


session_logger = SessionLogger()
