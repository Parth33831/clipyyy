"""Ask an LLM for strong clips, then snap them to sentence boundaries and validate."""

from __future__ import annotations

import logging
import math
import re
from string import Template
from typing import Any

from clipyyy.config import PACKAGE_DIR
from clipyyy.llm import LLM, LLMError

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 3
# Small local models produce better results when a long transcript is analysed in focused windows.
# Larger windows reduce the number of serial Ollama calls on CPU-only desktops.
# Keep overlap modest so a moment near a boundary is still visible in both windows.
WINDOW_SECONDS = 18 * 60
WINDOW_OVERLAP_SECONDS = 45
# A short overrun lets a clip finish its final sentence instead of cutting off at the target.
MAX_SENTENCE_OVERRUN_SECONDS = 8.0

SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "clips": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "rank": {"type": "integer"},
                    "start_seconds": {"type": "number"},
                    "end_seconds": {"type": "number"},
                    "title": {"type": "string"},
                    "post_title": {"type": "string"},
                    "caption": {"type": "string"},
                    "hashtags": {"type": "array", "items": {"type": "string"}},
                    "broll_queries": {"type": "array", "items": {"type": "string"}},
                    "rationale": {"type": "string"},
                    "hook_score": {"type": "number"},
                    "value_score": {"type": "number"},
                    "clarity_score": {"type": "number"},
                    "retention_score": {"type": "number"},
                    "shareability_score": {"type": "number"},
                    "overall_score": {"type": "number"},
                },
                "required": [
                    "rank",
                    "start_seconds",
                    "end_seconds",
                    "title",
                    "post_title",
                    "caption",
                    "hashtags",
                    "broll_queries",
                    "rationale",
                    "hook_score",
                    "value_score",
                    "clarity_score",
                    "overall_score",
                ],
                "additionalProperties": False,
            },
        }
    },
    "required": ["clips"],
    "additionalProperties": False,
}


# Local CPU models only need to identify moments. Posting copy is derived from validated speech.
LOCAL_SELECTION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "clips": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "rank": {"type": "integer"},
                    "start_seconds": {"type": "number"},
                    "end_seconds": {"type": "number"},
                    "overall_score": {"type": "number"},
                    "rationale": {"type": "string"},
                },
                "required": ["rank", "start_seconds", "end_seconds", "overall_score"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["clips"],
    "additionalProperties": False,
}


def build_prompt(source: dict, transcript: dict, options: dict) -> tuple[str, str]:
    instructions = (options.get("instructions") or "").strip()
    campaign_brief = (options.get("campaign_brief") or "").strip()
    if options.get("campaign_mode") and campaign_brief:
        from clipyyy.campaign import format_campaign_plan

        plan = options.get("campaign_plan") or {}
        plan_text = format_campaign_plan(plan) if plan else "No structured plan available."
        instructions = (
            instructions
            + "\n\nCAMPAIGN REQUIREMENTS (highest priority):\n"
            + campaign_brief
            + "\n\nSTRUCTURED CAMPAIGN PLAN (extracted from the brief; unknowns are intentionally omitted):\n"
            + plan_text
            + "\n\nSelect only moments and visuals that directly serve this campaign. "
            "Treat the campaign music, subject, mood, language, on-screen text, and platform rules as "
            "hard creative constraints. Do not invent requirements or claim compliance unless the output "
            "actually satisfies them."
        ).strip()
    template = Template((PACKAGE_DIR / "prompts" / "clip_selection.md").read_text(encoding="utf-8"))
    system = template.substitute(
        clip_count=options["clip_count"],
        min_seconds=_fmt(options["min_seconds"]),
        max_seconds=_fmt(float(options["max_seconds"]) + MAX_SENTENCE_OVERRUN_SECONDS),
        instructions=f"\nInstructions from the user:\n{instructions}\n" if instructions else "",
    )
    lines = "\n".join(f"[{s['start']:.1f}-{s['end']:.1f}] {s['text']}" for s in transcript["sentences"])
    visual_analysis = source.get("visual_analysis") or {}
    visual_notes = visual_analysis.get("frames") or []
    visual_context = ""
    if visual_notes:
        visual_context = "\n\nVISUAL SCENE ANALYSIS (timestamped observations):\n" + "\n".join(
            f"[{frame['timestamp']:.1f}s] {frame['description']} "
            f"(mood: {frame.get('mood', 'unspecified')}; subjects: {frame.get('subjects', 'unspecified')})"
            for frame in visual_notes
        )
    user = (
        f"Video: {source.get('title') or 'Untitled'}"
        + (f" by {source['uploader']}" if source.get("uploader") else "")
        + f" ({source.get('duration_seconds', 0):.0f}s, language: {transcript.get('language')})\n\n"
        f"Transcript (one sentence per line, [start-end] in seconds):\n{lines}\n\n"
        f"Return exactly {options['clip_count']} strong, non-overlapping clips "
        "if the transcript contains enough; return fewer only if it genuinely does not." + visual_context
    )
    return system, user


def build_local_selection_prompt(source: dict, transcript: dict, options: dict) -> tuple[str, str]:
    """Compact prompt for CPU-only Ollama: select moments, not posting metadata."""
    system = (
        "You are an expert short-form video editor. Select the strongest self-contained moments "
        "for vertical social video. Prioritize an immediate hook, a complete thought, useful or "
        "emotionally compelling content, and a satisfying ending. Avoid introductions, outros, "
        "repetition, sponsor reads, and context-free fragments. Use only transcript timestamps; "
        "never invent content. Return JSON matching the schema. Rank best first. Score honestly 0-10. "
        f"Return up to {int(options['clip_count'])} distinct non-overlapping clips, each "
        f"{_fmt(options['min_seconds'])}-"
        f"{_fmt(float(options['max_seconds']) + MAX_SENTENCE_OVERRUN_SECONDS)} "
        "seconds. Include the next sentence when needed to finish a thought. "
        "Read beyond each possible endpoint before choosing: if the speaker is still explaining an example, "
        "building an argument, or setting up a conclusion, include the continuation and payoff. "
        "Do not choose an opening just because it sounds catchy when the idea is unfinished. "
        "Prefer a complete setup-to-payoff moment over a sentence that merely sounds complete. "
        "Return multiple distinct candidates when multiple strong moments exist; "
        "do not stop after the first.\n"
    )
    if options.get("instructions"):
        system += f"Creator instructions: {options['instructions'].strip()}\n"
    lines = "\n".join(
        f"[{item['start']:.1f}-{item['end']:.1f}] {item['text']}" for item in transcript["sentences"]
    )
    user = (
        f"Video: {source.get('title') or 'Untitled'}; "
        f"duration: {source.get('duration_seconds', 0):.0f}s; language: {transcript.get('language')}\n"
        "Find the strongest moments in this transcript:\n" + lines
    )
    return system, user


def _windows(sentences: list[dict]) -> list[dict]:
    """Split long transcripts into overlapping time windows while keeping original timestamps."""
    if not sentences:
        return []
    first = min(float(s["start"]) for s in sentences)
    last = max(float(s["end"]) for s in sentences)
    if last - first <= WINDOW_SECONDS:
        return [{"sentences": sentences}]
    windows = []
    cursor = first
    step = WINDOW_SECONDS - WINDOW_OVERLAP_SECONDS
    while cursor < last:
        limit = cursor + WINDOW_SECONDS
        chunk = [s for s in sentences if float(s["end"]) > cursor and float(s["start"]) < limit]
        if chunk:
            windows.append({"sentences": chunk})
        cursor += step
    return windows



def _selection_only(raw_clips: list[dict]) -> list[dict]:
    """Discard unsolicited posting metadata from compact local-model responses."""
    allowed = {"rank", "start_seconds", "end_seconds", "overall_score", "rationale"}
    return [
        {key: value for key, value in item.items() if key in allowed}
        for item in raw_clips
        if isinstance(item, dict)
    ]


def select_clips(llm: LLM, source: dict, transcript: dict, options: dict) -> dict:
    sentences = transcript.get("sentences") or []
    if not sentences:
        raise ValueError("No speech found in the video, so there is nothing to clip")

    windows = _windows(sentences)
    candidates: list[dict] = []
    last_error = "no clips returned"

    # Local CPU inference is expensive, so avoid repeating the same window request.
    # Hosted models retain retries for transient provider errors and malformed output.
    max_attempts = 1 if getattr(getattr(llm, "provider", None), "local", False) else MAX_ATTEMPTS

    # Keep the original single-call path for short videos. For long videos, ask for
    # a small shortlist per focused window, then rank all candidates together.
    for window in windows:
        window_transcript = {**transcript, "sentences": window["sentences"]}
        # Ask each focused window for a small shortlist, not just one pick. A single
        # weak or overlapping local-model suggestion should not leave the whole video
        # with fewer than the requested number of usable clips.
        # Ask each long-video window for one extra candidate as a safety margin.
        # Cross-window overlap and global de-duplication can remove otherwise valid picks,
        # so requesting only the exact per-window share often under-delivers the final count.
        window_count = max(
            2,
            min(3, (int(options["clip_count"]) + len(windows) - 1) // len(windows) + 1),
        )
        window_options = {**options, "clip_count": window_count} if len(windows) > 1 else options
        is_local = getattr(getattr(llm, "provider", None), "local", False)
        use_compact_local_prompt = is_local and not options.get("campaign_mode")
        system, user = (
            build_local_selection_prompt(source, window_transcript, window_options)
            if use_compact_local_prompt
            else build_prompt(source, window_transcript, window_options)
        )
        response_schema = LOCAL_SELECTION_SCHEMA if use_compact_local_prompt else SCHEMA
        for attempt in range(1, max_attempts + 1):
            try:
                raw = llm.complete_json(system, user, response_schema, "clip_selection").get("clips", [])
                if use_compact_local_prompt:
                    raw = _selection_only(raw)
            except LLMError as exc:
                last_error = str(exc)
                logger.warning("clip selection attempt %d failed: %s", attempt, exc)
                # A timeout or connection failure cannot be fixed by resending the same
                # expensive local inference request. Stop this window immediately.
                if not getattr(exc, "retryable", True):
                    # A local timeout/connection failure applies to the whole model
                    # service, not just this transcript window. Abort the run instead
                    # of waiting through the remaining windows one by one.
                    raise ValueError(f"Clip selection stopped: {last_error}") from exc
                if attempt == max_attempts:
                    break
                continue
            valid = validate_clips(raw, window_transcript, window_options)
            if valid:
                # Keep only candidates that passed this window's timestamp/length checks.
                for candidate in valid:
                    selection_score = candidate.pop("_selection_score", candidate.get("score", 0.0))
                    candidate["overall_score"] = selection_score
                candidates.extend(valid)
                break
            last_error = "the model did not suggest a clip within the requested length"
            logger.warning("clip selection attempt %d: %s", attempt, last_error)

    if not candidates:
        raise ValueError(f"Clip selection failed: {last_error}")

    # Compare scores across windows so the final clips are the strongest, not merely
    # the first moments returned by the model. validate_clips removes overlaps globally.
    candidates.sort(key=lambda item: _num(item.get("overall_score", item.get("score")), 0.0), reverse=True)
    for rank, candidate in enumerate(candidates, start=1):
        candidate["rank"] = rank
    clips = validate_clips(candidates, transcript, options)

    # Local CPU models get at most one bounded refill when the first response
    # under-fills the request. Remove selected intervals before asking for more.
    is_local = getattr(getattr(llm, "provider", None), "local", False)
    if len(clips) < int(options["clip_count"]) and is_local:
        remaining = int(options["clip_count"]) - len(clips)
        available = [
            sentence
            for sentence in sentences
            if not any(
                float(sentence["start"]) < clip["end_seconds"]
                and clip["start_seconds"] < float(sentence["end"])
                for clip in clips
            )
        ]
        if len(available) >= 2:
            refill_transcript = {**transcript, "sentences": available}
            # Ask for a shortlist even when only one slot remains; the best
            # local-model suggestion may be too short or otherwise invalid.
            refill_options = {**options, "clip_count": min(max(remaining, 2), 3)}
            use_compact_local_prompt = not options.get("campaign_mode")
            system, user = (
                build_local_selection_prompt(source, refill_transcript, refill_options)
                if use_compact_local_prompt
                else build_prompt(source, refill_transcript, refill_options)
            )
            user += (
                "\n\nFind additional moments only. Do not reuse or overlap these selected intervals: "
                + ", ".join(f"{clip['start_seconds']:.1f}-{clip['end_seconds']:.1f}s" for clip in clips)
            )
            response_schema = LOCAL_SELECTION_SCHEMA if use_compact_local_prompt else SCHEMA
            try:
                raw = llm.complete_json(system, user, response_schema, "clip_selection").get("clips", [])
                if use_compact_local_prompt:
                    raw = _selection_only(raw)
            except LLMError as exc:
                logger.warning("local clip selection refill skipped: %s", exc)
            else:
                refill = validate_clips(raw, refill_transcript, refill_options)
                for candidate in refill:
                    selection_score = candidate.pop("_selection_score", candidate.get("score", 0.0))
                    candidate["overall_score"] = selection_score
                candidates.extend(refill)
                candidates.sort(
                    key=lambda item: _num(item.get("overall_score", item.get("score")), 0.0),
                    reverse=True,
                )
                for rank, candidate in enumerate(candidates, start=1):
                    candidate["rank"] = rank
                clips = validate_clips(candidates, transcript, options)

    # Hosted models retain their existing focused refill pass, including ordinary
    # single-window videos.
    if len(clips) < int(options["clip_count"]) and not is_local:
        for window in windows:
            remaining = int(options["clip_count"]) - len(clips)
            if remaining <= 0:
                break
            selected = clips
            available = [
                sentence
                for sentence in window["sentences"]
                if not any(
                    float(sentence["start"]) < clip["end_seconds"]
                    and clip["start_seconds"] < float(sentence["end"])
                    for clip in selected
                )
            ]
            if len(available) < 2:
                continue
            refill_transcript = {**transcript, "sentences": available}
            refill_options = {**options, "clip_count": min(remaining, 3)}
            system, user = build_prompt(source, refill_transcript, refill_options)
            user += (
                "\n\nFind additional moments only. Do not reuse or overlap these selected intervals: "
                + ", ".join(f"{clip['start_seconds']:.1f}-{clip['end_seconds']:.1f}s" for clip in selected)
            )
            try:
                raw = llm.complete_json(system, user, SCHEMA, "clip_selection").get("clips", [])
            except LLMError as exc:
                logger.warning("clip selection refill skipped: %s", exc)
                break
            refill = validate_clips(raw, refill_transcript, refill_options)
            for candidate in refill:
                selection_score = candidate.pop("_selection_score", candidate.get("score", 0.0))
                candidate["overall_score"] = selection_score
            candidates.extend(refill)
            candidates.sort(
                key=lambda item: _num(item.get("overall_score", item.get("score")), 0.0),
                reverse=True,
            )
            clips = validate_clips(candidates, transcript, options)

    for clip in clips:
        clip.pop("_selection_score", None)
    return {"model": llm.model, "clips": clips}


def _bounded_score(value: Any) -> float | None:
    try:
        score = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(score):
        return None
    return max(0.0, min(10.0, score))


def _combined_virality_score(item: dict) -> float:
    """Use retention/shareability when available, with a safe legacy-score fallback."""
    weights = {
        "hook_score": 0.20,
        "value_score": 0.25,
        "clarity_score": 0.15,
        "retention_score": 0.25,
        "shareability_score": 0.15,
    }
    scores = {name: _bounded_score(item.get(name)) for name in weights}
    if all(score is not None for score in scores.values()):
        return round(sum(scores[name] * weight for name, weight in weights.items()), 2)
    return _bounded_score(item.get("overall_score")) or 0.0


def _repetition_ratio(text: str, n: int = 4) -> float:
    """Estimate repeated transcript loops without penalising recurring topic phrases.

    Repeated n-grams anywhere in a clip are too aggressive: ordinary speech often
    reuses phrases such as "building great products" across separate sentences.
    Instead, measure duplicated complete sentences and adjacent repeated loops.
    """
    tokens = re.findall(r"\w+", text.casefold(), flags=re.UNICODE)
    if len(tokens) < 4:
        return 0.0

    sentence_tokens = [
        tuple(re.findall(r"\w+", part.casefold(), flags=re.UNICODE)) for part in re.split(r"[.!?؟۔।]+", text)
    ]
    sentence_tokens = [part for part in sentence_tokens if len(part) >= 3]
    counts: dict[tuple[str, ...], int] = {}
    for sentence in sentence_tokens:
        counts[sentence] = counts.get(sentence, 0) + 1
    repeated_sentence_words = sum(len(sentence) for sentence, count in counts.items() if count > 1)
    sentence_ratio = repeated_sentence_words / max(1, sum(map(len, sentence_tokens)))

    # Catch unpunctuated Whisper loops (including a single repeated token).
    loop_words = 0
    for width in range(1, min(12, len(tokens) // 3) + 1):
        index = 0
        while index + width * 3 <= len(tokens):
            pattern = tokens[index : index + width]
            repeats = 1
            cursor = index + width
            while tokens[cursor : cursor + width] == pattern:
                repeats += 1
                cursor += width
            if repeats >= (2 if width >= 3 else 3):
                loop_words = max(loop_words, repeats * width)
                index = cursor
            else:
                index += 1
    loop_ratio = loop_words / len(tokens)
    return max(sentence_ratio, loop_ratio)


def _metadata_overlap(text: str, transcript_text: str) -> float:
    """Return the fraction of meaningful metadata words grounded in the spoken clip."""
    stop_words = {
        "about",
        "after",
        "again",
        "also",
        "been",
        "being",
        "from",
        "have",
        "into",
        "just",
        "like",
        "more",
        "most",
        "that",
        "their",
        "them",
        "then",
        "there",
        "these",
        "they",
        "this",
        "those",
        "through",
        "very",
        "what",
        "when",
        "where",
        "which",
        "while",
        "with",
        "would",
        "your",
        "you",
        "the",
        "and",
        "for",
        "are",
        "was",
        "were",
        "has",
        "had",
        "his",
        "her",
        "its",
        "our",
        "but",
        "not",
    }
    words = {
        word
        for word in re.findall(r"\w+", text.casefold(), flags=re.UNICODE)
        if len(word) > 2 and word not in stop_words
    }
    spoken = set(re.findall(r"\w+", transcript_text.casefold(), flags=re.UNICODE))
    if not words:
        return 1.0
    return len(words & spoken) / len(words)


def _extractive_copy(text: str, limit: int) -> str:
    """Create safe fallback copy from the actual transcript, never a model-invented summary."""
    value = re.sub(r"\s+", " ", text).strip()
    if len(value) <= limit:
        return value
    shortened = value[: limit + 1].rsplit(" ", 1)[0].rstrip(" ,;:-")
    # Prefer a complete sentence over a longer fragment when the caption limit is hit.
    sentence_ends = list(re.finditer(r"[.!?…](?:[\"'’”)]*)?(?=\s|$)", shortened))
    if sentence_ends:
        return shortened[: sentence_ends[-1].end()].strip()
    return shortened.rstrip(" ,;:-") + "…"


def _complete_caption(caption: str) -> str:
    """Remove a dangling final phrase from model-generated posting copy."""
    value = clean_caption(caption)
    if not value or re.search(r"[.!?…][\"'’”)]*$", value):
        return value
    sentence_ends = list(re.finditer(r"[.!?…](?:[\"'’”)]*)?(?=\s|$)", value))
    return value[: sentence_ends[-1].end()].strip() if sentence_ends else ""


def validate_clips(raw_clips: list[dict], transcript: dict, options: dict) -> list[dict]:
    """Snap to sentences, drop clips outside the length range or overlapping a better one."""
    min_s, max_s = float(options["min_seconds"]), float(options["max_seconds"])
    sentences = sorted(transcript["sentences"], key=lambda s: (s["start"], s["end"]))
    accepted: list[dict] = []
    for item in sorted(raw_clips, key=lambda c: _num(c.get("rank"), 999)):
        try:
            start, end = float(item["start_seconds"]), float(item["end_seconds"])
        except (KeyError, TypeError, ValueError):
            continue
        # Reject timestamps outside the actual transcript before snapping. Otherwise
        # an out-of-range suggestion can be pulled back onto unrelated final sentences.
        if start < float(sentences[0]["start"]) or end > float(sentences[-1]["end"]):
            continue
        start, end = snap(start, end, sentences, min_s, max_s)
        if not (min_s - 0.5 <= end - start <= max_s + MAX_SENTENCE_OVERRUN_SECONDS + 0.5):
            continue
        clip_transcript = excerpt(start, end, sentences)
        # Do not turn obvious Whisper repetition loops into apparently high-scoring clips.
        if _repetition_ratio(clip_transcript) > 0.28:
            continue
        if any(start < c["end_seconds"] and c["start_seconds"] < end for c in accepted):
            continue

        title = str(item.get("title", "")).strip()
        if not title:
            title = _extractive_copy(clip_transcript, 90).title() or f"Clip {len(accepted) + 1}"
        post_title = str(item.get("post_title", "")).strip() or title
        hashtags, caption = clean_hashtags(item.get("hashtags"), str(item.get("caption", "")))
        # A hashtag must contain words actually present in the selected speech.
        # Never publish unrelated model guesses such as #MyCar on an interview clip.
        hashtags = [tag for tag in hashtags if _metadata_overlap(tag.lstrip("#"), clip_transcript) >= 0.5]
        # Small local models can invent a story in the posting copy. Replace copy that
        # is not lexically supported by the selected speech with extractive text.
        if _metadata_overlap(title, clip_transcript) < 0.35:
            title = _extractive_copy(clip_transcript, 90).title() or f"Clip {len(accepted) + 1}"
        if _metadata_overlap(post_title, clip_transcript) < 0.35:
            post_title = title
        if _metadata_overlap(caption, clip_transcript) < 0.25:
            caption = _extractive_copy(clip_transcript, 197)
        # Lexical overlap alone accepts captions that stop mid-sentence.
        # Keep only complete caption sentences; if none remain, derive copy from the spoken transcript.
        caption = _complete_caption(caption) or _complete_caption(_extractive_copy(clip_transcript, 197))

        accepted.append(
            {
                "start_seconds": round(start, 3),
                "end_seconds": round(end, 3),
                "title": title or f"Clip {len(accepted) + 1}",
                "post_title": post_title[:100],
                "caption": clean_caption(caption) or clean_caption(_extractive_copy(clip_transcript, 197)),
                "hashtags": hashtags,
                "broll_queries": [
                    str(q).strip() for q in (item.get("broll_queries") or []) if str(q).strip()
                ][:8],
                "rationale": str(item.get("rationale", "")).strip(),
                "score": min(
                    8.5,
                    round(
                        _combined_virality_score(item)
                        * (1.0 - min(0.35, _repetition_ratio(clip_transcript))),
                        2,
                    ),
                ),
                # Preserve the uncapped model score for cross-window ranking. The
                # displayed score remains calibrated/capped for the UI.
                "_selection_score": _combined_virality_score(item),
                "transcript": clip_transcript,
            }
        )
        if len(accepted) == options["clip_count"]:
            break
    for rank, clip in enumerate(accepted, start=1):
        clip["rank"] = rank
    return accepted


_INCOMPLETE_CLAUSE_ENDINGS = {
    "a", "an", "the", "and", "or", "but", "because", "if", "when", "while",
    "that", "which", "who", "to", "of", "for", "with", "as", "than", "not",
    "is", "are", "was", "were", "be", "been", "being", "will", "would",
    "can", "could", "should", "do", "does", "did", "have", "has", "had",
    "in", "on", "at", "from", "by", "into", "about", "even",
}


def _ends_with_incomplete_clause(text: str) -> bool:
    """Catch transcript sentence boundaries that still leave the spoken clause unfinished."""
    words = re.findall(r"\w+", text.casefold(), flags=re.UNICODE)
    return bool(words and words[-1] in _INCOMPLETE_CLAUSE_ENDINGS)


def snap(start: float, end: float, sentences: list[dict], min_s: float, max_s: float) -> tuple[float, float]:
    """Snap to complete sentences, allowing a brief overrun rather than cutting speech."""
    if not sentences:
        return start, min(max(end, start + min_s), start + max_s)
    start = min(sentences, key=lambda s: abs(s["start"] - start))["start"]
    # Whisper sometimes splits a sentence across a pause. If a proposed clip starts
    # with a lowercase continuation and the preceding segment has no sentence-ending
    # punctuation, include that preceding segment so the clip does not open mid-thought.
    start_index = min(range(len(sentences)), key=lambda i: abs(float(sentences[i]["start"]) - start))
    if start_index > 0:
        previous = sentences[start_index - 1]
        current = sentences[start_index]
        previous_text = str(previous.get("text", "")).rstrip()
        current_text = str(current.get("text", "")).lstrip()
        previous_is_unfinished = not previous_text.endswith((".", "!", "?", "…"))
        starts_as_continuation = bool(current_text and current_text[0].islower())
        pause = float(current["start"]) - float(previous["end"])
        previous_word_count = len(re.findall(r"\w+", previous_text, flags=re.UNICODE))
        if (
            starts_as_continuation
            and previous_is_unfinished
            and previous_word_count >= 8
            and 0 <= pause <= 1.25
        ):
            start = float(previous["start"])
    requested_end = end
    # If the model's endpoint lands inside a sentence, prefer that sentence's
    # actual end. Choosing the nearest boundary can snap backwards to the
    # previous sentence and silently cut off the speaker mid-thought.
    containing_sentence = next(
        (
            sentence
            for sentence in sentences
            if float(sentence["start"]) < requested_end < float(sentence["end"])
        ),
        None,
    )
    if (
        containing_sentence is not None
        and float(containing_sentence["end"]) - start <= max_s + MAX_SENTENCE_OVERRUN_SECONDS
    ):
        end = float(containing_sentence["end"])
    else:
        end = min(sentences, key=lambda s: abs(s["end"] - requested_end))["end"]
    if end <= start:
        later = [s["end"] for s in sentences if s["end"] > start]
        end = later[0] if later else start + min_s
    if end - start < min_s:
        longer = [s["end"] for s in sentences if s["end"] >= start + min_s]
        if longer:
            end = min(longer)
        else:
            earlier = [s["start"] for s in sentences if s["start"] <= end - min_s]
            if earlier:
                start = max(earlier)
    # Whisper can mark a pause as a sentence boundary even when the speaker is
    # mid-clause (for example, "...even if your mind is not"). Continue through
    # following transcript segments until that clause is complete, but never exceed
    # the configured maximum plus the existing small sentence-completion allowance.
    included = [
        sentence
        for sentence in sentences
        if start - 0.01 <= float(sentence["start"]) and float(sentence["end"]) <= end + 0.01
    ]
    if included and _ends_with_incomplete_clause(str(included[-1].get("text", ""))):
        continuation = [
            sentence for sentence in sentences
            if float(sentence["start"]) >= end - 0.01 and float(sentence["end"]) > end + 0.01
        ]
        for sentence in continuation:
            candidate_end = float(sentence["end"])
            if candidate_end - start > max_s + MAX_SENTENCE_OVERRUN_SECONDS:
                break
            end = candidate_end
            if not _ends_with_incomplete_clause(str(sentence.get("text", ""))):
                break

    # When the model has chosen an endpoint near the target limit, finish the next
    # sentence if its boundary is within the small completion allowance.
    if requested_end - start >= max_s - 3:
        completion = [
            s["end"]
            for s in sentences
            if start + max_s < s["end"] <= start + max_s + MAX_SENTENCE_OVERRUN_SECONDS
        ]
        if completion:
            return start, min(completion)
    if end - start > max_s:
        fitting = [s["end"] for s in sentences if start < s["end"] <= start + max_s]
        if fitting and max(fitting) - start >= min_s:
            end = max(fitting)
        else:
            # No complete sentence fits the requested range; prefer the first
            # complete boundary within the allowance. Validation rejects longer clips.
            completion = [
                s["end"]
                for s in sentences
                if start + max_s < s["end"] <= start + max_s + MAX_SENTENCE_OVERRUN_SECONDS
            ]
            end = min(completion) if completion else end
    return start, end


def excerpt(start: float, end: float, sentences: list[dict]) -> str:
    return " ".join(s["text"] for s in sentences if s["start"] >= start - 0.01 and s["end"] <= end + 0.01)


_LENGTH_MARKER = re.compile(r"\s*\(\d+\s*(?:chars?|characters?|s|secs?|seconds?)\)\s*$", re.IGNORECASE)
_TRAILING_TAGS = re.compile(r"(?:\s*#[\w\u00C0-\uFFFF]+)+\s*$")


def clean_caption(caption: str) -> str:
    value = caption.strip()
    while (updated := _LENGTH_MARKER.sub("", value).strip()) != value:
        value = updated
    return re.sub(r"\s{2,}", " ", value)


def clean_hashtags(tags: Any, caption: str) -> tuple[list[str], str]:
    """Normalise hashtags and move any trailing hashtags out of the caption."""
    found = _TRAILING_TAGS.search(caption)
    extra = found.group(0).split() if found else []
    caption = caption[: found.start()].strip() if found else caption
    result: list[str] = []
    for tag in [*(tags if isinstance(tags, list) else []), *extra]:
        cleaned = "#" + re.sub(r"[^\w\u00C0-\uFFFF]", "", str(tag))
        if len(cleaned) > 1 and cleaned.lower() not in {t.lower() for t in result}:
            result.append(cleaned)
    return result[:10], caption


def _num(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _fmt(value: float) -> str:
    return f"{float(value):g}"
