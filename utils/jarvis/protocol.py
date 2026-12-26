"""Messages between the bot and the speech worker, over the worker's stdin/stdout.

Each is a fixed header followed by a payload:

  bot -> worker   AUDIO   48kHz mono PCM one speaker just sent
                  FORGET  drop everything held for a guild
                  SPEAK   text to say; `user` carries the request number
  worker -> bot   READY   models are loaded
                  HEARD   JSON: what was said after the wake word, and timings
                  SPEECH  48kHz stereo PCM answering a SPEAK (empty if it failed)
"""
import struct

HEADER = struct.Struct("<BQQI")  # kind, guild id, user id, payload length

AUDIO, FORGET, SPEAK, READY, HEARD, SPEECH = range(6)


def pack(kind: int, guild: int = 0, user: int = 0, payload: bytes = b"") -> bytes:
    return HEADER.pack(kind, guild, user, len(payload)) + payload


def read(stream) -> tuple[int, int, int, bytes] | None:
    """The next message, or None once the other side has closed the pipe."""
    header = stream.read(HEADER.size)
    if len(header) < HEADER.size:
        return None
    kind, guild, user, length = HEADER.unpack(header)
    payload = stream.read(length) if length else b""
    return (kind, guild, user, payload) if len(payload) == length else None
