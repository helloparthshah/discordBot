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
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

from utils.jarvis import protocol
from utils.jarvis.intents import is_command, only_the_name
from utils.jarvis.wake import FRAME, SAMPLE_RATE, Models, ShiftedDetector, SpeechDetector

_log = logging.getLogger("jarvis.worker")

FRAME_SECONDS = FRAME / SAMPLE_RATE
WAKE_THRESHOLD = 0.8
NEAR_MISS = 0.3  # only counted, to show whether the threshold is too strict
SPEECH_THRESHOLD = 0.5

# How long a pause ends the request. Shorter answers sooner but cuts people off
# mid-sentence.
END_SILENCE = 0.7
# After "Jarvis", how long to wait for a request to begin.
START_TIMEOUT = 5.0
# When someone pauses after "Jarvis", the end of the name can pass for a whole
# request. That's only known once it's transcribed, so this much of what they
# say meanwhile is held, and listened to if it was. Only once per "Jarvis", so a
# noisy microphone can't keep it listening to talk that isn't meant for it.
HOLD = 3.0
MAX_REQUEST = 12.0
# The wake word fires up to a quarter of a second after the word ends, by when
# the request may have begun. Start this far back, or "clip that" becomes
# "that". It can catch the end of "Jarvis", which intents.py allows for.
PREROLL_FRAMES = 3
# Said quickly, "Jarvis resume" can be nearly over by then. If that little turns
# out not to be a command, it's tried again from this much further back: a
# little, then far enough to take in the name.
EXTRA_FRAMES = (2, 6)
# While waiting for a request, "Jarvis" again starts afresh. Not once this much
# has been said, as in "skip this one please, Jarvis".
RESTART_FRAMES = 12
# Speech frames needed before a pause counts as the end of a request.
MIN_SPEECH_FRAMES = 2
# With no more speech than this after the detection, it has to be a command. Even
# "pause" is five frames; a "question" this short is the end of "Jarvis" misheard.
SCRAP_FRAMES = 3

# Discord sends nothing while someone is silent. Once packets have been missing
# this long, silence is filled in so that pauses exist in the audio.
GAP = 0.2
# Silence that ends a speaker's session: long enough to flush the wake word
# through the models, after which there's nothing worth keeping.
FORGET_AFTER = 1.6
# If the Pi can't keep up, skip ahead rather than answer ever later.
MAX_BACKLOG = 2 * SAMPLE_RATE

# People listened to at the same time. Each costs roughly a tenth of a core
# while they talk, and the models release the GIL.
LISTENERS = 3
STATS_INTERVAL = 60

TRANSCRIBED = "transcribed"  # from the transcribing thread to the listening one


class Speaker:
    """One person's audio, from raw packets to a finished request.

    Time here is when the bot received the audio, never when this process got
    round to it. Otherwise falling behind looks like the person going quiet, and
    silence gets inserted into the middle of what they're saying.
    """

    def __init__(self, models: Models, now: float, stats: Counter):
        self.stats = stats
        self.peak = 0.0
        self.detector = ShiftedDetector(models)
        self.models = models
        self.resample_state = None
        self.pending = np.empty(0, np.int16)
        self.last_packet = now
        self.filled_until = now
        self.recent: deque = deque(maxlen=PREROLL_FRAMES + EXTRA_FRAMES[-1])
        self.request: list | None = None
        self.vad: SpeechDetector | None = None
        self.speech_frames = 0
        self.speech_after = 0
        self.quiet = 0.0
        # What came after a request that's still being transcribed
        self.held: deque | None = None
        self.retried = False
        self.events: list[int] = []  # WOKE and MISSED, for the bot to be told

    def add(self, pcm: bytes, now: float) -> None:
        converted, self.resample_state = audioop.ratecv(
            pcm, 2, 1, 48000, SAMPLE_RATE, self.resample_state)
        self.pending = np.concatenate([self.pending, np.frombuffer(converted, np.int16)])
        self.last_packet = self.filled_until = now
        if self.request is None and len(self.pending) > MAX_BACKLOG:
            self.stats["skipped"] += len(self.pending) - FRAME
            self.pending = self.pending[-FRAME:]

    def fill_gap(self, now: float) -> None:
        if now - self.last_packet < GAP:
            return
        missing = int((now - self.filled_until) * SAMPLE_RATE)
        if missing > 0:
            self.pending = np.concatenate([self.pending, np.zeros(missing, np.int16)])
            self.filled_until = now

    def finished(self, now: float) -> bool:
        return (self.request is None and self.held is None
                and now - self.last_packet > FORGET_AFTER)

    def position(self) -> float:
        """When the audio about to be looked at was said."""
        return self.filled_until - len(self.pending) / SAMPLE_RATE

    def transcribed(self, nothing_said: bool) -> None:
        held, self.held = self.held, None
        if nothing_said and self.request is None:
            self._begin()
            self.retried = True
            self.pending = np.concatenate([*held, self.pending])

    def close(self) -> None:
        self._near_miss()

    def _near_miss(self) -> None:
        if NEAR_MISS < self.peak <= WAKE_THRESHOLD:
            self.stats["near"] += 1
        self.peak = 0.0

    def step(self, positions: int = 1) -> tuple[np.ndarray, float, list[np.ndarray]] | None:
        """Work through whole frames. Returns a request once one is complete,
        with the time its speaker finished talking and, if it's only a scrap,
        the same from further back."""
        while len(self.pending) >= FRAME:
            frame, self.pending = self.pending[:FRAME], self.pending[FRAME:]
            if self.request is not None and self.speech_frames <= RESTART_FRAMES:
                score = self.detector.score(frame, positions)
                if score > WAKE_THRESHOLD and self.settled:
                    self._end()
                    self._woken(frame)
                    continue
                self.settled = self.settled or score < NEAR_MISS / 2
            if self.request is None:
                if self.held is not None:
                    self.held.append(frame)
                score = self.detector.score(frame, positions)
                self.peak = max(self.peak, score)
                if score > WAKE_THRESHOLD:
                    self._woken(frame)
                    continue
                if score < NEAR_MISS / 2:
                    self._near_miss()
                self.recent.append(frame)
                continue
            self.recent.append(frame)
            done = self._capture(frame)
            if done is not None:
                scrap = self.speech_after <= SCRAP_FRAMES
                return (done, self.position() - self.quiet,
                        [np.concatenate([*self.earlier[-extra:], done])
                         for extra in EXTRA_FRAMES] if scrap else [])
        return None

    def _woken(self, frame: np.ndarray) -> None:
        self.stats["wakes"] += 1
        self.events.append(protocol.WOKE)
        self.retried = False
        self._begin()
        self.settled = False  # the score stays high for a moment
        recent = [*self.recent, frame]
        self.earlier = recent[:-PREROLL_FRAMES]
        for before in recent[-PREROLL_FRAMES:]:
            self._capture(before)
        self.recent.append(frame)
        self.speech_after = 0

    def _begin(self) -> None:
        self.peak = 0.0
        self.settled = True
        self.request = []
        self.earlier: list = []  # what came before it, if that's needed
        self.vad = SpeechDetector(self.models)
        self.speech_frames = self.speech_after = 0
        self.quiet = 0.0

    def _capture(self, frame: np.ndarray) -> np.ndarray | None:
        self.request.append(frame)
        if self.vad.probability(frame) > SPEECH_THRESHOLD:
            self.speech_frames += 1
            self.speech_after += 1
            self.quiet = 0.0
        else:
            self.quiet += FRAME_SECONDS

        length = len(self.request) * FRAME_SECONDS
        started = self.speech_frames >= MIN_SPEECH_FRAMES
        if started and (self.quiet >= END_SILENCE or length >= MAX_REQUEST):
            audio = np.concatenate(self.request)
            self._end()
            if not self.retried:
                self.held = deque(maxlen=int(HOLD / FRAME_SECONDS))
            return audio
        if not started and length >= START_TIMEOUT:
            self.stats["silent"] += 1
            self.events.append(protocol.MISSED)
            self._end()
        return None

    def _end(self) -> None:
        self.request = self.vad = None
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
        self.pool = ThreadPoolExecutor(LISTENERS)
        self.stats: Counter = Counter()
        self.stats_due = 0.0
        self.now = 0.0  # when the newest message was sent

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
                self.inbox.put(message)
        self.inbox.put(None)

    def _listen(self) -> bool:
        """One pass over everyone talking. False when the bot has gone."""
        try:
            message = self.inbox.get()
            while True:
                if message is None:
                    return False
                self._accept(message)
                message = self.inbox.get_nowait()
        except queue.Empty:
            pass

        for speaker in self.speakers.values():
            speaker.fill_gap(self.now)
        ready = [key for key, speaker in self.speakers.items()
                 if len(speaker.pending) >= FRAME]
        # Everyone here has been talking in the last second or two
        positions = 4 if len(self.speakers) <= 2 else 2 if len(self.speakers) <= 4 else 1
        for key, done in zip(ready, self.pool.map(
                lambda key: self.speakers[key].step(positions), ready)):
            if done is not None:
                self.requests.put((key, *done))
        for (guild, user), speaker in self.speakers.items():
            while speaker.events:
                self.send(speaker.events.pop(0), guild, user)
        for key, speaker in list(self.speakers.items()):
            if speaker.finished(self.now):
                speaker.close()
                del self.speakers[key]
        self._report(len(ready))
        return True

    def _report(self, talking: int) -> None:
        self.stats["talking"] = max(self.stats["talking"], talking)
        self.stats["behind"] = max(self.stats["behind"], time.monotonic() - self.now)
        if self.now < self.stats_due:
            return
        if self.stats_due:
            stats = dict(self.stats, skipped=self.stats["skipped"] / SAMPLE_RATE)
            self.send(protocol.STATS, payload=json.dumps(stats).encode())
        self.stats.clear()
        self.stats_due = self.now + STATS_INTERVAL

    def _accept(self, message) -> None:
        if message[0] == TRANSCRIBED:
            _, key, nothing_said = message
            if (speaker := self.speakers.get(key)) and speaker.held is not None:
                speaker.transcribed(nothing_said)
            return
        kind, guild, user, payload, self.now = message
        if kind == protocol.FORGET:
            for key in [key for key in self.speakers if key[0] == guild]:
                del self.speakers[key]
        elif kind == protocol.AUDIO:
            speaker = self.speakers.get((guild, user))
            if speaker is None:
                speaker = self.speakers[guild, user] = Speaker(
                    self.models, self.now, self.stats)
            speaker.add(payload, self.now)

    def _transcribe(self) -> None:
        while True:
            (guild, user), audio, ended, longer = self.requests.get()
            began = time.monotonic()
            try:
                text = self.transcriber(audio)
                for audio_before in longer:
                    if is_command(text):
                        break
                    text = self.transcriber(audio_before)
            except Exception:
                _log.exception("Couldn't transcribe a request")
                self.inbox.put((TRANSCRIBED, (guild, user), False))
                continue
            nothing_said = not is_command(text) if longer else only_the_name(text)
            self.inbox.put((TRANSCRIBED, (guild, user), nothing_said))
            if nothing_said:
                self.stats["scraps"] += 1
                continue
            self.send(protocol.HEARD, guild, user, json.dumps({
                "text": text,
                "ended": ended,
                "length": len(audio) / SAMPLE_RATE,
                "transcribe": time.monotonic() - began,
            }).encode())

    def _speak(self) -> None:
        while True:
            _, guild, number, payload, _ = self.replies.get()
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
