"""The speech worker: wake word, speech to text and text to speech.

Runs as its own low-priority process (`python -m utils.jarvis.worker`), so none
of this competes with the bot's audio threads for the GIL, and the scheduler
favours the bot when the CPU is short. It exits when the bot closes its stdin.

Audio lives in memory only as long as it's needed: a fraction of a second while
waiting for the wake word, then the request itself until it's transcribed.
Nothing here writes audio or text to disk or to the log.
"""
import audioop
import json
import logging
import os
import queue
import sys
import threading
import time
from collections import deque
from pathlib import Path

import numpy as np

from utils.jarvis import protocol
from utils.jarvis.wake import FRAME, SAMPLE_RATE, Detector, Models, SpeechDetector

_log = logging.getLogger("jarvis.worker")

FRAME_SECONDS = FRAME / SAMPLE_RATE
WAKE_THRESHOLD = 0.7
SPEECH_THRESHOLD = 0.5

# How long a pause ends the request. Shorter answers sooner but cuts people off
# mid-sentence.
END_SILENCE = 0.7
# After "Hey Jarvis", how long to wait for a request to begin.
START_TIMEOUT = 5.0
MAX_REQUEST = 12.0
# The wake word fires within about 100ms of the word ending, so a request run
# straight on from it can begin slightly before the detection.
PREROLL_FRAMES = 1
# Speech frames needed before a pause counts as the end of a request, so the
# tail of "Jarvis" isn't taken for one.
MIN_SPEECH_FRAMES = 2

# Discord sends nothing while someone is silent. Once packets have been missing
# this long, silence is filled in so that pauses exist in the audio.
GAP = 0.15
# Silence that ends a speaker's session: long enough to flush the wake word
# through the models, after which there's nothing worth keeping.
FORGET_AFTER = 1.6
# If the Pi can't keep up, skip ahead rather than answer ever later.
MAX_BACKLOG = 2 * SAMPLE_RATE


class Speaker:
    """One person's audio, from raw packets to a finished request."""

    def __init__(self, models: Models, now: float):
        self.detector = Detector(models)
        self.models = models
        self.resample_state = None
        self.pending = np.empty(0, np.int16)
        self.last_packet = now
        self.filled_until = now
        self.recent: deque = deque(maxlen=PREROLL_FRAMES)
        self.request: list | None = None
        self.vad: SpeechDetector | None = None
        self.speech_frames = 0
        self.quiet = 0.0

    def add(self, pcm: bytes, now: float) -> None:
        converted, self.resample_state = audioop.ratecv(
            pcm, 2, 1, 48000, SAMPLE_RATE, self.resample_state)
        self.pending = np.concatenate([self.pending, np.frombuffer(converted, np.int16)])
        self.last_packet = self.filled_until = now
        if self.request is None and len(self.pending) > MAX_BACKLOG:
            self.pending = self.pending[-FRAME:]

    def fill_gap(self, now: float) -> None:
        if now - self.last_packet < GAP:
            return
        missing = int((now - self.filled_until) * SAMPLE_RATE)
        if missing > 0:
            self.pending = np.concatenate([self.pending, np.zeros(missing, np.int16)])
            self.filled_until = now

    def finished(self, now: float) -> bool:
        return self.request is None and now - self.last_packet > FORGET_AFTER

    def step(self) -> np.ndarray | None:
        """Work through whole frames. Returns a request once one is complete."""
        while len(self.pending) >= FRAME:
            frame, self.pending = self.pending[:FRAME], self.pending[FRAME:]
            if self.request is None:
                if self.detector.score(frame) > WAKE_THRESHOLD:
                    self._begin()
                self.recent.append(frame)
                if self.request is not None:
                    self.request.extend(self.recent)
                continue
            done = self._capture(frame)
            if done is not None:
                return done
        return None

    def _begin(self) -> None:
        self.request = []
        self.vad = SpeechDetector(self.models)
        self.speech_frames = 0
        self.quiet = 0.0

    def _capture(self, frame: np.ndarray) -> np.ndarray | None:
        self.request.append(frame)
        if self.vad.probability(frame) > SPEECH_THRESHOLD:
            self.speech_frames += 1
            self.quiet = 0.0
        else:
            self.quiet += FRAME_SECONDS

        length = len(self.request) * FRAME_SECONDS
        started = self.speech_frames >= MIN_SPEECH_FRAMES
        if started and (self.quiet >= END_SILENCE or length >= MAX_REQUEST):
            audio = np.concatenate(self.request)
            self._end()
            return audio
        if not started and length >= START_TIMEOUT:
            self._end()
        return None

    def _end(self) -> None:
        self.request = self.vad = None
        self.recent.clear()
        self.detector.reset()


class Transcriber:
    """Whisper on a window sized to the request.

    Whisper normally pads everything to 30 seconds, which takes about 1.9s on a
    Pi 5. A 10 second window takes about 0.5s. These two numbers matter for
    one-word requests: with a 6 second window, or speech starting right at the
    beginning, it tends to repeat itself ("skip skip skip") or stop early.
    """

    LEAD_IN = 0.5
    WINDOW = 10.0
    THREADS = 3

    def __init__(self, directory: Path):
        from faster_whisper import WhisperModel
        from faster_whisper.tokenizer import Tokenizer
        self.whisper = WhisperModel(str(directory), device="cpu", compute_type="int8",
                                    cpu_threads=self.THREADS)
        self.tokenizer = Tokenizer(self.whisper.hf_tokenizer, False)

    def __call__(self, audio: np.ndarray) -> str:
        seconds = len(audio) / SAMPLE_RATE
        window = max(self.WINDOW, seconds + 3)
        padded = np.zeros(int(window * SAMPLE_RATE), np.float32)
        start = int(self.LEAD_IN * SAMPLE_RATE)
        padded[start:start + len(audio)] = audio.astype(np.float32) / 32768
        features = self.whisper.feature_extractor(padded, padding=0)
        features = features[:, :features.shape[1] // 2 * 2]  # it halves the length
        result = self.whisper.model.generate(
            self.whisper.encode(features),
            [[self.tokenizer.sot, self.tokenizer.no_timestamps]],
            beam_size=1, suppress_blank=True, return_no_speech_prob=True,
            max_length=int(20 + seconds * 8))[0]  # nobody talks faster than this
        if result.no_speech_prob > 0.8:
            return ""
        return self.tokenizer.decode(result.sequences_ids[0]).strip()


class Voice:
    """Piper, converted to what the bot's mixer plays."""

    def __init__(self, model: Path):
        from piper_tts import PiperVoice
        self.piper = PiperVoice.load(model)

    def __call__(self, text: str) -> bytes:
        gap = np.zeros(int(self.piper.config.sample_rate * 0.15), np.int16)
        pieces = []
        for chunk in self.piper.synthesize(text):  # one per sentence
            pieces += [chunk.audio_int16_array, gap]
        if not pieces:
            return b""
        mono, _ = audioop.ratecv(np.concatenate(pieces).tobytes(), 2, 1,
                                 self.piper.config.sample_rate, 48000, None)
        return audioop.tostereo(mono, 2, 1, 1)


class Worker:
    def __init__(self, models: Path, source, sink):
        self.source, self.sink = source, sink
        self.sink_lock = threading.Lock()
        self.inbox: queue.Queue = queue.Queue()
        self.requests: queue.Queue = queue.Queue()
        self.replies: queue.Queue = queue.Queue()
        self.speakers: dict[tuple[int, int], Speaker] = {}

        self.models = Models(models / "wake")
        self.transcriber = Transcriber(models / "whisper-base.en")
        self.voice = Voice(next((models / "voice").glob("*.onnx")))
        # The first run of each is much slower than the rest; get it over with.
        self.transcriber(np.zeros(SAMPLE_RATE, np.int16))
        self.voice("Ready.")

    def send(self, kind: int, guild: int = 0, user: int = 0, payload: bytes = b"") -> None:
        with self.sink_lock:
            self.sink.write(protocol.pack(kind, guild, user, payload))
            self.sink.flush()

    def run(self) -> None:
        for target in (self._read, self._transcribe, self._speak):
            threading.Thread(target=target, daemon=True).start()
        self.send(protocol.READY)
        while self._listen():
            pass

    def _read(self) -> None:
        while (message := protocol.read(self.source)) is not None:
            if message[0] == protocol.SPEAK:
                self.replies.put(message)
            else:
                self.inbox.put((time.monotonic(), message))
        self.inbox.put(None)

    def _listen(self) -> bool:
        """One pass over everyone talking. False when the bot has gone."""
        try:
            # wake regularly while someone is mid-session, to notice they stopped
            item = self.inbox.get(timeout=0.02 if self.speakers else None)
            while True:
                if item is None:
                    return False
                self._accept(*item)
                item = self.inbox.get_nowait()
        except queue.Empty:
            pass

        for key, speaker in list(self.speakers.items()):
            speaker.fill_gap(time.monotonic())
            request = speaker.step()
            if request is not None:
                backlog = len(speaker.pending) / SAMPLE_RATE
                self.requests.put((key, request, time.monotonic() - END_SILENCE - backlog))
            if speaker.finished(time.monotonic()):
                del self.speakers[key]
        return True

    def _accept(self, now: float, message) -> None:
        kind, guild, user, payload = message
        if kind == protocol.FORGET:
            for key in [key for key in self.speakers if key[0] == guild]:
                del self.speakers[key]
        elif kind == protocol.AUDIO:
            speaker = self.speakers.get((guild, user))
            if speaker is None:
                speaker = self.speakers[guild, user] = Speaker(self.models, now)
            speaker.add(payload, now)

    def _transcribe(self) -> None:
        while True:
            (guild, user), audio, ended = self.requests.get()
            began = time.monotonic()
            try:
                text = self.transcriber(audio)
            except Exception:
                _log.exception("Couldn't transcribe a request")
                continue
            self.send(protocol.HEARD, guild, user, json.dumps({
                "text": text,
                "ended": ended,  # monotonic is shared by every process here
                "transcribe": time.monotonic() - began,
            }).encode())

    def _speak(self) -> None:
        while True:
            _, guild, number, payload = self.replies.get()
            try:
                pcm = self.voice(payload.decode())
            except Exception:
                _log.exception("Couldn't synthesize a reply")
                pcm = b""
            self.send(protocol.SPEECH, guild, number, pcm)


def main() -> None:
    logging.basicConfig(level=logging.WARNING, format="[JARVIS] %(message)s")
    os.nice(10)
    # Keep the real stdout for messages, and send anything a library prints to
    # stderr where it can't corrupt them.
    sink = os.fdopen(os.dup(1), "wb")
    os.dup2(2, 1)
    Worker(Path(sys.argv[1]), sys.stdin.buffer, sink).run()


if __name__ == "__main__":
    main()
