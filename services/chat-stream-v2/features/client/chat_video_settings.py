"""Every setting of chat videos, read here and nowhere else."""
from __future__ import annotations

from dataclasses import dataclass
import os
import shutil

from v2_runtime import env_number

PREFIX = "PENTACLE_CHAT_VIDEO_"
SWITCH = "PENTACLE_CHAT_VIDEOS"


@dataclass(frozen=True)
class VideoSettings:
    enabled: bool = False
    #: The largest film taken.
    max_bytes: int = 200_000_000
    #: No new film while its disk would hold less than this.
    free_floor_bytes: int = 25_000_000_000
    #: The front desk is told once when all films together reach this.
    notice_bytes: int = 20_000_000_000
    #: One preparation, all its steps together.
    prepare_seconds: float = 120.0
    ffmpeg: str | None = None
    ffprobe: str | None = None
    requires_desk: bool = False

    @classmethod
    def from_env(cls, env=None) -> "VideoSettings":
        env = os.environ if env is None else env

        def number(name, default, cast=int):
            return env_number(env, name, default, cast, prefix=PREFIX, positive=True)

        def tool(name):
            # `which` also checks an absolute path given by the setting.
            return shutil.which(str(env.get(PREFIX + name.upper()) or name), path=env.get("PATH"))

        ffmpeg, ffprobe = tool("ffmpeg"), tool("ffprobe")
        automatic = SWITCH not in env
        return cls(
            enabled=(bool(ffmpeg and ffprobe) if automatic else
                     str(env[SWITCH]).strip().lower() in {"1", "true", "yes", "on"}),
            requires_desk=automatic,
            max_bytes=number("MAX_BYTES", cls.max_bytes),
            free_floor_bytes=number("FREE_FLOOR_BYTES", cls.free_floor_bytes),
            notice_bytes=number("NOTICE_BYTES", cls.notice_bytes),
            prepare_seconds=number("PREPARE_SECONDS", cls.prepare_seconds, float),
            ffmpeg=ffmpeg, ffprobe=ffprobe,
        )

    @property
    def takes_films(self) -> bool:
        """Whether a new film can be uploaded and sent. Stored films play either way."""
        return self.enabled and bool(self.ffmpeg and self.ffprobe)
