"""The bot's side of the speech worker.

    voice reader thread -> feed() -> queue -> writer thread -> worker process
    worker process -> reader thread -> event loop -> on_heard / speak()

feed() only puts a packet on a queue, so the voice reader thread never waits on
the assistant. If the worker falls behind, packets are dropped, not queued up.
"""
import asyncio
import importlib.util
import itertools
import json
import logging
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path

from utils.jarvis import protocol

_log = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[2]
MODELS = ROOT / "models"
PACKAGES = ("numpy", "onnxruntime", "faster_whisper", "piper_tts")
FILES = ("wake/jarvis_v1.onnx", "wake/melspectrogram.onnx",
         "wake/embedding_model.onnx", "wake/silero_vad.onnx",
         "whisper-base.en/model.bin", "voice/en_US-joe-medium.onnx")

# Packets, each 20ms of one person: 5 seconds of ten people talking at once
MAX_QUEUED = 2500
# While people talk, the worker is told the time this often, and for this long
# afterwards: it's how it knows that someone has stopped.
TICK = 0.05
TICK_FOR = 8.0  # longer than the worker waits for a request to begin
SPEAK_TIMEOUT = 20
MAX_RESTART_DELAY = 300


def missing() -> str | None:
    """What still needs installing before the assistant can run, if anything."""
    packages = [name for name in PACKAGES if importlib.util.find_spec(name) is None]
    if packages:
        return "`pip install -r requirements.txt` (missing " + ", ".join(packages) + ")"
    if any(not (MODELS / name).exists() for name in FILES):
        return "`python tools/fetch_jarvis_models.py`"
    return None


class SpeechWorker:
    """Starts the worker process, keeps it running, and talks to it."""

    def __init__(self, on_heard, on_stats=lambda stats: None,
                 on_wake=lambda guild, user, heard: None):
        self.on_heard = on_heard  # called on the event loop: guild, user, details
        self.on_stats = on_stats
        # guild, user, and whether it's the name (True) or nothing after it (False)
        self.on_wake = on_wake
        self.dropped = 0  # packets that didn't fit in the queue
        self.process: subprocess.Popen | None = None
        self.ready = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._outbox: queue.Queue | None = None
        self._wanted = False
        self._started = 0.0
        self._delay = 5
        self._numbers = itertools.count(1)
        self._speaking: dict[int, asyncio.Future] = {}

    @property
    def wanted(self) -> bool:
        """Whether it's meant to be running, even if it's just crashed."""
        return self._wanted

    def start(self) -> None:
        self._wanted = True
        if self.process is not None:
            return
        self._loop = asyncio.get_running_loop()
        self._started = time.monotonic()
        self.process = subprocess.Popen(
            [sys.executable, "-m", "utils.jarvis.worker", str(MODELS)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, cwd=ROOT,
            # not the bot's environment, which has its token in it
            env={name: os.environ[name] for name in ("PATH", "HOME", "LANG")
                 if name in os.environ})
        self._outbox = queue.Queue(MAX_QUEUED)
        threading.Thread(target=self._write, args=(self.process, self._outbox),
                         daemon=True, name="jarvis-writer").start()
        threading.Thread(target=self._read, args=(self.process,),
                         daemon=True, name="jarvis-reader").start()

    def stop(self) -> None:
        self._wanted = False
        process, self.process = self.process, None
        self.ready = False
        if process is not None:
            self._outbox.put_nowait(None) if not self._outbox.full() else process.terminate()
        self._fail_speaking()

    def feed(self, guild: int, user: int, pcm: bytes) -> None:
        """Any thread. Never blocks."""
        if not self.ready:
            return
        try:
            self._outbox.put_nowait(protocol.pack(protocol.AUDIO, guild, user, pcm))
        except queue.Full:
            self.dropped += 1

    def forget(self, guild: int) -> None:
        if self.ready:
            try:
                self._outbox.put_nowait(protocol.pack(protocol.FORGET, guild))
            except queue.Full:
                pass

    async def speak(self, text: str) -> bytes:
        """48kHz stereo PCM of `text`, or nothing if the worker can't."""
        if not self.ready:
            return b""
        number = next(self._numbers)
        future = self._speaking[number] = self._loop.create_future()
        try:
            self._outbox.put_nowait(
                protocol.pack(protocol.SPEAK, 0, number, text.encode()))
            return await asyncio.wait_for(future, SPEAK_TIMEOUT)
        except (queue.Full, asyncio.TimeoutError):
            _log.warning("The speech worker didn't produce a reply in time")
            return b""
        finally:
            self._speaking.pop(number, None)

    # --- worker threads --------------------------------------------------

    def _write(self, process: subprocess.Popen, outbox: queue.Queue) -> None:
        try:
            tick_until = 0.0
            while True:
                try:
                    ticking = time.monotonic() < tick_until
                    message = outbox.get(timeout=TICK if ticking else None)
                    if message is None:
                        break
                    if message[0] == protocol.AUDIO:
                        tick_until = time.monotonic() + TICK_FOR
                except queue.Empty:
                    message = protocol.pack(protocol.TICK)
                process.stdin.write(message)
                process.stdin.flush()
        except (OSError, ValueError):
            pass  # it died; _read notices and restarts it
        finally:
            try:
                process.stdin.close()  # tells the worker to exit
            except OSError:
                pass

    def _read(self, process: subprocess.Popen) -> None:
        while (message := protocol.read(process.stdout)) is not None:
            self._call(self._receive, process, message)
        process.stdout.close()
        self._call(self._exited, process, process.wait())

    def _call(self, function, *args) -> None:
        try:
            self._loop.call_soon_threadsafe(function, *args)
        except RuntimeError:
            pass  # the bot is shutting down

    # --- back on the event loop ------------------------------------------

    def _receive(self, process, message) -> None:
        if process is not self.process:
            return
        kind, guild, user, payload, _ = message
        if kind == protocol.READY:
            self.ready = True
            _log.info("Speech worker ready after %.1fs", time.monotonic() - self._started)
        elif kind == protocol.HEARD:
            self.on_heard(guild, user, json.loads(payload))
        elif kind in (protocol.WOKE, protocol.MISSED):
            self.on_wake(guild, user, kind == protocol.WOKE)
        elif kind == protocol.STATS:
            dropped, self.dropped = self.dropped, 0
            self.on_stats(json.loads(payload) | {"dropped": dropped * 0.02})
        elif kind == protocol.SPEECH:
            future = self._speaking.get(user)
            if future is not None and not future.done():
                future.set_result(payload)

    def _exited(self, process, code: int) -> None:
        if process is not self.process:
            return  # stopped on purpose
        self.process, self.ready = None, False
        self._outbox.put_nowait(None) if not self._outbox.full() else None
        self._fail_speaking()
        if time.monotonic() - self._started > 600:
            self._delay = 5
        _log.error("Speech worker exited with %s, restarting in %ss", code, self._delay)
        self._loop.call_later(self._delay, lambda: self._wanted and self.start())
        self._delay = min(self._delay * 2, MAX_RESTART_DELAY)

    def _fail_speaking(self) -> None:
        for future in self._speaking.values():
            if not future.done():
                future.set_result(b"")
