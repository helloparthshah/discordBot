#!/usr/bin/env python3
"""Download the models /jarvis needs into models/, about 215MB.

Safe to run again: anything already there and intact is left alone. Every file
is pinned to a version and checked against its hash.
"""
import hashlib
import sys
import urllib.request
from pathlib import Path

MODELS = Path(__file__).resolve().parent.parent / "models"

WAKE = "https://github.com/dscripka/openWakeWord/releases/download/v0.5.1/"
JARVIS = ("https://raw.githubusercontent.com/fwartner/home-assistant-wakewords-collection/"
          "1c6d6a82947ff1367d8e5e50cc999c00943ccb9c/en/jarvis/")
WHISPER = ("https://huggingface.co/Systran/faster-whisper-base.en/resolve/"
           "3d3d5dee26484f91867d81cb899cfcf72b96be6c/")
VOICE = ("https://huggingface.co/rhasspy/piper-voices/resolve/"
         "6992629d6fdfcf57cbf19cae34e747a532a390f6/en/en_US/joe/medium/")

FILES = [
    ("wake", WAKE, "embedding_model.onnx",
     "70d164290c1d095d1d4ee149bc5e00543250a7316b59f31d056cff7bd3075c1f"),
    ("wake", JARVIS, "jarvis_v1.onnx",
     "32171d04d3e4b6fdb8907412ab060c486a2b0a8bc6cff0703212a812b5dd5056"),
    ("wake", WAKE, "melspectrogram.onnx",
     "ba2b0e0f8b7b875369a2c89cb13360ff53bac436f2895cced9f479fa65eb176f"),
    ("wake", WAKE, "silero_vad.onnx",
     "a35ebf52fd3ce5f1469b2a36158dba761bc47b973ea3382b3186ca15b1f5af28"),
    ("whisper-base.en", WHISPER, "config.json",
     "f3bc3821e9fc76a27bae538e11ae5b677dcdd352b4600429ce7951d398569aeb"),
    ("whisper-base.en", WHISPER, "model.bin",
     "2a166925539a16005f14ff328359f9b9adb9dc4fb631bb3b227526862e93e2ef"),
    ("whisper-base.en", WHISPER, "tokenizer.json",
     "929c5252409436dce1b38a75d1abbcb5e132d170d8e324e4e04ed915fa2d22df"),
    ("whisper-base.en", WHISPER, "vocabulary.txt",
     "ff77588746d3a2595d32ab5b69ffd7b95ce2441ac57533cb66fc3eb575a115cf"),
    ("voice", VOICE, "en_US-joe-medium.onnx",
     "abf4b998e34045cbd00eaf050de2de620f81ded6eb8b85a24b022a1c2b3f08d2"),
    ("voice", VOICE, "en_US-joe-medium.onnx.json",
     "9b91a652090ffa8a49e36569afa9acc8ead2b3a22a950e8e6ca11914f3e85d56"),
]


def digest(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def main() -> int:
    for folder, base, name, expected in FILES:
        target = MODELS / folder / name
        if target.exists() and digest(target) == expected:
            print(f"ok       {folder}/{name}")
            continue
        print(f"fetching {folder}/{name}")
        target.parent.mkdir(parents=True, exist_ok=True)
        partial = target.with_name(name + ".partial")
        urllib.request.urlretrieve(base + name, partial)
        if digest(partial) != expected:
            partial.unlink()
            print(f"{name} isn't the file expected, so it wasn't kept", file=sys.stderr)
            return 1
        partial.replace(target)
    print("Everything is in place.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
