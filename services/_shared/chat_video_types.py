"""What a chat video may be called and the sentences that refuse one, shared by daemon and CLI.

The daemon reads the file itself; a name or a claimed size only refuses early.
"""
from __future__ import annotations

import re

from .chat_attachment_types import AttachmentError, clean_filename

VIDEO_ID = re.compile(r"vid-[0-9a-f]{32}")
VIDEO_MEDIA_TYPE = "video/mp4"
VIDEO_EXTENSIONS = (".mp4", ".mov")
#: Decoded bytes in one piece, either way.
PIECE_MAX_BYTES = 1024 * 1024
#: Receiver bound includes the maximum index growth after upload.
PREPARED_MAX_BYTES = 200_000_000 + 4 * 1024 * 1024
#: What every client draws. A film beyond it would show as an unsupported attachment.
SIDE_MAX = 16_384
LENGTH_MAX_MS = 24 * 3600 * 1000

NOT_PLAYABLE = "This video cannot be played in chat. Send it as MP4."
NO_ROOM = "There is no room for a video right now."
INTERRUPTED = "The upload was interrupted. Try again."
AWAY = "Not available right now"
GONE = "No longer stored"
OTHER_CHAT = "A video cannot be sent to this chat."
BUSY = "Two videos are already being uploaded. Try again when one is done."
SWITCHED_OFF = "Videos are switched off."


def too_big(size: int, limit: int) -> str:
    # The size rounds up, so a film just over the limit never reads as the limit itself.
    return (f"This video is {-(-size // 1_000_000)} MB. "
            f"A video can be up to {limit // 1_000_000} MB.")


def is_video_id(value: object) -> bool:
    return isinstance(value, str) and VIDEO_ID.fullmatch(value) is not None


def is_video_name(value: object) -> bool:
    return isinstance(value, str) and value.lower().endswith(VIDEO_EXTENSIONS)


def video_filename(value: object) -> str:
    """The name a chat shows. The stored film is always an MP4, so a MOV takes that ending."""
    name = clean_filename(value)
    if not is_video_name(name):
        raise AttachmentError("unsupported_type")
    return name[:-len(".mp4")] + ".mp4"
