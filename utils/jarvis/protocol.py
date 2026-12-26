"""Messages between the bot and the speech worker, over the worker's stdin/stdout.

Each is a fixed header followed by a payload. The header carries the time it was
queued, on the monotonic clock every process here shares. Messages arrive in
order, so once one stamped T has been read, nothing older is still on its way.

  bot -> worker   AUDIO   48kHz mono PCM one speaker just sent
                  TICK    nothing to send, but time has moved on
                  FORGET  drop everything held for a guild
                  SPEAK   text to say; `user` carries the request number
  worker -> bot   READY   models are loaded
                  HEARD   JSON: what was said after the wake word, and timings
                  SPEECH  48kHz stereo PCM answering a SPEAK (empty if it failed)
                  WOKE    someone just said the wake word
                  MISSED  they did, but nothing was heard after it
                  STATS   JSON: how the last minute of listening went
"""
import struct
import time

HEADER = struct.Struct("<BQQdI")  # kind, guild id, user id, time, payload length

AUDIO, TICK, FORGET, SPEAK, READY, HEARD, SPEECH, STATS, WOKE, MISSED = range(10)


def pack(kind: int, guild: int = 0, user: int = 0, payload: bytes = b"") -> bytes:
    return HEADER.pack(kind, guild, user, time.monotonic(), len(payload)) + payload


def read(stream) -> tuple[int, int, int, bytes, float] | None:
    """The next message, or None once the other side has closed the pipe."""
    header = stream.read(HEADER.size)
    if len(header) < HEADER.size:
        return None
    kind, guild, user, sent, length = HEADER.unpack(header)
    payload = stream.read(length) if length else b""
    return (kind, guild, user, payload, sent) if len(payload) == length else None
