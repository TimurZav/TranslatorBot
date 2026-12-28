"""Kokoro Web Default (af), US English. Read UTF-8 on stdin, emit one MP3."""

import json
import re
import subprocess
import sys
from pathlib import Path
from imageio_ffmpeg import get_ffmpeg_exe
import numpy as np
import onnxruntime as ort
from kokoro_onnx.tokenizer import Tokenizer

BASE = Path(__file__).with_name("kokoro")


def load():
    vocab = json.loads((BASE / "tokenizer.json").read_text())["model"]["vocab"]
    voice = np.fromfile(BASE / "af.bin", "<f").reshape(-1, 256)
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = 1
    opts.inter_op_num_threads = 1
    session = ort.InferenceSession(
        str(BASE / "model_quantized.onnx"), sess_options=opts, providers=["CPUExecutionProvider"]
    )
    return Tokenizer(vocab=vocab), vocab, voice, session


def render(model, text):
    tokenizer, vocab, voice, session = model
    text = text.strip().replace("’", "'")
    if text[-1] not in ".!?":
        text += "."
    text = re.sub(r"\b(ID|API|CPU|CEO)\b", lambda m: " ".join(m[0]), text)
    ph = tokenizer.phonemize(text, lang="en-us")
    ids = [vocab[x] for x in ph if x in vocab]
    if not 0 < len(ids) <= 510:
        raise ValueError("Invalid phoneme count")
    inputs = dict(
        input_ids=np.array([[0, *ids, 0]], dtype="int64"),
        style=voice[len(ids) : len(ids) + 1],
        speed=np.array([1.0], dtype="float32"),
    )
    x = session.run(None, inputs)[0].ravel()
    nz = np.flatnonzero(abs(x) > 0.003)
    if not len(nz) or not np.isfinite(x).all():
        raise ValueError("Missing or invalid speech")
    clip = x[max(0, nz[0] - 1800) : nz[-1] + 2400]
    return subprocess.check_output(
        [
            get_ffmpeg_exe(),
            "-nostdin",
            "-v",
            "error",
            "-f",
            "f32le",
            "-ar",
            "24000",
            "-ac",
            "1",
            "-i",
            "-",
            "-af",
            "apad=pad_dur=0.15,loudnorm=I=-18:TP=-2",
            "-ar",
            "44100",
            "-b:a",
            "128k",
            "-f",
            "mp3",
            "-",
        ],
        input=clip.astype("<f4").tobytes(),
        timeout=30,
    )


if __name__ == "__main__":
    sys.stdout.buffer.write(render(load(), sys.stdin.read()))
