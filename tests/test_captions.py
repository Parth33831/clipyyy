from clipyyy.captions import (
    STYLES,
    _ass_color,
    _ts,
    chunk_words,
    clip_caption_cues,
    clip_words,
    emphasis_index,
    write_ass,
)


def test_clip_words_are_rebased(transcript):
    words = clip_words(transcript, 6.0, 10.0)
    assert words[0]["start"] == 0.0
    assert all(w["end"] <= 4.0 for w in words)


def test_chunks_respect_limits(transcript):
    style = STYLES["bold"]
    for chunk in chunk_words(transcript["words"], style):
        assert len(chunk) <= style.max_words
        assert len(" ".join(w["word"] for w in chunk)) <= style.max_chars or len(chunk) == 1


def test_emphasis_picks_long_content_word():
    chunk = [{"word": w} for w in ["we", "built", "everything"]]
    assert emphasis_index(chunk) == 2
    assert emphasis_index([{"word": "it"}, {"word": "was"}]) is None


def test_write_ass_has_one_event_per_word(tmp_path, transcript):
    words = clip_words(transcript, 0, 12)
    path = write_ass(words, tmp_path / "c.ass", 1080, 1920, "bold")
    text = path.read_text()
    assert "PlayResX: 1080" in text and "Archivo Black" in text
    events = [line for line in text.splitlines() if line.startswith("Dialogue:")]
    assert 0 < len(events) <= len(words)
    assert "\\fad(120,0)" in events[0]


def test_ass_helpers():
    assert _ass_color("FFD400") == "&H0000D4FF&"
    assert _ts(3661.257) == "1:01:01.26"


def test_clip_caption_cues_preserve_phrase_timing_and_clip_boundaries():
    transcript = {
        "caption_cues": [
            {"text": "पहला वाक्य", "start": 2.0, "end": 4.0},
            {"text": "दूसरा वाक्य", "start": 4.0, "end": 6.0},
        ]
    }

    cues = clip_caption_cues(transcript, 3.0, 5.0)

    assert cues == [
        {"text": "पहला वाक्य", "start": 0.0, "end": 1.0},
        {"text": "दूसरा वाक्य", "start": 1.0, "end": 2.0},
    ]


def test_write_ass_uses_phrase_cue_boundaries_instead_of_word_estimates(tmp_path):
    path = write_ass(
        [{"word": "यह", "start": 0.0, "end": 0.2}],
        tmp_path / "phrases.ass",
        1080,
        1920,
        "bold",
        caption_cues=[{"text": "यह एक पूरा वाक्य है।", "start": 1.25, "end": 2.75}],
    )

    events = [line for line in path.read_text(encoding="utf-8").splitlines() if line.startswith("Dialogue:")]

    assert len(events) == 1
    assert ",0:00:01.25,0:00:02.75," in events[0]
    assert "यह एक पूरा\\Nवाक्य है।" in events[0]


def test_write_ass_wraps_long_phrase_cues_without_changing_timing(tmp_path):
    path = write_ass(
        [],
        tmp_path / "wrapped.ass",
        1080,
        1920,
        "bold",
        caption_cues=[
            {
                "text": "This is a longer caption that needs wrapping",
                "start": 1.0,
                "end": 3.0,
            }
        ],
    )

    events = path.read_text(encoding="utf-8").splitlines()
    event = next(line for line in events if line.startswith("Dialogue:"))
    assert ",0:00:01.00,0:00:03.00," in event
    assert "this is a\\Nlonger caption\\Nthat needs\\Nwrapping" in event


def test_write_ass_wraps_hindi_phrase_cues_on_word_boundaries(tmp_path):
    path = write_ass(
        [],
        tmp_path / "hindi-wrapped.ass",
        1080,
        1920,
        "bold",
        caption_cues=[{"text": "यह एक लंबा हिंदी वाक्य है", "start": 0.0, "end": 2.0}],
    )

    events = path.read_text(encoding="utf-8").splitlines()
    event = next(line for line in events if line.startswith("Dialogue:"))
    assert "यह एक लंबा\\Nहिंदी वाक्य है" in event
