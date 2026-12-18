"""Coalesce process output before writing to disk, live buffer or journald."""
import re
from dataclasses import dataclass
from time import monotonic

URL = re.compile(r"""(?i)\b(?:https?|rtmps?|srt)://[^\s'"]+""")
HLS_WRITE = re.compile(
    r"Opening '.*?/(?:segment_\d+\.ts|index\.m3u8)(?:\.tmp)?' for writing$"
)
DTS = re.compile(r"non[- ]?monoton", re.I)
VOLATILE = re.compile(r"0x[\da-f]+|[-+]?\d+(?:\.\d+)?", re.I)


@dataclass
class Window:
    started: float
    sample: str
    repeats: int = 0


class NoiseFilter:
    def __init__(self, clock=monotonic):
        self.clock = clock
        self.windows = {}

    def accept(self, sid, uid, source, level, message, verbose):
        if verbose:
            return True
        if source == "ffmpeg" and level == "info" and HLS_WRITE.search(message):
            return False
        if DTS.search(message):
            kind = "Non-monotonous timestamps"
        elif level in ("error", "warning"):
            kind = VOLATILE.sub("#", message)[:350]
        else:
            return True
        key = (sid, uid, source, level, kind)
        if key in self.windows:
            self.windows[key].repeats += 1
            return False
        if len(self.windows) < 2048:
            self.windows[key] = Window(self.clock(), message[:300])
        return True

    def due(self, force=False):
        now = self.clock()
        for key, window in list(self.windows.items()):
            if force or now - window.started >= 60:
                del self.windows[key]
                if window.repeats:
                    sid, uid, source, level, _ = key
                    yield (sid, uid, source, level,
                           f"Repeated {window.repeats} more times in "
                           f"{now - window.started:.0f}s — {window.sample}")
