"""Node-local configuration. A single backend process owns this node's FFmpeg jobs."""
import os
import tempfile
from pathlib import Path
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator


class StreamPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    enabled: bool = True
    unlimited: bool = False
    attempts: int = Field(default=15, ge=1, le=1000)
    delay_seconds: int = Field(default=60, ge=5, le=3600)
    reset_seconds: int = Field(default=120, ge=10, le=86400)
    verbose: bool = False

    def allows(self, completed: int) -> bool:
        return self.enabled and (self.unlimited or completed < self.attempts)

    def delay(self, completed: int) -> int:
        return min(5 * 2 ** min(completed, 10), self.delay_seconds)


class LogPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    days: int = Field(default=14, ge=1, le=3650)
    file_mib: int = Field(default=50, ge=1, le=1024)
    total_mib: int = Field(default=1024, ge=2, le=102400)

    @model_validator(mode="after")
    def check_budget(self):
        if self.total_mib < 2 * self.file_mib:
            raise ValueError("Allow space for the current and previous file")
        return self


class Policies(BaseModel):
    model_config = ConfigDict(extra="forbid")
    logs: LogPolicy = Field(default_factory=LogPolicy)
    streams: dict[UUID, StreamPolicy] = Field(default_factory=dict)


class PolicyStore:
    def __init__(self, path: Path):
        self.path = path
        self.current = Policies()
        self.ids: dict[int, UUID] = {}

    def load(self):
        if self.path.exists():
            self.current = Policies.model_validate_json(self.path.read_bytes())

    def for_stream(self, stream_id: int) -> StreamPolicy:
        return self.current.streams.get(self.ids.get(stream_id)) or DEFAULT_STREAM

    def save(self, data: Policies):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=self.path.parent, delete=False) as f:
            try:
                f.write(data.model_dump_json(indent=2).encode())
                f.flush()
                os.fsync(f.fileno())
                os.replace(f.name, self.path)
            finally:
                Path(f.name).unlink(missing_ok=True)
        self.current = data


DEFAULT_STREAM = StreamPolicy()
policies = PolicyStore(Path(__file__).resolve().parents[3] / "var/maintenance.json")
