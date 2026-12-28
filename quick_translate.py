"""Small offline preview. Only explicit translations are binding for Anki."""

import hashlib
import os
import re
import shutil
import tempfile
import zipfile
from functools import lru_cache
from pathlib import Path

import requests

MODELS = Path(os.getenv("ARGOS_MODELS", "/app/models"))
CHECKSUMS = {
    "en_ru": "591d743ae103752b88ffc38785c50421320f4eff93c8967e0d3d2e14d4e27811",
    "ru_en": "e9ba8bf722d10a4a4c39f74289d5938fd47eac08dbe4ed0afd22d89445a5c3ac",
}


def install(pair):
    name = f"translate-{pair}-1_9"
    dest = MODELS / pair
    with tempfile.TemporaryFile() as tmp:
        digest = hashlib.sha256()
        with requests.get(
            f"https://argos-net.com/v1/{name}.argosmodel", stream=True, timeout=90
        ) as response:
            response.raise_for_status()
            for chunk in response.iter_content(1024 * 1024):
                digest.update(chunk)
                tmp.write(chunk)
        if digest.hexdigest() != CHECKSUMS[pair]:
            raise RuntimeError(f"Unexpected Argos model for {pair}")
        with zipfile.ZipFile(tmp) as archive:
            for file in (
                "model/model.bin",
                "model/shared_vocabulary.json",
                "model/config.json",
                "sentencepiece.model",
                "README.md",
                "metadata.json",
            ):
                path = dest / file
                path.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(f"{name}/{file}") as src, path.open("wb") as out:
                    shutil.copyfileobj(src, out)


@lru_cache(maxsize=1)
def load(pair):
    import ctranslate2
    import sentencepiece

    path = MODELS / pair
    tokenizer = sentencepiece.SentencePieceProcessor(model_file=str(path / "sentencepiece.model"))
    translator = ctranslate2.Translator(
        str(path / "model"), device="cpu", compute_type="int8", intra_threads=1
    )
    return tokenizer, translator


def translate(text):
    pair = "ru_en" if re.search("[а-яё]", text, re.IGNORECASE) else "en_ru"
    tokenizer, translator = load(pair)
    tokens = tokenizer.encode(text, out_type=str)
    result = translator.translate_batch([tokens], beam_size=4, max_decoding_length=128)[0]
    translated = tokenizer.decode(result.hypotheses[0]).strip()
    if " " not in text and "-" not in text:
        translated = re.sub(r"^([a-zA-Z]+)(?:-\1)+$", r"\1", translated)
    return translated


def draft(text):
    parts = re.split(r"\s+[—–-]\s+", text, maxsplit=1)
    if len(parts) == 2 and re.search("[а-яё]", parts[1], re.IGNORECASE):
        return {"Word": parts[0], "Russian": parts[1]}, "Твой перевод"
    if re.search("[а-яё]", text, re.IGNORECASE):
        return {"Word": translate(text), "Russian": text}, "Быстрый перевод"
    return {"Word": text, "Russian": ""}, "Быстрый перевод"


if __name__ == "__main__":
    for direction in CHECKSUMS:
        install(direction)
