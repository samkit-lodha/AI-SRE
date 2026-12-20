"""The video's narration: each caption, and a line for each card, spoken by Amazon Polly.

Polly is paid by the character, so each spoken line is kept in build/video/voice/, named by its words and
the voice, and asked for again only if its words change. Making the video again costs nothing otherwise.
The lines are laid on one sound track, each starting with its caption, and the video waits for each to
finish (video/record.py, hold).

It signs in as the project's AWS commands do: `aws login --profile ai-sre`."""

import hashlib
import json
import os
import re
import subprocess
import wave
from dataclasses import dataclass
from pathlib import Path

PROFILE = "ai-sre"
REGION = "us-east-1"
ENGINE = "generative"  # Polly's most natural voices
VOICE = "Ruth"
PRICE = 30 / 1_000_000  # US dollars a character, for the generative engine
RATE = 48_000  # samples a second on the sound track: 16-bit, one channel
LEAD = 0.15  # seconds between a caption appearing and its line starting


@dataclass(frozen=True)
class Clip:
    path: Path
    sound: bytes  # 16-bit samples at RATE, one channel

    @property
    def seconds(self) -> float:
        return len(self.sound) / 2 / RATE


NUMBER_STARTS = r"(?<![\d.])"  # not the end of a longer number, such as the 1 of 9.1
UNITS = [
    (NUMBER_STARTS + r"1 min\b", "1 minute"),
    (NUMBER_STARTS + r"(\d+) min\b", r"\1 minutes"),
    (NUMBER_STARTS + r"1 s\b", "1 second"),
    (NUMBER_STARTS + r"(\d+(?:\.\d+)?) s\b", r"\1 seconds"),
]


def spoken(text: str) -> str:
    """A caption as it should be read aloud: the site's short units in full."""
    for pattern, words in UNITS:
        text = re.sub(pattern, words, text)
    return text


def key(text: str) -> str:
    """The name a line is kept under: its words, the voice and the engine, so changing any asks again."""
    return hashlib.sha256(json.dumps([ENGINE, VOICE, spoken(text)]).encode()).hexdigest()[:20]


def client():
    import boto3

    session = boto3.Session(profile_name=os.environ.get("AWS_PROFILE", PROFILE), region_name=REGION)
    return session.client("polly")


def decode(path: Path) -> bytes:
    """A sound file's samples, as the track holds them."""
    import imageio_ffmpeg

    return subprocess.run(
        [imageio_ffmpeg.get_ffmpeg_exe(), "-loglevel", "error", "-i", str(path)]
        + ["-f", "s16le", "-ac", "1", "-ar", str(RATE), "-"],
        capture_output=True,
        check=True,
    ).stdout


def clips(texts: list[str], folder: Path, polly=None, log=print) -> dict[str, Clip]:
    """Each line spoken, from what's kept where it can be, and from Polly where it can't."""
    folder.mkdir(parents=True, exist_ok=True)
    found: dict[str, Clip] = {}
    asked = 0
    for text in dict.fromkeys(texts):
        path = folder / f"{key(text)}.mp3"
        if not path.exists():
            polly = polly or client()
            response = polly.synthesize_speech(
                Engine=ENGINE, VoiceId=VOICE, OutputFormat="mp3", SampleRate="24000", Text=spoken(text)
            )
            path.write_bytes(response["AudioStream"].read())
            asked += len(spoken(text))
        found[text] = Clip(path=path, sound=decode(path))
    if asked:
        log(f"Polly spoke {asked:,} new characters, about ${asked * PRICE:.2f}; any others were kept.")
    return found


def track(lines: list[tuple[float, bytes]], seconds: float, path: Path) -> None:
    """One sound track of `seconds`, silent except for each line at its moment, as a WAV file."""
    samples = bytearray(round(seconds * RATE) * 2)
    for start, sound in lines:
        at = round(start * RATE) * 2
        part = sound[: max(0, len(samples) - at)]
        samples[at : at + len(part)] = part
    with wave.open(str(path), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(RATE)
        out.writeframes(bytes(samples))
