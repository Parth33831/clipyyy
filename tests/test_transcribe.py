import clipyyy.transcribe as transcription
from clipyyy.transcribe import _hindi_script_mismatch, group_caption_cues, group_sentences


def test_group_sentences_splits_at_natural_pauses_without_punctuation():
    words = [
        {"word": "first", "start": 0.0, "end": 0.3},
        {"word": "thought", "start": 0.35, "end": 0.8},
        {"word": "second", "start": 1.9, "end": 2.2},
        {"word": "thought", "start": 2.25, "end": 2.7},
    ]

    sentences = group_sentences(words)

    assert [sentence["text"] for sentence in sentences] == ["first thought", "second thought"]
    assert sentences[0]["end"] == 0.8
    assert sentences[1]["start"] == 1.9


def test_group_sentences_keeps_short_pauses_together():
    words = [
        {"word": "this", "start": 0.0, "end": 0.2},
        {"word": "continues", "start": 0.6, "end": 1.0},
    ]

    assert len(group_sentences(words)) == 1


def test_group_sentences_caps_long_unpunctuated_runs():
    words = [{"word": f"word{i}", "start": i * 0.2, "end": i * 0.2 + 0.1} for i in range(45)]

    sentences = group_sentences(words)

    assert [len(sentence["text"].split()) for sentence in sentences] == [40, 5]


def test_group_caption_cues_uses_original_cue_boundaries_for_selection():
    cues = [
        {"text": "पहला विचार", "start": 1.0, "end": 2.2},
        {"text": "आगे जारी है।", "start": 2.25, "end": 3.8},
        {"text": "दूसरा विचार।", "start": 3.9, "end": 5.1},
    ]

    sentences = group_caption_cues(cues)

    assert sentences == [
        {"text": "पहला विचार आगे जारी है।", "start": 1.0, "end": 3.8},
        {"text": "दूसरा विचार।", "start": 3.9, "end": 5.1},
    ]


def test_group_caption_cues_splits_on_real_pause():
    cues = [
        {"text": "पहला भाग", "start": 1.0, "end": 2.0},
        {"text": "दूसरा भाग", "start": 3.0, "end": 4.0},
    ]

    assert [item["start"] for item in group_caption_cues(cues)] == [1.0, 3.0]


def test_hindi_transcription_detects_urdu_script_mismatch():
    words = [{"word": word} for word in "یہ ایک اردو جملہ ہے اور یہ درست ہے".split()]

    assert _hindi_script_mismatch(words, "hi")


def test_hindi_transcription_accepts_devanagari_script():
    words = [{"word": word} for word in "यह एक हिंदी वाक्य है और यह सही है".split()]

    assert not _hindi_script_mismatch(words, "hi")


def test_urdu_language_is_not_flagged_for_urdu_script():
    words = [{"word": word} for word in "یہ ایک اردو جملہ ہے اور یہ درست ہے".split()]

    assert not _hindi_script_mismatch(words, "ur")


def test_transcribe_retries_hindi_when_auto_detection_emits_urdu_script(tmp_path, monkeypatch):
    urdu_text = "یہ ایک اردو جملہ ہے اور یہ درست ہے"
    hindi_text = "यह एक हिंदी वाक्य है और यह सही है"
    urdu_words = [{"word": word, "start": 0.0, "end": 0.2} for word in urdu_text.split()]
    hindi_words = [{"word": word, "start": 0.0, "end": 0.2} for word in hindi_text.split()]
    calls = []

    monkeypatch.setattr(transcription, "run_ffmpeg", lambda *args: None)
    monkeypatch.setattr(transcription, "load_wav", lambda path: [])

    def fake_whisper(audio, model_size, language, device, compute_type, music=False):
        calls.append(language)
        return (urdu_words, "hi") if len(calls) == 1 else (hindi_words, "hi")

    monkeypatch.setattr(transcription, "_run_whisper", fake_whisper)

    result = transcription.transcribe(tmp_path / "source.mp4", tmp_path, "base")

    assert calls == [None, "hi"]
    assert result["language"] == "hi"
    assert "हिंदी" in " ".join(word["word"] for word in result["words"])


def test_transcribe_stops_if_forced_hindi_retry_still_emits_urdu(tmp_path, monkeypatch):
    import pytest

    urdu_text = "یہ ایک اردو جملہ ہے اور یہ درست ہے"
    urdu_words = [{"word": word, "start": 0.0, "end": 0.2} for word in urdu_text.split()]

    monkeypatch.setattr(transcription, "run_ffmpeg", lambda *args: None)
    monkeypatch.setattr(transcription, "load_wav", lambda path: [])
    monkeypatch.setattr(transcription, "_run_whisper", lambda *args, **kwargs: (urdu_words, "hi"))

    with pytest.raises(ValueError, match="No clips were generated"):
        transcription.transcribe(tmp_path / "source.mp4", tmp_path, "base")


def test_transcribe_subtitles_converts_vtt_cues_to_timed_words(tmp_path):
    from clipyyy.transcribe import transcribe_subtitles

    path = tmp_path / "source.hi.vtt"
    path.write_text(
        "WEBVTT\n\n00:00:01.000 --> 00:00:03.000\nयह एक हिंदी वाक्य है।\n",
        encoding="utf-8",
    )

    result = transcribe_subtitles(path)

    assert result["language"] == "hi"
    assert result["model"] == "YouTube subtitles"
    assert [item["word"] for item in result["words"]] == ["यह", "एक", "हिंदी", "वाक्य", "है।"]
    assert result["words"][0]["start"] == 1.0
    assert result["words"][-1]["end"] == 3.0
    assert result["caption_cues"] == [{"text": "यह एक हिंदी वाक्य है।", "start": 1.0, "end": 3.0}]


def test_transcribe_subtitles_rejects_urdu_script_for_hindi(tmp_path):
    import pytest

    from clipyyy.transcribe import transcribe_subtitles

    path = tmp_path / "source.hi.vtt"
    path.write_text(
        "WEBVTT\n\n00:00:01.000 --> 00:00:03.000\nیہ ایک اردو جملہ ہے اور یہ درست ہے\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="Urdu/Arabic script"):
        transcribe_subtitles(path)


def test_transcribe_subtitles_deduplicates_overlapping_cue_text(tmp_path):
    from clipyyy.transcribe import transcribe_subtitles

    path = tmp_path / "source.hi.vtt"
    path.write_text(
        "WEBVTT\n\n"
        "00:00:01.000 --> 00:00:03.000\nयह बहुत सुंदर नाम है\n\n"
        "00:00:02.500 --> 00:00:04.500\nसुंदर नाम है परजवेरेंस\n",
        encoding="utf-8",
    )

    result = transcribe_subtitles(path)

    assert [item["word"] for item in result["words"]] == ["यह", "बहुत", "सुंदर", "नाम", "है", "परजवेरेंस"]
    assert result["caption_cues"] == [
        {"text": "यह बहुत सुंदर नाम है", "start": 1.0, "end": 2.5},
        {"text": "परजवेरेंस", "start": 2.5, "end": 4.5},
    ]



def test_transcribe_removes_temporary_audio_when_whisper_fails(tmp_path, monkeypatch):
    import pytest

    audio_path = tmp_path / "audio.wav"

    def fake_ffmpeg(args):
        audio_path.write_bytes(b"temporary audio")

    monkeypatch.setattr(transcription, "run_ffmpeg", fake_ffmpeg)
    monkeypatch.setattr(transcription, "load_wav", lambda path: [])
    monkeypatch.setattr(
        transcription,
        "_run_whisper",
        lambda *args, **kwargs: (_ for _ in ()).throw(ValueError("transcription failed")),
    )

    with pytest.raises(ValueError, match="transcription failed"):
        transcription.transcribe(tmp_path / "source.mp4", tmp_path, "base")

    assert not audio_path.exists()


def test_transcribe_music_removes_temporary_audio_when_whisper_fails(tmp_path, monkeypatch):
    import pytest

    audio_path = tmp_path / "music-audio.wav"

    def fake_ffmpeg(args):
        audio_path.write_bytes(b"temporary audio")

    monkeypatch.setattr(transcription, "run_ffmpeg", fake_ffmpeg)
    monkeypatch.setattr(transcription, "load_wav", lambda path: [])
    monkeypatch.setattr(
        transcription,
        "_run_whisper",
        lambda *args, **kwargs: (_ for _ in ()).throw(ValueError("transcription failed")),
    )

    with pytest.raises(ValueError, match="transcription failed"):
        transcription.transcribe_music(tmp_path / "music.mp3", tmp_path, "base")

    assert not audio_path.exists()
