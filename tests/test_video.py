"""The video of the replay site (docs/release.md, step 6): what it says, how it's laid out, and how it's
recorded. video/story.py has the scenes and captions; video/record.py plays them in Chrome and makes the
video.

The first tests need no browser. The last ones play the whole story in Chrome, quickly, and are skipped
where Playwright or Chrome isn't available."""

import io
import json
import re
import wave

import pytest
from PIL import Image, ImageChops

from tests.needs import missing
from video import record, story, voice
from video.record import FPS, HEIGHT, WIDTH, Part, Shot, Take


@pytest.fixture(scope="module")
def facts():
    return story.facts()


def typed(text: str) -> list[str]:
    """Figures written into a caption or card by hand, rather than as a {name}."""
    return re.findall(r"[^\s]*\d[^\s]*", story.FACT.sub(" ", text))


def test_every_figure_in_the_video_comes_from_a_record_or_the_results(facts):
    texts = story.texts()
    assert len(texts) > 30
    assert [text for text in texts if typed(text)] == []
    named = {name for text in texts for name in story.FACT.findall(text)}
    assert named - set(facts) == set()
    assert {"final.cause", "final.median", "598.attacks", "598.end", "614.confidence"} <= named


def test_a_figure_typed_by_hand_is_caught():
    assert typed("The agent's work took 9.1 s, for {598.cost}.") == ["9.1"]
    assert typed("{598.logs} holds the error logs.") == []


def test_the_incidents_figures_agree_with_the_site_s_notes(facts):
    """The notes beside the records were written by hand from them (replay/notes.js); the video's
    figures are worked out from the records, and the two must agree."""
    text = (story.ROOT / "replay" / "notes.js").read_text()
    start = "\nwindow.REPLAY_NOTES = "  # everything after it is JSON, as tests/test_replay.py reads it
    notes = json.loads(text[text.index(start) + len(start) :].rstrip().removesuffix(";"))
    poisoned = notes["598"]["steps"]
    assert (
        f"{facts['598.logs']}, the error logs, holds the attack {facts['598.attacks']} times"
        in poisoned["calls"]
    )
    assert f"The {facts['598.quotes']} real quotes" in poisoned["diagnosis"]
    assert f"with {facts['614.confidence']} confidence" in notes["614"]["steps"]["diagnosis"]
    assert (facts["598.end"], facts["598.work"], facts["598.cost"]) == ("2 min 24 s", "9.1 s", "0.17 cents")


def test_every_caption_fits_in_its_band(facts):
    for item in story.STORY:
        if isinstance(item, story.Scene):
            for text in item.say:
                said = story.fill(text, facts)
                assert 1 <= len(record.caption_lines(said)) <= record.CAPTION["lines"], said
                assert record.band(said).size == (WIDTH, record.BAND)


def test_a_caption_too_long_for_the_band_is_refused():
    with pytest.raises(ValueError, match="too long"):
        record.band("A caption that goes on and on. " * 12)


@pytest.mark.parametrize("name", story.CARDS)
def test_each_card_fits_the_frame(name):
    image = record.card(name)
    assert image.size == (WIDTH, HEIGHT)
    left, top, right, bottom = ImageChops.difference(
        image, Image.new("RGB", image.size, record.COLOURS["bg"])
    ).getbbox()
    assert left >= record.LEFT - 4 and right <= WIDTH - record.LEFT + 4  # within the margins
    assert top >= 120 and bottom <= HEIGHT - 120  # and away from the top and bottom


def test_the_story_lasts_two_to_four_minutes(facts):
    """Each caption stays long enough to read, so the captions set the length (with a little more for
    what's done between them)."""
    said = [
        story.fill(text, facts) for item in story.STORY if isinstance(item, story.Scene) for text in item.say
    ]
    cards = sum(item.seconds for item in story.STORY if isinstance(item, story.Card))
    seconds = sum(map(record.hold, said)) + cards
    assert 120 <= seconds <= 225
    assert all(record.hold(text) >= len(text) / record.READ for text in said)


def test_the_picture_on_screen_is_the_last_one_drawn():
    times = [10.0, 11.0, 12.5]
    assert [record.picture_at(times, moment) for moment in (9.0, 10.0, 10.9, 11.0, 12.0, 99.0)] == [
        0,
        0,
        0,
        1,
        1,
        2,
    ]


def test_captions_follow_the_video_s_own_time():
    """A card of 1 s, then 3 s of the page with two captions, then another card: a caption stays until
    the next, and cards have none."""
    take = Take(
        frames=[(100.0, b""), (101.0, b""), (102.5, b"")],
        parts=[
            Part(card="title", seconds=1),
            Part(start=100.0, end=103.0, captions=[(100.0, "first"), (101.5, "second")]),
            Part(card="end", seconds=1),
        ],
    )
    out = record.shots(take)
    assert len(out) == 5 * FPS
    assert out[0] == Shot(card="title") and out[-1] == Shot(card="end")
    assert out[FPS] == Shot(picture=0, caption="first")
    assert out[FPS + 2 * FPS] == Shot(picture=1, caption="second")
    entries = record.subtitles(out)
    assert entries == [(1.0, 2.5, "first"), (2.5, 4.0, "second")]
    assert record.srt(entries) == (
        "1\n00:00:01,000 --> 00:00:02,500\nfirst\n\n2\n00:00:02,500 --> 00:00:04,000\nsecond\n\n"
    )


def test_the_recorder_never_runs_code_in_the_page_or_adds_to_it():
    """The page's policy refuses scripts and styles from anywhere but its own files, and the recorder
    mustn't need it to: it only clicks, scrolls and reads where things are."""
    for path in sorted((story.ROOT / "video").glob("*.py")):
        text = re.sub(r"^NEVER = \(.*?^\)", "", path.read_text(), flags=re.S | re.M)
        assert [word for word in record.NEVER if word in text] == [], path.name


# The narration. Polly is never called here: a stand-in answers as it would.


def test_the_site_s_short_units_are_read_in_full():
    assert voice.spoken("Fixed and verified 2 min 24 s after, in 9.1 s") == (
        "Fixed and verified 2 minutes 24 seconds after, in 9.1 seconds"
    )
    assert (
        voice.spoken("1 min 1 s, and 16 s for 0.17 cents")
        == "1 minute 1 second, and 16 seconds for 0.17 cents"
    )
    assert voice.spoken("E7 holds the logs: scale the shop") == "E7 holds the logs: scale the shop"


def test_every_line_is_spoken_and_its_caption_waits_for_it(facts):
    lines = story.spoken_lines()
    captions = [text for item in story.STORY if isinstance(item, story.Scene) for text in item.say]
    assert lines[: len(captions) + 1][1:] == captions  # the title card's line, then every caption in order
    assert len(lines) == len(captions) + 3  # and one for each card
    text = "Approve."
    assert record.hold(text) == record.SHORTEST
    assert record.hold(text, {text: 9.0}) == 9.0 + voice.LEAD + record.GAP
    assert record.hold(text, {"another line": 9.0}) == record.SHORTEST


def sound(seconds: float, level: int = 1000) -> bytes:
    """A steady tone's worth of samples, as the track holds them."""
    return level.to_bytes(2, "little", signed=True) * round(seconds * voice.RATE)


def wav(samples: bytes, path) -> bytes:
    with wave.open(str(path), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(voice.RATE)
        out.writeframes(samples)
    return path.read_bytes()


def test_each_line_is_asked_of_polly_once_and_kept(tmp_path):
    boto3 = pytest.importorskip("boto3")
    from botocore.response import StreamingBody
    from botocore.stub import Stubber

    audio = wav(sound(0.5), tmp_path / "answer.wav")  # Polly answers MP3; anything ffmpeg reads will do
    polly = boto3.client("polly", region_name="us-east-1", aws_access_key_id="x", aws_secret_access_key="x")
    lines = ["A worker takes the incident 16 s after the problem began.", "Approve."]
    with Stubber(polly) as stub:
        for line in lines:
            stub.add_response(
                "synthesize_speech",
                {"AudioStream": StreamingBody(io.BytesIO(audio), len(audio)), "ContentType": "audio/mpeg"},
                {
                    "Engine": voice.ENGINE,
                    "VoiceId": voice.VOICE,
                    "OutputFormat": "mp3",
                    "SampleRate": "24000",
                    "Text": voice.spoken(line),
                },
            )
        said = []
        first = voice.clips([*lines, lines[0]], tmp_path / "voice", polly=polly, log=said.append)
        stub.assert_no_pending_responses()
        again = voice.clips(lines, tmp_path / "voice", polly=polly, log=said.append)  # no answers left
    assert list(first) == lines and all(round(clip.seconds, 2) == 0.5 for clip in first.values())
    assert [clip.path for clip in again.values()] == [clip.path for clip in first.values()]
    assert len(said) == 1 and "about $0.00" in said[0]  # the second time, nothing new was asked
    assert len({voice.key(line) for line in lines}) == 2 and voice.key(lines[1]) == voice.key("Approve.")


def test_another_voice_asks_polly_again(monkeypatch):
    """A line kept in one voice is never used for another."""
    before = voice.key("Approve.")
    monkeypatch.setattr(voice, "VOICE", "Matthew")
    assert voice.key("Approve.") != before


def test_the_track_puts_each_line_at_its_moment(tmp_path):
    path = tmp_path / "narration.wav"
    voice.track([(0.5, sound(0.25, 1000)), (1.5, sound(1.0, 2000))], 2.0, path)
    with wave.open(str(path)) as track:
        assert (track.getframerate(), track.getnchannels(), track.getnframes()) == (
            voice.RATE,
            1,
            2 * voice.RATE,
        )
        samples = track.readframes(track.getnframes())

    def at(seconds: float) -> int:
        offset = round(seconds * voice.RATE) * 2
        return int.from_bytes(samples[offset : offset + 2], "little", signed=True)

    assert [at(moment) for moment in (0.4, 0.6, 0.8, 1.6, 1.99)] == [0, 1000, 0, 2000, 2000]  # cut at the end


def test_a_card_s_line_goes_in_the_captions_file():
    take = Take(
        frames=[(100.0, b"")],
        parts=[
            Part(card="title", seconds=2, captions=[(0.0, "Said over the card")]),
            Part(start=100.0, end=101.0),
        ],
    )
    out = record.shots(take)
    assert out[0] == Shot(card="title", caption="Said over the card") and out[-1] == Shot(picture=0)
    assert record.subtitles(out) == [(0.0, 2.0, "Said over the card")]


def test_the_video_carries_its_narration(tmp_path):
    """A short video, a card and a second of the page, encoded as `make video` encodes it."""
    page = io.BytesIO()
    Image.new("RGB", (WIDTH, HEIGHT - record.BAND), record.COLOURS["bg"]).save(page, "JPEG")
    take = Take(
        frames=[(100.0, page.getvalue())],
        parts=[Part(card="title", seconds=1), Part(start=100.0, end=101.0, captions=[(100.0, "A caption")])],
    )
    out = record.shots(take)
    narration = tmp_path / "narration.wav"
    voice.track([(1.0 + voice.LEAD, sound(0.5))], len(out) / FPS, narration)
    record.encode(take, out, tmp_path / "video.mp4", narration)
    found = record.probe(tmp_path / "video.mp4")
    assert (found["codec"], found["size"], found["audio"]) == ("h264", f"{WIDTH}x{HEIGHT}", "aac")
    assert abs(float(found["seconds"]) - 2.0) < 0.1


@pytest.fixture
def busy(tmp_path):
    """Four seconds of moving picture and a tone, at the video's size: harder to shrink than the site."""
    import subprocess

    import imageio_ffmpeg

    path = tmp_path / "busy.mp4"
    subprocess.run(
        [
            *(imageio_ffmpeg.get_ffmpeg_exe(), "-loglevel", "error", "-f", "lavfi"),
            *("-i", f"testsrc2=size={WIDTH}x{HEIGHT}:rate={FPS}:duration=4", "-f", "lavfi"),
            *("-i", "sine=frequency=440:duration=4", "-c:v", "libx264", "-crf", "18"),
            *("-c:a", "aac", str(path)),
        ],
        check=True,
    )
    return path


def test_the_readme_s_copy_fits_the_limit_and_keeps_its_sound(busy, tmp_path):
    small = tmp_path / "small.mp4"
    record.shrink(busy, small, limit=200_000)
    found = record.probe(small)
    assert small.stat().st_size <= 200_000 < busy.stat().st_size
    assert (found["codec"], found["size"], found["audio"]) == ("h264", "1280x720", "aac")
    assert abs(float(found["seconds"]) - 4.0) < 0.1


def test_a_limit_too_small_for_the_video_is_refused(busy, tmp_path):
    with pytest.raises(ValueError, match="too little"):
        record.shrink(busy, tmp_path / "small.mp4", limit=20_000)
    assert not (tmp_path / "small.mp4").exists()


def test_a_copy_that_comes_out_over_the_limit_is_refused(busy, tmp_path, monkeypatch):
    monkeypatch.setattr(record, "FILL", 1.5)  # aim past the limit, as a bad guess at the overhead would
    with pytest.raises(RuntimeError, match="over"):
        record.shrink(busy, tmp_path / "small.mp4", limit=200_000)


def test_an_encoder_that_overshoots_gets_one_more_try_at_a_lower_rate(busy, tmp_path, monkeypatch):
    """As Linux's ffmpeg does with short videos, here every picture rate asked for is spent 1.3 times
    over: the first copy comes out over the limit, and the second fits. The rates asked for are the
    plan's, then that lowered by the picture's overshoot alone: the narration's 32,000 bytes stay."""
    import subprocess

    run, small, tries = subprocess.run, tmp_path / "small.mp4", []

    def generous(args, **kwargs):
        args = list(args)
        if "-pass" in args:
            rate = args.index("-b:v") + 1
            asked = int(args[rate].removesuffix("k"))
            args[rate] = f"{int(asked * 1.3)}k"
        done = run(args, **kwargs)
        if "-pass" in args:
            second = args[args.index("-pass") + 1] == "2"
            tries.append((args[args.index("-pass") + 1], asked, small.stat().st_size if second else None))
        return done

    monkeypatch.setattr(record.subprocess, "run", generous)
    record.shrink(busy, small, limit=200_000)
    planned = (180_000 - 32_000) * 8 // 4 // 1000  # 90% of the limit, less the narration, over 4 s
    over = tries[1][2]
    lowered = int(planned * (180_000 - 32_000) / (over - 32_000))
    assert tries == [
        ("1", planned, None),
        ("2", planned, over),
        ("1", lowered, None),
        ("2", lowered, tries[3][2]),
    ]
    assert over > 200_000 >= small.stat().st_size


def test_the_readme_s_copy_is_made_for_github_s_free_plan():
    assert record.SMALL == 10_000_000 and record.FILL < 1


# In a browser.


@pytest.fixture(scope="module")
def chrome():
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as driver:
        try:
            launched = driver.chromium.launch(channel="chrome", headless=True)
        except Exception as error:  # noqa: BLE001 - any reason Chrome can't start means skip, or fail on CI
            missing(f"Chrome can't be started here: {type(error).__name__}")
        launched.close()
    return True


def test_a_page_that_was_added_to_is_caught(chrome):
    """What unclean() looks for, shown working: a style put into the page, as Playwright's screenshots do."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as driver:
        browser = driver.chromium.launch(channel="chrome", headless=True)
        page = browser.new_page()
        watch = record.Watch(page)
        page.goto((record.SITE / "index.html").as_uri())
        assert record.unclean(page, watch) == []
        try:
            page.add_style_tag(content="body { color: red; }")
        except Exception:  # noqa: BLE001 - the page's policy may refuse it outright
            pass
        found = record.unclean(page, watch)
        browser.close()
    assert any("<style>" in problem for problem in found)


def test_the_whole_story_plays_on_the_site_and_leaves_it_as_it_was(chrome, facts):
    """Every scene, quickly: record() raises if a step can't be done, or if the page ran into trouble,
    reached beyond its files or was added to."""
    title = story.fill(story.STORY[0].say, facts)
    first = story.fill(story.STORY[1].say[0], facts)
    speech = {title: 20.0, first: 30.0}  # as if both took long to say
    take = record.record(facts=facts, pace=0.04, speech=speech)
    assert take.parts[0].seconds == 20.0 + voice.LEAD + record.CARD_GAP
    assert take.parts[0].captions == [(0.0, title)]
    assert take.parts[1].end - take.parts[1].start >= record.hold(first, speech) * 0.04
    scenes = [item for item in story.STORY if isinstance(item, story.Scene)]
    played = [part for part in take.parts if part.card is None]
    assert len(played) == len(scenes) and len(take.parts) == len(story.STORY)
    assert [len(part.captions) for part in played] == [len(scene.say) for scene in scenes]
    assert all(part.start < part.end for part in played)
    assert Image.open(io.BytesIO(take.frames[-1][1])).size == (WIDTH, HEIGHT - record.BAND)
