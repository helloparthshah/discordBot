"""Streaming wake word and voice activity detection, on 16kHz mono audio.

This runs openWakeWord-compatible ONNX models directly rather than through its
Python package: the package insists on tflite-runtime, which has no build for
Python 3.13, so it can't be listed in requirements.txt. The arithmetic follows
its AudioFeatures class.
"""
from pathlib import Path

import numpy as np
import onnxruntime

SAMPLE_RATE = 16000
FRAME = 1280  # 80ms, the step the wake word model was trained on

# Answers to "Jarvis" and to "Hey Jarvis". openWakeWord's own model is trained
# on "Hey Jarvis" and misses most people who say only the name.
WAKE_MODEL = "jarvis_v1.onnx"

_MEL_CONTEXT = 480     # earlier samples the spectrogram needs to join up
_MEL_WINDOW = 76       # spectrogram rows per embedding
_EMBEDDINGS = 16       # embeddings per wake word decision, about 1.3s
_VAD_STEP = 640


def _session(path: Path) -> onnxruntime.InferenceSession:
    options = onnxruntime.SessionOptions()
    options.intra_op_num_threads = 1
    options.inter_op_num_threads = 1
    return onnxruntime.InferenceSession(str(path), options,
                                        providers=["CPUExecutionProvider"])


class Models:
    """Loaded once and shared: sessions hold no per-speaker state."""

    def __init__(self, directory: Path):
        self.mel = _session(directory / "melspectrogram.onnx")
        self.embedding = _session(directory / "embedding_model.onnx")
        self.wake = _session(directory / WAKE_MODEL)
        self.vad = _session(directory / "silero_vad.onnx")
        self.wake_input = self.wake.get_inputs()[0].name

        # What the feature buffer looks like after silence, so a new speaker
        # doesn't have to talk for 1.3s before the wake word can fire.
        blank = Detector(self, prime=False)
        for _ in range(30):
            blank.score(np.zeros(FRAME, np.int16))
        self.quiet = (blank.samples, blank.rows, blank.embeddings)


class Detector:
    """Wake word score for one speaker, fed 80ms at a time."""

    def __init__(self, models: Models, prime: bool = True):
        self.models = models
        if prime:
            self.reset()
        else:
            self.samples = np.zeros(_MEL_CONTEXT, np.float32)
            self.rows = np.ones((_MEL_WINDOW, 32), np.float32)
            self.embeddings = np.zeros((_EMBEDDINGS, 96), np.float32)

    def reset(self) -> None:
        # score() replaces these arrays and never writes into them, so every
        # speaker can start from the same ones
        self.samples, self.rows, self.embeddings = self.models.quiet

    def score(self, frame: np.ndarray) -> float:
        audio = np.concatenate([self.samples, frame.astype(np.float32)])
        self.samples = audio[-_MEL_CONTEXT:]

        rows = self.models.mel.run(None, {"input": audio[None]})[0]
        rows = rows.reshape(-1, 32) / 10 + 2
        self.rows = np.concatenate([self.rows, rows])[-_MEL_WINDOW:]

        embedding = self.models.embedding.run(
            None, {"input_1": self.rows[None, :, :, None]})[0]
        self.embeddings = np.concatenate(
            [self.embeddings, embedding.reshape(1, 96)])[-_EMBEDDINGS:]

        return float(self.models.wake.run(
            None, {self.models.wake_input: self.embeddings[None]})[0].item())


class ShiftedDetector:
    """The best score from several detectors, each starting its blocks at a
    different point.

    The model's answer can swing from 0 to 1 for the same "Jarvis" depending on
    where the 80ms blocks fall. Each extra position costs as much as the first.
    """

    def __init__(self, models: Models):
        self.models = models
        self.reset()

    def reset(self) -> None:
        self.previous = np.zeros(FRAME, np.int16)
        self.detectors: dict[int, Detector] = {}

    def score(self, frame: np.ndarray, positions: int = 1) -> float:
        audio = np.concatenate([self.previous, frame])
        self.previous = frame
        shifts = range(0, FRAME, FRAME // positions)
        # One that's dropped has a gap in what it heard, so it starts again
        self.detectors = {shift: self.detectors.get(shift) or Detector(self.models)
                          for shift in shifts}
        return max(detector.score(audio[FRAME - shift:2 * FRAME - shift])
                   for shift, detector in self.detectors.items())


class SpeechDetector:
    """Is this 80ms frame speech? Silero VAD, stateful per speaker."""

    def __init__(self, models: Models):
        self.models = models
        self.h = np.zeros((2, 1, 64), np.float32)
        self.c = np.zeros((2, 1, 64), np.float32)

    def probability(self, frame: np.ndarray) -> float:
        best = 0.0
        for start in range(0, len(frame), _VAD_STEP):
            piece = frame[start:start + _VAD_STEP].astype(np.float32) / 32768
            out, self.h, self.c = self.models.vad.run(None, {
                "input": piece[None], "sr": np.array(SAMPLE_RATE, np.int64),
                "h": self.h, "c": self.c})
            best = max(best, float(out.item()))
        return best
