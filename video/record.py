"""Records the replay site's video: `make video`, or `uv run python -m video.record`.

First Amazon Polly speaks the narration, one line for each caption and card (video/voice.py), so the
recording knows how long to wait for each. Then Chrome opens the site from its files and plays the scenes in
video/story.py, as a visitor would, with clicks and the mouse wheel. Chrome's own screencast sends a picture
of the page whenever it changes. The pictures are laid out at 30 frames a second, with a caption band under
the page and cards between the scenes, and encoded as an MP4 with the narration, and a captions file beside
it. Last, a smaller copy is made for the README, under the 10 MB GitHub takes for a video uploaded on its free
plan. With --silent, there is no narration, and no need for AWS.

Nothing is added to the page: no script runs in it and no style is put in it, because the page's content
security policy would refuse either, as it should (docs/release.md, step 3's findings). The recording is
checked for that before anything is written."""

import argparse
import base64
import bisect
import functools
import io
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from video import story, voice

SITE = story.ROOT / "replay"
OUT = story.ROOT / "build" / "video"
NAME = "ai-sre-replay"

WIDTH, HEIGHT = 1920, 1080
BAND = 132  # the caption band under the page
SCALE = 1.5  # the page is drawn at 1.5 times its size, so its text is sharp at 1080p
VIEW = {"width": round(WIDTH / SCALE), "height": round((HEIGHT - BAND) / SCALE)}
FPS = 30
FADE = 0.4  # seconds of crossfade into and out of a card

READ = 17  # characters a second a caption is given: the pace subtitles are usually written for
BREATH = 1.0  # and a moment more
SHORTEST = 3.0
PAUSE = 0.9  # between steps when going through several
SETTLE = 3.0  # the least time what a scene did stays on screen once it's done, before the next
GAP = 0.5  # after a spoken line ends, before the next caption
CARD_GAP = 1.2  # after a card's line ends, before the card goes
EDGE = 48  # how close to the window's edge something may be and still count as in view
CONTROLS = 120  # the player's controls stay at the top as the page scrolls

COLOURS = {  # the site's own (replay/style.css)
    "bg": (246, 246, 243),
    "text": (28, 28, 26),
    "muted": (100, 100, 94),
    "accent": (47, 86, 200),
    "good": (27, 122, 55),
    "band": (28, 28, 26),
    "band_text": (255, 255, 255),
}
SANS = Path("/System/Library/Fonts/SFNS.ttf")
MONO = Path("/System/Library/Fonts/SFNSMono.ttf")

# What the recorder must never call: each one runs code in the page or adds to it.
NEVER = (
    "evaluate(",
    "evaluate_all(",
    "evaluate_handle(",
    "add_script_tag",
    "add_style_tag",
    "add_init_script",
    "expose_function",
    "expose_binding",
    "set_content",
    "dispatch_event",
    "screenshot(",  # Playwright's screenshots add a stylesheet to hide the caret
    "route(",
    "Runtime.evaluate",
    "Runtime.callFunctionOn",
)


def hold(text: str, speech: dict[str, float] | None = None) -> float:
    """How long a caption stays: long enough to read, and to be said, where `speech` has how long each
    line takes to say."""
    said = (speech or {}).get(text)
    return max(SHORTEST, len(text) / READ + BREATH, said + voice.LEAD + GAP if said else 0.0)


# --- Driving the site ------------------------------------------------------------------------------


class Stage:
    """The site in Chrome, and what a visitor does on it. `pace` shortens every wait, for the tests."""

    def __init__(self, page, facts: dict[str, str], pace: float = 1.0):
        self.page = page
        self.facts = facts
        self.pace = pace

    def wait(self, seconds: float) -> None:
        self.page.wait_for_timeout(max(1, seconds * self.pace * 1000))

    def rest(self) -> None:
        """The mouse to the page's empty margin, where the wheel scrolls the page and hovers nothing."""
        self.page.mouse.move(24, VIEW["height"] // 2)

    def glide(self, pixels: float, seconds: float = 0.9) -> None:
        """Scroll by `pixels` with the wheel, in small turns, so the page moves smoothly."""
        turns = 24
        for _ in range(turns):
            self.page.mouse.wheel(0, pixels / turns)
            self.wait(seconds / turns)

    def show(self, locator) -> None:
        """Scroll until `locator` is in view, if it isn't."""
        self.rest()
        box = locator.bounding_box()
        if box["y"] + box["height"] > VIEW["height"] - EDGE:
            self.glide(min(box["y"] - CONTROLS, box["y"] + box["height"] - (VIEW["height"] - EDGE)))
        elif box["y"] < CONTROLS:
            self.glide(box["y"] - CONTROLS)
        self.wait(0.3)

    def next(self) -> None:
        self.page.get_by_role("button", name="Next", exact=True).click()

    def next_until(self, kind: str) -> None:
        for _ in range(30):
            if self.page.locator(f".step--{kind}:not([hidden])").count():
                return
            self.next()
            self.wait(PAUSE)
        raise RuntimeError(f"no step {kind!r}")

    def incident(self, investigation: str, via_list: bool = False) -> None:
        """Open an incident from the list, going back to the list first from the end of a replay."""
        if via_list:
            self.page.locator(".end-links a[href='#/']").click()
            self.wait(1.2)
        card = self.page.locator(f"a.card[href='#/{investigation}']")
        self.show(card)
        self.wait(0.4)
        card.click()

    def open_call(self, call_id: str) -> None:
        """Open a tool call's answer, and scroll the answer to its end."""
        call = self.page.locator(f"#call-{call_id}")
        call.locator("summary").click()
        self.wait(0.5)
        answer = call.locator("pre")
        self.show(answer)
        self.scroll_inside(answer, answer.locator("mark").first)
        self.rest()

    def scroll_inside(self, box, marker, seconds: float = 1.6) -> None:
        """Scroll a box that scrolls on its own to its end, with the mouse over it. `marker`, something in
        the box, shows when it stops moving; if the page itself begins to move, it is moved back."""
        where = box.bounding_box()
        self.page.mouse.move(where["x"] + where["width"] / 2, where["y"] + where["height"] / 2)
        last = None
        for _ in range(80):
            self.page.mouse.wheel(0, 60)
            self.wait(seconds / 24)
            if moved := box.bounding_box()["y"] - where["y"]:
                self.page.mouse.wheel(0, moved)
                return
            if (now := marker.bounding_box()["y"]) == last:
                return
            last = now

    def see_quote(self, call_id: str) -> None:
        self.page.get_by_role("button", name=re.compile(rf"^See it in {call_id},")).first.click()

    def choose(self, choice: str) -> None:
        self.page.click(f"[data-choice={choice}]")


# --- Recording --------------------------------------------------------------------------------------


@dataclass
class Part:
    """A stretch of the video: a card, or the page between two moments, with the captions that began in
    it, each as (when, text)."""

    card: str | None = None
    seconds: float = 0.0
    start: float = 0.0
    end: float = 0.0
    captions: list[tuple[float, str]] = field(default_factory=list)


@dataclass
class Take:
    frames: list[tuple[float, bytes]]  # when Chrome drew it, and the JPEG
    parts: list[Part]


class Watch:
    """What went wrong on the page, and every address it asked for (as tests/test_replay.py watches)."""

    def __init__(self, page):
        self.problems: list[str] = []
        self.requests: list[str] = []
        page.on("console", lambda m: self.problems.append(m.text) if m.type in ("error", "warning") else None)
        page.on("pageerror", lambda error: self.problems.append(str(error)))
        page.on("request", lambda request: self.requests.append(request.url))


def unclean(page, watch: Watch) -> list[str]:
    """Anything showing that the page was changed, ran into trouble or reached beyond its files."""
    found = list(watch.problems)
    found += [f"asked for {url}" for url in watch.requests if not url.startswith(("file://", "data:"))]
    if count := page.locator("style").count():
        found.append(f"{count} <style> element(s) added to the page")
    sheets = page.locator("link[rel=stylesheet]")
    sheets = [sheets.nth(n).get_attribute("href") for n in range(sheets.count())]
    if sheets != ["style.css"]:
        found.append(f"stylesheets {sheets}")
    scripts = page.locator("script")
    scripts = [scripts.nth(n).get_attribute("src") for n in range(scripts.count())]
    if scripts != ["incidents/index.js", "notes.js", "app.js"]:
        found.append(f"scripts {scripts}")
    return found


def record(
    scenes=story.STORY,
    facts: dict[str, str] | None = None,
    pace: float = 1.0,
    site: Path = SITE,
    speech: dict[str, float] | None = None,
) -> Take:
    """Play the scenes on the site in Chrome, and keep every picture of the page. `speech` has how long
    each line of the narration takes to say, so each caption and card waits for its line."""
    from playwright.sync_api import sync_playwright

    facts = story.facts() if facts is None else facts
    frames: list[tuple[float, bytes]] = []
    parts: list[Part] = []
    with sync_playwright() as driver:
        # Chrome's screencast sends pictures at the page's own size, so the whole browser draws at SCALE.
        browser = driver.chromium.launch(
            channel="chrome", headless=True, args=[f"--force-device-scale-factor={SCALE}"]
        )
        try:
            context = browser.new_context(
                viewport=VIEW, device_scale_factor=SCALE, color_scheme="light", reduced_motion="no-preference"
            )
            page = context.new_page()
            page.set_default_timeout(10_000)
            watch = Watch(page)
            cdp = context.new_cdp_session(page)

            def drawn(event: dict) -> None:
                frames.append((event["metadata"]["timestamp"], base64.b64decode(event["data"])))
                cdp.send("Page.screencastFrameAck", {"sessionId": event["sessionId"]})

            cdp.on("Page.screencastFrame", drawn)
            page.goto((site / "index.html").as_uri())
            stage = Stage(page, facts, pace)
            stage.rest()
            cdp.send(
                "Page.startScreencast",
                {"format": "jpeg", "quality": 95, "maxWidth": WIDTH, "maxHeight": HEIGHT - BAND},
            )
            stage.wait(0.5)
            for item in scenes:
                if isinstance(item, story.Card):
                    line = story.fill(item.say, facts) if item.say else None
                    said = (speech or {}).get(line, 0.0)
                    seconds = max(item.seconds, said + voice.LEAD + CARD_GAP if said else 0.0)
                    parts.append(
                        Part(card=item.name, seconds=seconds, captions=[(0.0, line)] if line else [])
                    )
                    continue
                part = Part(start=time.time())
                said = [story.fill(text, facts) for text in item.say]
                if item.during:
                    part.captions.append((time.time(), said[0]))
                    began = time.time()
                    item.do(stage)
                    stage.wait(max(SETTLE, hold(said[0], speech) - (time.time() - began) / pace))
                    said = said[1:]
                elif item.do:
                    item.do(stage)
                for text in said:
                    part.captions.append((time.time(), text))
                    stage.wait(hold(text, speech))
                part.end = time.time()
                parts.append(part)
            cdp.send("Page.stopScreencast")
            problems = unclean(page, watch)
        finally:
            browser.close()
    if problems:
        raise RuntimeError("The page wasn't left as it was: " + "; ".join(problems))
    if not frames:
        raise RuntimeError("Chrome sent no pictures of the page")
    return Take(frames=sorted(frames), parts=parts)


# --- Drawing ----------------------------------------------------------------------------------------


@functools.cache
def font(size: int, weight: int = 400, mono: bool = False) -> ImageFont.FreeTypeFont:
    """The Mac's system font at a weight, or Pillow's own where it isn't installed."""
    path = MONO if mono else SANS
    if not path.exists():
        return ImageFont.load_default(size)
    loaded = ImageFont.truetype(str(path), size)
    try:
        axes = loaded.get_variation_axes()
    except OSError:  # not a variable font
        return loaded
    values = []
    for axis in axes:
        name = axis["name"].decode() if isinstance(axis["name"], bytes) else axis["name"]
        if name == "Weight":
            values.append(weight)
        elif name == "Optical Size":
            values.append(min(max(size, axis["minimum"]), axis["maximum"]))
        else:
            values.append(axis["default"])
    loaded.set_variation_by_axes(values)
    return loaded


def wrap(text: str, face: ImageFont.FreeTypeFont, width: float) -> list[str]:
    lines: list[str] = []
    line = ""
    for word in text.split():
        trial = f"{line} {word}".strip()
        if line and face.getlength(trial) > width:
            lines.append(line)
            line = word
        else:
            line = trial
    return [*lines, line]


CAPTION = {"size": 38, "weight": 500, "width": WIDTH - 200, "lines": 2, "leading": 50}


def caption_lines(text: str) -> list[str]:
    return wrap(text, font(CAPTION["size"], CAPTION["weight"]), CAPTION["width"])


@functools.cache
def band(text: str | None) -> Image.Image:
    """The caption band under the page."""
    image = Image.new("RGB", (WIDTH, BAND), COLOURS["band"])
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, WIDTH, 3), fill=COLOURS["accent"])
    if text:
        lines = caption_lines(text)
        if len(lines) > CAPTION["lines"]:
            raise ValueError(f"caption too long for {CAPTION['lines']} lines: {text}")
        face = font(CAPTION["size"], CAPTION["weight"])
        top = (BAND + 3 - CAPTION["leading"] * len(lines)) / 2
        for n, line in enumerate(lines):
            draw.text(
                (WIDTH / 2, top + n * CAPTION["leading"] + CAPTION["leading"] / 2),
                line,
                font=face,
                fill=COLOURS["band_text"],
                anchor="mm",
            )
    return image


# How each kind of line on a card is drawn: size, weight, colour, space before it, line spacing.
STYLES = {
    "eyebrow": (30, 650, "accent", 0, 1.3),
    "title": (68, 700, "text", 26, 1.18),
    "heading": (56, 700, "text", 22, 1.2),
    "lede": (34, 400, "muted", 34, 1.45),
    "row": (36, 400, "text", 14, 1.3),
    "path": (34, 400, "muted", 18, 1.3),
}
LEFT = 170
COLUMN = 420  # where a row's or path's words begin, after its figure or path


@functools.cache
def card(name: str) -> Image.Image:
    """A card, with its figures filled in, laid out down the middle of the frame."""
    known = story.facts()
    width = WIDTH - 2 * LEFT
    ops = []  # (y, x, text, font, colour)
    y = 0.0
    for kind, template in story.CARDS[name]:
        size, weight, colour, before, spacing = STYLES[kind]
        y += before if ops else 0
        text = story.fill(template, known)
        if kind in ("row", "path"):
            figure, words = text.split("|")
            figure_font = font(size + 6, 700) if kind == "row" else font(size, 500, mono=True)
            first = COLUMN if kind == "row" else 560
            ops.append((y, LEFT, figure, figure_font, "good" if kind == "row" else "accent"))
            for line in wrap(words, font(size, weight), width - first):
                ops.append((y + 4, LEFT + first, line, font(size, weight), colour))
                y += size * spacing
        else:
            for line in wrap(text, font(size, weight), width if kind != "lede" else width - 120):
                ops.append((y, LEFT, line, font(size, weight), colour))
                y += size * spacing
    image = Image.new("RGB", (WIDTH, HEIGHT), COLOURS["bg"])
    draw = ImageDraw.Draw(image)
    top = (HEIGHT - y) / 2
    for line_y, x, text, face, colour in ops:
        draw.text((x, top + line_y), text, font=face, fill=COLOURS[colour])
    return image


# --- Laying out the video ---------------------------------------------------------------------------


def picture_at(times: list[float], moment: float) -> int:
    """The picture on screen at `moment`: the last one drawn by then, or the first if none was yet."""
    return max(0, bisect.bisect_right(times, moment) - 1)


@dataclass
class Shot:
    """One frame of the video: a card, or a picture of the page with a caption."""

    card: str | None = None
    picture: int = 0
    caption: str | None = None


def shots(take: Take) -> list[Shot]:
    """Every frame of the video, in order, at FPS."""
    times = [when for when, _ in take.frames]
    out: list[Shot] = []
    caption = None
    for part in take.parts:
        if part.card:  # a card shows no caption band, but its spoken line goes in the captions file
            line = part.captions[0][1] if part.captions else None
            out += [Shot(card=part.card, caption=line)] * round(part.seconds * FPS)
            caption = None
            continue
        began = [when for when, _ in part.captions]
        for n in range(round((part.end - part.start) * FPS)):
            moment = part.start + n / FPS
            if (index := bisect.bisect_right(began, moment) - 1) >= 0:
                caption = part.captions[index][1]
            out.append(Shot(picture=picture_at(times, moment), caption=caption))
    return out


def subtitles(out: list[Shot]) -> list[tuple[float, float, str]]:
    """The captions as (from, to, text) in the video's own time, cards' spoken lines included."""
    found: list[tuple[float, float, str]] = []
    current, start = None, 0.0
    for n, shot in enumerate([*out, Shot(card="the end")]):
        caption = shot.caption
        if caption != current:
            if current:
                found.append((start, n / FPS, current))
            current, start = caption, n / FPS
    return found


def srt(entries: list[tuple[float, float, str]]) -> str:
    def stamp(seconds: float) -> str:
        millis = round(seconds * 1000)
        hours, millis = divmod(millis, 3_600_000)
        minutes, millis = divmod(millis, 60_000)
        secs, millis = divmod(millis, 1000)
        return f"{hours:02}:{minutes:02}:{secs:02},{millis:03}"

    return "".join(
        f"{n}\n{stamp(start)} --> {stamp(end)}\n{text}\n\n" for n, (start, end, text) in enumerate(entries, 1)
    )


def frame(take: Take, shot: Shot, cache: dict) -> Image.Image:
    if shot.card:
        return card(shot.card)
    key = (shot.picture, shot.caption)
    if cache.get("key") != key:
        image = Image.new("RGB", (WIDTH, HEIGHT), COLOURS["bg"])
        page = Image.open(io.BytesIO(take.frames[shot.picture][1])).convert("RGB")
        if page.size != (WIDTH, HEIGHT - BAND):
            page = page.resize((WIDTH, HEIGHT - BAND), Image.LANCZOS)
        image.paste(page, (0, 0))
        image.paste(band(shot.caption), (0, HEIGHT - BAND))
        cache.update(key=key, image=image)
    return cache["image"]


def encode(take: Take, out: list[Shot], path: Path, sound: Path | None = None) -> None:
    """Write the video as an H.264 MP4, with a crossfade into and out of each card, and `sound`, the
    narration, if there is one."""
    import imageio_ffmpeg

    command = [
        imageio_ffmpeg.get_ffmpeg_exe(),
        *("-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24"),
        *("-s", f"{WIDTH}x{HEIGHT}", "-r", str(FPS), "-i", "-"),
        *(("-i", str(sound), "-map", "0:v", "-map", "1:a", "-c:a", "aac", "-b:a", "160k") if sound else ()),
        *("-c:v", "libx264", "-preset", "slow", "-crf", "18", "-pix_fmt", "yuv420p"),
        *("-movflags", "+faststart", str(path)),
    ]
    fade = round(FADE * FPS)
    cache: dict = {}
    with subprocess.Popen(command, stdin=subprocess.PIPE) as encoder:
        before, last, since = None, None, fade
        for n, shot in enumerate(out):
            if n and shot.card != out[n - 1].card:  # into or out of a card
                before, since = last, 0
            last = frame(take, shot, cache)
            image = Image.blend(before, last, (since + 1) / (fade + 1)) if since < fade else last
            since += 1
            encoder.stdin.write(image.tobytes())
        encoder.stdin.close()
        if encoder.wait():
            raise RuntimeError("ffmpeg couldn't encode the video")


def probe(path: Path) -> dict[str, str]:
    """The video's length, size and codecs, as ffmpeg reads them back from the file."""
    import imageio_ffmpeg

    text = subprocess.run(
        [imageio_ffmpeg.get_ffmpeg_exe(), "-hide_banner", "-i", str(path)], capture_output=True, text=True
    ).stderr
    duration = re.search(r"Duration: (\d+):(\d+):(\d+\.\d+)", text)
    video = re.search(r"Video: (\w+).*?, (\d+)x(\d+)", text)
    audio = re.search(r"Audio: (\w+)", text)
    seconds = int(duration[1]) * 3600 + int(duration[2]) * 60 + float(duration[3])
    return {
        "seconds": f"{seconds:.1f}",
        "codec": video[1],
        "size": f"{video[2]}x{video[3]}",
        "audio": audio[1] if audio else "none",
    }


SMALL = 10_000_000  # bytes: the largest video GitHub takes as an upload on its free plan, for the README
SMALL_WIDTH, SMALL_HEIGHT = 1280, 720
SMALL_SOUND = 64  # kilobits a second for the narration: plenty for one voice
FILL = 0.9  # of the limit the copy aims for, so the file's own overhead can't take it over


def shrink(path: Path, small: Path, limit: int = SMALL) -> None:
    """Write a smaller copy of the video, under `limit` bytes, for the README: 720p, at the one bitrate
    that fills most of the limit. Two passes, so the size comes out near the plan. Builds of the
    encoder differ: Linux's overshoots short videos, by 11% at 4 seconds. So a copy over the limit is
    made once more, both passes, with the picture's rate lowered by as much as the picture overshot
    (the narration's share stays the same), before giving up."""
    import tempfile

    import imageio_ffmpeg

    found = probe(path)
    seconds = float(found["seconds"])
    aim = limit * FILL
    sound = SMALL_SOUND if found["audio"] != "none" else 0
    heard = sound * 1000 / 8 * seconds  # bytes the narration takes, near enough
    picture = int((aim - heard) * 8 / seconds / 1000)  # kilobits a second
    if picture < 50:
        raise ValueError(f"{limit} bytes is too little for {found['seconds']} s of video")
    ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    sound_out = ("-c:a", "aac", "-b:a", f"{sound}k", "-ac", "1") if sound else ("-an",)
    with tempfile.TemporaryDirectory() as work:

        def encode(kilobits: int, *rest: str) -> None:
            subprocess.run(
                [
                    *(ffmpeg, "-y", "-loglevel", "error", "-i", str(path)),
                    *("-vf", f"scale={SMALL_WIDTH}:{SMALL_HEIGHT}:flags=lanczos"),
                    *("-pix_fmt", "yuv420p", "-c:v", "libx264", "-preset", "slow"),
                    *("-b:v", f"{kilobits}k", "-passlogfile", str(Path(work) / "pass"), *rest),
                ],
                check=True,
            )

        for _ in range(2):  # and once more if it overshot; reusing the old first pass adds up to 9%
            encode(picture, "-pass", "1", "-an", "-f", "mp4", os.devnull)
            encode(picture, "-pass", "2", *sound_out, "-movflags", "+faststart", str(small))
            size = small.stat().st_size
            if size <= limit:
                return
            picture = int(picture * (aim - heard) / (size - heard))
    raise RuntimeError(f"{small.name} came out at {size:,} bytes, over {limit:,}")


def main(argv: list[str] | None = None) -> int:
    from botocore.exceptions import BotoCoreError, ClientError

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, default=OUT, help=f"folder to write to (default {OUT})")
    parser.add_argument("--silent", action="store_true", help="no narration, so no need for AWS")
    args = parser.parse_args(argv)
    args.out.mkdir(parents=True, exist_ok=True)
    facts = story.facts()
    spoken: dict[str, voice.Clip] = {}
    if not args.silent:
        print(f"Speaking the narration with Amazon Polly, voice {voice.VOICE}...", flush=True)
        try:
            spoken = voice.clips(
                [story.fill(text, facts) for text in story.spoken_lines()], args.out / "voice"
            )
        except (BotoCoreError, ClientError) as error:
            print(
                f"Polly couldn't speak the narration: {error}\nSign in with `aws login --profile "
                f"{voice.PROFILE}`, or make the video without narration with --silent.",
                file=sys.stderr,
            )
            return 1
    print("Recording the replay site in Chrome...", flush=True)
    take = record(facts=facts, speech={text: clip.seconds for text, clip in spoken.items()})
    out = shots(take)
    entries = subtitles(out)
    video = args.out / f"{NAME}.mp4"
    sound = None
    if spoken:
        sound = args.out / f"{NAME}-narration.wav"
        lines = [(start + voice.LEAD, spoken[text].sound) for start, _, text in entries]
        voice.track(lines, len(out) / FPS, sound)
    print(f"Encoding {len(take.frames)} pictures of the page...", flush=True)
    encode(take, out, video, sound)
    if sound:
        sound.unlink()
    (args.out / f"{NAME}.srt").write_text(srt(entries))
    card("title").save(args.out / f"{NAME}-poster.png")
    print(f"Making a copy under {SMALL / 1_000_000:.0f} MB for the README...", flush=True)
    small = args.out / f"{NAME}-small.mp4"
    shrink(video, small)
    found = probe(video)
    minutes, seconds = divmod(round(float(found["seconds"])), 60)
    print(
        f"Wrote {video}: {minutes} min {seconds} s, {found['size']}, {found['codec']}, "
        f"{'narrated, ' + found['audio'] if spoken else 'no narration'}, {len(entries)} captions; "
        f"the captions also in {NAME}.srt, a poster in {NAME}-poster.png, and the README's copy in "
        f"{small.name}, {small.stat().st_size / 1_000_000:.1f} MB."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
