"""Local transcription with word timestamps (faster-whisper)."""

from __future__ import annotations

import html
import logging
import re
from pathlib import Path

from clipyyy.config import home
from clipyyy.media import run_ffmpeg

logger = logging.getLogger(__name__)

SENTENCE_ENDINGS = (".", "!", "?", "…", "。", "？", "！", "؟", "।")


def _hindi_script_mismatch(words: list[dict], language: str | None) -> bool:
    """Detect Hindi language metadata paired with predominantly Urdu/Arabic script."""
    if language != "hi" or not words:
        return False
    text = " ".join(str(item.get("word", "")) for item in words)
    letters = [char for char in text if char.isalpha()]
    if not letters:
        return False
    devanagari = sum("\u0900" <= char <= "\u097f" for char in letters)
    arabic = sum(
        "\u0600" <= char <= "\u06ff" or "\u0750" <= char <= "\u077f" or "\u08a0" <= char <= "\u08ff"
        for char in letters
    )
    return arabic >= 8 and arabic / len(letters) >= 0.35 and devanagari < arabic * 0.25


def transcribe(video_path: Path, work_dir: Path, model_size: str, language: str = "auto") -> dict:
    audio_path = work_dir / "audio.wav"
    run_ffmpeg(
        ["-i", str(video_path), "-vn", "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", str(audio_path)]
    )
    audio = load_wav(audio_path)
    lang = None if language in ("", "auto") else language
    device, compute_type = "auto", "default"
    try:
        words, detected = _run_whisper(audio, model_size, lang, device, compute_type)
    except RuntimeError as exc:
        # A GPU without the CUDA libraries faster-whisper expects: fall back to the CPU.
        if not any(k in str(exc).lower() for k in ("cuda", "cublas", "cudnn")):
            raise
        logger.warning("GPU transcription unavailable (%s); using the CPU", exc)
        device, compute_type = "cpu", "int8"
        words, detected = _run_whisper(audio, model_size, lang, device, compute_type)

    # Hindi is normally written in Devanagari. Whisper occasionally reports Hindi
    # while emitting Urdu/Arabic script; retry once with Hindi explicitly selected
    # rather than letting corrupted text drive clip selection and captions.
    if _hindi_script_mismatch(words, detected):
        logger.warning("Hindi detected with Urdu/Arabic-script output; retrying with Hindi forced")
        words, detected = _run_whisper(audio, model_size, "hi", device, compute_type)
        if _hindi_script_mismatch(words, detected):
            raise ValueError(
                "Hindi speech was detected, but transcription remained in Urdu/Arabic script "
                "after a Hindi retry. No clips were generated; check the source language or "
                "select the correct language before retrying."
            )

    audio_path.unlink(missing_ok=True)
    return {"language": detected, "model": model_size, "words": words, "sentences": group_sentences(words)}


def _vtt_seconds(value: str) -> float:
    parts = value.replace(",", ".").split(":")
    if len(parts) == 2:
        hours = 0
        minutes, seconds = parts
    elif len(parts) == 3:
        hours, minutes, seconds = parts
    else:
        raise ValueError(f"Invalid WebVTT timestamp: {value}")
    return int(hours) * 3600 + int(minutes) * 60 + float(seconds)


def group_caption_cues(
    caption_cues: list[dict], max_words: int = 40, pause_seconds: float = 0.8
) -> list[dict]:
    """Build selection sentences from real subtitle cue boundaries, not estimated word timing."""
    sentences: list[dict] = []
    current: list[dict] = []
    current_word_count = 0
    for cue in caption_cues:
        text = str(cue.get("text") or "").strip()
        try:
            start, end = float(cue["start"]), float(cue["end"])
        except (KeyError, TypeError, ValueError):
            continue
        if not text or start < 0 or end <= start:
            continue
        word_count = len(text.split())
        previous_ends_sentence = bool(current) and current[-1]["text"].rstrip().endswith(SENTENCE_ENDINGS)
        has_pause = bool(current) and start - float(current[-1]["end"]) >= pause_seconds
        exceeds_limit = bool(current) and current_word_count + word_count > max_words
        if previous_ends_sentence or has_pause or exceeds_limit:
            sentences.append(
                {
                    "text": " ".join(item["text"] for item in current),
                    "start": current[0]["start"],
                    "end": current[-1]["end"],
                }
            )
            current = []
            current_word_count = 0
        current.append({"text": text, "start": start, "end": end})
        current_word_count += word_count
    if current:
        sentences.append(
            {
                "text": " ".join(item["text"] for item in current),
                "start": current[0]["start"],
                "end": current[-1]["end"],
            }
        )
    return sentences


def _subtitle_quality_issue(words: list[dict]) -> str | None:
    """Reject clearly unusable subtitle tracks before they influence clip selection."""
    if len(words) < 5:
        return "fewer than five usable words"

    tokens = [re.sub(r"[^\\w]", "", str(item.get("word", "")).casefold(), flags=re.UNICODE) for item in words]
    tokens = [token for token in tokens if token]
    if len(tokens) < 5:
        return "fewer than five readable words"

    # Catch obvious rolling-caption loops, not ordinary repeated vocabulary.
    for width in range(2, min(7, len(tokens) // 3 + 1)):
        for index in range(len(tokens) - width * 3 + 1):
            phrase = tokens[index : index + width]
            if (
                tokens[index + width : index + width * 2] == phrase
                and tokens[index + width * 2 : index + width * 3] == phrase
            ):
                return "the same phrase repeats three times consecutively"
    return None


def transcribe_subtitles(subtitle_path: Path) -> dict:
    """Convert downloaded WebVTT captions into timed words for the existing pipeline."""
    content = subtitle_path.read_text(encoding="utf-8-sig", errors="replace")
    words: list[dict] = []
    caption_cues: list[dict] = []
    lines = content.replace("\r", "").splitlines()
    index = 0
    previous_cue_tokens: list[str] = []
    previous_cue_end = -1.0
    timing = re.compile(
        r"(?P<start>(?:\d{2}:)?\d{2}:\d{2}[.,]\d{3})\s+-->\s+"
        r"(?P<end>(?:\d{2}:)?\d{2}:\d{2}[.,]\d{3})"
    )
    while index < len(lines):
        match = timing.search(lines[index])
        if not match:
            index += 1
            continue
        start = _vtt_seconds(match.group("start"))
        end = _vtt_seconds(match.group("end"))
        index += 1
        cue_lines = []
        while index < len(lines) and lines[index].strip():
            line = re.sub(r"<[^>]+>", "", lines[index])
            line = html.unescape(line).strip()
            if line and not line.startswith(("NOTE", "STYLE", "REGION")):
                cue_lines.append(line)
            index += 1
        text = " ".join(cue_lines).strip()
        tokens = text.split()
        original_tokens = tokens[:]
        # YouTube rolling captions can repeat the tail of one cue at the start of
        # the next. Remove only a suffix/prefix overlap when cue times overlap;
        # preserve genuine repeated words in non-overlapping speech.
        if tokens and previous_cue_tokens and start <= previous_cue_end + 0.12:
            max_overlap = min(12, len(previous_cue_tokens), len(tokens))
            for overlap in range(max_overlap, 0, -1):
                if previous_cue_tokens[-overlap:] == tokens[:overlap]:
                    tokens = tokens[overlap:]
                    break
        if end > start and tokens:
            # Keep real phrase boundaries for captions. Character length is not
            # pronunciation, so estimated word timings must not be presented as exact.
            if caption_cues and caption_cues[-1]["start"] < start < caption_cues[-1]["end"]:
                # Rolling YouTube cues may overlap. End the previous phrase when
                # the replacement cue begins so two captions never draw together.
                caption_cues[-1]["end"] = round(start, 3)
            caption_cues.append({"text": " ".join(tokens), "start": round(start, 3), "end": round(end, 3)})
            weights = [max(1, len(token)) for token in tokens]
            total = sum(weights)
            cursor = start
            for token, weight in zip(tokens, weights, strict=True):
                token_end = cursor + (end - start) * weight / total
                words.append(
                    {
                        "word": token,
                        "start": round(cursor, 3),
                        "end": round(token_end, 3),
                    }
                )
                cursor = token_end
        if original_tokens:
            previous_cue_tokens = original_tokens
            previous_cue_end = end
        index += 1
    quality_issue = _subtitle_quality_issue(words)
    if quality_issue:
        raise ValueError(f"The downloaded Hindi subtitles were unusable: {quality_issue}.")
    if _hindi_script_mismatch(words, "hi"):
        raise ValueError("The downloaded Hindi subtitles use Urdu/Arabic script, not Devanagari.")
    return {
        "language": "hi",
        "model": "YouTube subtitles",
        "words": words,
        "sentences": group_caption_cues(caption_cues),
        "caption_cues": caption_cues,
    }


def transcribe_music(audio_path: Path, work_dir: Path, model_size: str, language: str = "auto") -> dict:
    """Transcribe a music track without speech VAD and retain Whisper word timings.

    VAD is useful for dialogue but can discard quiet or sustained singing. A wider
    beam also gives the small local model a better chance on sung vocals.
    """
    work_dir.mkdir(parents=True, exist_ok=True)
    wav_path = work_dir / "music-audio.wav"
    run_ffmpeg(["-i", str(audio_path), "-vn", "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", str(wav_path)])
    audio = load_wav(wav_path)
    lang = None if language in ("", "auto") else language
    try:
        words, detected = _run_whisper(audio, model_size, lang, "auto", "default", music=True)
    except RuntimeError as exc:
        if not any(k in str(exc).lower() for k in ("cuda", "cublas", "cudnn")):
            raise
        logger.warning("GPU music transcription unavailable (%s); using the CPU", exc)
        words, detected = _run_whisper(audio, model_size, lang, "cpu", "int8", music=True)
    wav_path.unlink(missing_ok=True)
    return {"language": detected, "model": model_size, "words": words, "sentences": group_sentences(words)}


def _run_whisper(
    audio, model_size: str, language: str | None, device: str, compute_type: str, music: bool = False
):
    import warnings

    from faster_whisper import WhisperModel

    logging.getLogger("huggingface_hub").setLevel(logging.ERROR)
    warnings.filterwarnings("ignore", message=".*unauthenticated requests to the HF Hub.*")

    model = WhisperModel(
        model_size, device=device, compute_type=compute_type, download_root=str(home() / "models" / "whisper")
    )
    segments, info = model.transcribe(
        audio,
        language=language,
        word_timestamps=True,
        vad_filter=not music,
        # A wider beam improves word accuracy on CPU; disabling cross-window text
        # conditioning prevents one bad phrase from echoing through the rest of a talk.
        beam_size=5,
        condition_on_previous_text=music,
        temperature=0.0,
        no_speech_threshold=0.6,
        log_prob_threshold=-1.0,
        compression_ratio_threshold=2.4,
    )
    words = [
        {"word": w.word.strip(), "start": round(w.start, 3), "end": round(w.end, 3)}
        for segment in segments
        for w in segment.words or []
        if w.word.strip()
    ]
    return words, info.language


def load_wav(path: Path):
    """16 kHz mono PCM as float32. Decoding ourselves avoids PyAV version drift."""
    import wave

    import numpy as np

    with wave.open(str(path), "rb") as wav:
        frames = wav.readframes(wav.getnframes())
    return np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0


def group_sentences(words: list[dict], max_words: int = 40, pause_seconds: float = 0.8) -> list[dict]:
    """Group words at punctuation or natural pauses, with a cap for unpunctuated speech."""
    sentences: list[dict] = []
    current: list[dict] = []
    for word in words:
        pause = current and float(word["start"]) - float(current[-1]["end"]) >= pause_seconds
        if pause:
            sentences.append(_sentence(current))
            current = []
        current.append(word)
        if word["word"].endswith(SENTENCE_ENDINGS) or len(current) >= max_words:
            sentences.append(_sentence(current))
            current = []
    if current:
        sentences.append(_sentence(current))
    return sentences


def _sentence(words: list[dict]) -> dict:
    return {
        "text": " ".join(w["word"] for w in words),
        "start": words[0]["start"],
        "end": words[-1]["end"],
    }


def align_lyric_text_to_words(lyrics: str, transcript_words: list[dict], max_lyrics_words: int = 500) -> dict:
    """Align creator-supplied lyric words to Whisper timestamps without replacing their text."""
    import math
    import re
    from difflib import SequenceMatcher

    lyric_tokens = re.findall(r"\w+(?:['’]\w+)*", lyrics, flags=re.UNICODE)
    if not lyric_tokens:
        raise ValueError("Enter lyrics before asking CLIPYYY to align them.")
    if len(lyric_tokens) > max_lyrics_words:
        raise ValueError(f"Align up to {max_lyrics_words} lyric words at a time.")

    recognized = []
    for item in transcript_words[:2000]:
        try:
            raw_word = item["word"]
            if not isinstance(raw_word, str):
                continue
            word = raw_word.strip()
            start = float(item["start"])
            end = float(item["end"])
        except (KeyError, TypeError, ValueError):
            continue
        if word and math.isfinite(start) and math.isfinite(end) and start >= 0 and end > start:
            recognized.append({"word": word, "start": start, "end": end})
    if not recognized:
        raise ValueError("No usable word timestamps were detected in the soundtrack.")

    def normalize(value: str) -> str:
        return re.sub(r"[^\w]", "", value.casefold(), flags=re.UNICODE)

    wanted = [normalize(token) for token in lyric_tokens]
    heard = [normalize(item["word"]) for item in recognized]
    rows, cols = len(wanted), len(heard)
    trace = [bytearray(cols + 1) for _ in range(rows + 1)]
    previous = [0.0] * (cols + 1)
    skip_transcript, skip_lyric = -0.22, -1.65

    for i in range(1, rows + 1):
        current = [previous[0] + skip_lyric] + [0.0] * cols
        trace[i][0] = 3
        for j in range(1, cols + 1):
            left, right = wanted[i - 1], heard[j - 1]
            similarity = 0.0
            if left and right:
                if left == right:
                    similarity = 1.0
                elif left[0] == right[0] and abs(len(left) - len(right)) <= 2:
                    similarity = SequenceMatcher(None, left, right).ratio()
            match_score = 3.0 if similarity >= 0.92 else 1.25 if similarity >= 0.76 else -2.4
            choices = (
                previous[j - 1] + match_score,
                current[j - 1] + skip_transcript,
                previous[j] + skip_lyric,
            )
            best = max(range(3), key=choices.__getitem__)
            current[j] = choices[best]
            trace[i][j] = best + 1
        previous = current

    j = max(range(cols + 1), key=previous.__getitem__)
    i = rows
    matched = {}
    while i > 0 and j >= 0:
        direction = trace[i][j]
        if direction == 1:
            left, right = wanted[i - 1], heard[j - 1]
            similarity = 1.0 if left == right else SequenceMatcher(None, left, right).ratio()
            if similarity >= 0.76:
                matched[i - 1] = recognized[j - 1]
            i -= 1
            j -= 1
        elif direction == 2:
            j -= 1
        elif direction == 3:
            i -= 1
        else:
            break

    aligned = [
        {
            "word": lyric_tokens[index],
            "start": round(float(item["start"]), 3),
            "end": round(float(item["end"]), 3),
        }
        for index, item in sorted(matched.items())
    ]
    unmatched = [token for index, token in enumerate(lyric_tokens) if index not in matched]
    return {
        "words": aligned,
        "unmatched_words": unmatched,
        "word_count": len(lyric_tokens),
        "matched_count": len(aligned),
        "match_percent": round(100 * len(aligned) / len(lyric_tokens)),
    }
