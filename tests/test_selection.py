import pytest

from clipyyy.llm import LLMError
from clipyyy.selection import build_prompt, clean_caption, clean_hashtags, select_clips, snap, validate_clips

OPTIONS = {"clip_count": 3, "min_seconds": 15, "max_seconds": 30, "instructions": ""}


def raw(start, end, rank=1, **extra):
    return {
        "rank": rank,
        "start_seconds": start,
        "end_seconds": end,
        "title": f"t{rank}",
        "post_title": "p",
        "caption": "c",
        "hashtags": ["a"],
        "rationale": "r",
        "overall_score": 8,
        **extra,
    }


def test_snap_moves_to_sentence_boundaries(transcript):
    start, end = snap(6.3, 23.0, transcript["sentences"], 15, 30)
    assert start == 6.0
    assert end == pytest.approx(transcript["sentences"][3]["end"])


def test_snap_finishes_the_sentence_when_model_endpoint_is_inside_it():
    sentences = [
        {"start": 0.0, "end": 8.0, "text": "opening sentence"},
        {"start": 8.0, "end": 24.0, "text": "the speaker completes the full thought here"},
        {"start": 24.0, "end": 40.0, "text": "a separate next topic"},
    ]

    # 15s is closer to the previous boundary (8s) than the real sentence end (24s).
    # Snapping backwards would cut the speaker off; completion must win.
    start, end = snap(0.0, 15.0, sentences, 5.0, 30.0)

    assert start == 0.0
    assert end == 24.0


def test_snap_continues_when_transcript_boundary_leaves_clause_unfinished():
    sentences = [
        {
            "start": 20.52,
            "end": 48.52,
            "text": "The only thing that allows you to do that is discipline, even if your mind is not",
        },
        {
            "start": 48.52,
            "end": 72.66,
            "text": "there, right? So you do the discipline first and keep going until you see progress.",
        },
        {"start": 72.66, "end": 84.0, "text": "A separate point begins here."},
    ]

    start, end = snap(20.52, 48.52, sentences, 20.0, 60.0)

    assert start == 20.52
    assert end == 72.66


def test_validate_merges_adjacent_candidates_when_first_ends_mid_clause():
    transcript = {
        "sentences": [
            {
                "start": 20.52,
                "end": 48.52,
                "text": "The only thing that allows you to do that is discipline, even if your mind is not",
            },
            {
                "start": 48.52,
                "end": 72.66,
                "text": "there, right? So you do the discipline first and keep going until you see progress.",
            },
            {"start": 72.66, "end": 84.0, "text": "A separate point begins here."},
        ]
    }
    options = {**OPTIONS, "max_seconds": 60, "clip_count": 3}
    candidates = [
        raw(20.52, 48.52, 1, overall_score=8.0),
        raw(48.52, 72.66, 2, overall_score=7.0),
    ]

    clips = validate_clips(candidates, transcript, options)

    assert len(clips) == 1
    assert clips[0]["start_seconds"] == 20.52
    assert clips[0]["end_seconds"] == 72.66
    assert "even if your mind is not there" in clips[0]["transcript"]


def test_snap_extends_short_clip_to_minimum(transcript):
    start, end = snap(0.1, 5.0, transcript["sentences"], 15, 30)
    assert end - start >= 15


def test_snap_trims_long_clip_at_sentence_end(transcript):
    start, end = snap(0.0, 59.0, transcript["sentences"], 15, 30)
    assert end - start <= 38
    assert end in {s["end"] for s in transcript["sentences"]}


def test_validate_drops_overlaps_and_renumbers(transcript):
    clips = validate_clips([raw(0, 20, 1), raw(5, 25, 2), raw(36, 55, 3)], transcript, OPTIONS)
    assert [c["rank"] for c in clips] == [1, 2]
    assert clips[1]["start_seconds"] == 36.0
    assert clips[0]["transcript"].startswith("sentence 0")


def test_validate_respects_clip_count(transcript):
    options = {**OPTIONS, "clip_count": 1}
    assert len(validate_clips([raw(0, 20, 1), raw(36, 55, 2)], transcript, options)) == 1


def test_validate_uses_retention_and_shareability_in_virality_score(transcript):
    clip = raw(
        0,
        20,
        hook_score=8,
        value_score=9,
        clarity_score=8,
        retention_score=9,
        shareability_score=7,
    )

    result = validate_clips([clip], transcript, OPTIONS)

    assert result[0]["score"] == pytest.approx(8.35)


def test_validate_falls_back_to_legacy_overall_score_without_new_components(transcript):
    result = validate_clips([raw(0, 20)], transcript, OPTIONS)

    assert result[0]["score"] == 8.0


def test_validate_bounds_virality_component_scores(transcript):
    clip = raw(
        0,
        20,
        hook_score=12,
        value_score=9,
        clarity_score=8,
        retention_score=11,
        shareability_score=-2,
    )

    result = validate_clips([clip], transcript, OPTIONS)

    assert result[0]["score"] == pytest.approx(7.95)


def test_validate_skips_garbage(transcript):
    assert validate_clips([{"rank": 1, "start_seconds": "x"}], transcript, OPTIONS) == []


def test_validate_rejects_clip_that_extends_past_transcript_end():
    transcript = {
        "sentences": [
            {"start": 0.0, "end": 10.0, "text": "first"},
            {"start": 10.0, "end": 20.0, "text": "last"},
        ]
    }
    assert validate_clips([raw(20, 40)], transcript, OPTIONS) == []


def test_caption_and_hashtag_cleanup():
    assert clean_caption("Great point (87 chars)") == "Great point"
    tags, caption = clean_hashtags(
        ["growth", "#Startups", "#growth"],
        "Build things #founders #Startups",
    )
    assert caption == "Build things"
    assert tags == ["#growth", "#Startups", "#founders"]


def test_validate_removes_dangling_caption_fragment():
    transcript = {
        "sentences": [
            {"start": 0.0, "end": 8.0, "text": "Here's the point."},
            {"start": 8.0, "end": 20.0, "text": "I need to feel motivated to eat healthy."},
        ]
    }
    candidate = raw(
        0, 20, caption="Here's the point. I need to feel motivated to eat healthy. The"
    )

    result = validate_clips([candidate], transcript, OPTIONS)

    assert result[0]["caption"] == "Here's the point. I need to feel motivated to eat healthy."


def test_validate_uses_transcript_when_caption_has_no_complete_sentence(transcript):
    candidate = raw(0, 20, caption="The only thing that will")

    result = validate_clips([candidate], transcript, OPTIONS)

    assert result[0]["caption"].endswith((".", "!", "?", "…"))


def test_prompt_requests_retention_and_shareability_scores(transcript):
    system, _ = build_prompt({"title": "Talk"}, transcript, OPTIONS)

    assert "retention_score" in system
    assert "shareability_score" in system
    assert "25% retention" in system


def test_prompt_includes_options_and_instructions(transcript):
    system, user = build_prompt(
        {"title": "Talk", "uploader": "Ann", "duration_seconds": 60},
        transcript,
        {**OPTIONS, "instructions": "End captions with 'Follow for more'"},
    )
    assert "exactly 3" in user and "target 15–38 seconds" in system
    assert "Follow for more" in system
    assert "[0.0-" in user and "Talk by Ann" in user


class FakeLLM:
    model = "fake"

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = 0
        self.prompts = []
        self.schemas = []

    def complete_json(self, system, user, schema, name):
        self.calls += 1
        self.prompts.append((system, user))
        self.schemas.append(schema)
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def test_select_clips_retries_until_valid(transcript):
    llm = FakeLLM([LLMError("boom"), {"clips": [{"rank": 1}]}, {"clips": [raw(0, 20)]}])
    result = select_clips(llm, {"title": "x"}, transcript, {**OPTIONS, "clip_count": 1})
    assert llm.calls == 3
    assert result["model"] == "fake" and len(result["clips"]) == 1


def test_select_clips_without_speech_fails():
    with pytest.raises(ValueError, match="No speech"):
        select_clips(FakeLLM([]), {}, {"sentences": []}, OPTIONS)


def test_long_transcript_is_analysed_in_multiple_windows():
    transcript = {
        "language": "en",
        "sentences": [
            {"start": 0.0, "end": 10.0, "text": "opening sentence"},
            {"start": 10.0, "end": 20.0, "text": "first useful point"},
            {"start": 20.0, "end": 30.0, "text": "first payoff"},
            {"start": 1100.0, "end": 1110.0, "text": "second opening"},
            {"start": 1110.0, "end": 1120.0, "text": "second useful point"},
            {"start": 1120.0, "end": 1130.0, "text": "second payoff"},
        ],
    }
    options = {**OPTIONS, "clip_count": 2}
    llm = FakeLLM(
        [
            {"clips": [raw(0, 20, overall_score=8.5)]},
            {"clips": [raw(1100, 1120, overall_score=9.0)]},
        ]
    )

    result = select_clips(llm, {"title": "Long talk", "duration_seconds": 1200}, transcript, options)

    assert llm.calls == 2
    assert len(result["clips"]) == 2
    assert result["clips"][0]["start_seconds"] == 1100.0
    assert result["clips"][1]["start_seconds"] == 0.0
    assert all("Select exactly 2 non-overlapping clips" in system for system, _ in llm.prompts)


def test_long_local_selection_distributes_candidates_across_windows():
    transcript = {
        "language": "en",
        "sentences": [
            {"start": float(i * 800), "end": float(i * 800 + 10), "text": f"topic {i}"} for i in range(5)
        ],
    }
    llm = FakeLLM([{"clips": []} for _ in range(4)])
    llm.provider = type("LocalProvider", (), {"local": True})()

    with pytest.raises(ValueError, match="Clip selection failed"):
        select_clips(llm, {"title": "Long talk"}, transcript, OPTIONS)

    # Five sparse transcript points fit into four 18-minute windows with 45s overlap.
    assert llm.calls == 4
    assert all("Return up to 2 distinct non-overlapping clips" in system for system, _ in llm.prompts)


def test_selection_does_not_retry_non_retryable_llm_failure(transcript):
    error = LLMError("local model timed out", retryable=False)
    llm = FakeLLM([error, {"clips": [raw(0, 20)]}])
    with pytest.raises(ValueError, match="local model timed out"):
        select_clips(llm, {"title": "x"}, transcript, OPTIONS)
    assert llm.calls == 1


def test_local_model_timeout_aborts_all_remaining_windows():
    transcript = {
        "language": "en",
        "sentences": [
            {"start": 0.0, "end": 10.0, "text": "first window"},
            {"start": 800.0, "end": 810.0, "text": "later window"},
        ],
    }
    llm = FakeLLM(
        [
            LLMError("local model timed out", retryable=False),
            {"clips": [raw(800, 810)]},
        ]
    )
    with pytest.raises(ValueError, match="local model timed out"):
        select_clips(llm, {"title": "Long talk"}, transcript, OPTIONS)
    assert llm.calls == 1


def test_local_model_invalid_output_is_not_retried(transcript):
    llm = FakeLLM([{"clips": [{"rank": 1}]}])
    llm.provider = type("LocalProvider", (), {"local": True})()

    with pytest.raises(ValueError, match="Clip selection failed"):
        select_clips(llm, {"title": "x"}, transcript, OPTIONS)

    assert llm.calls == 1


def test_snap_finishes_next_sentence_when_target_is_reached():
    sentences = [
        {"start": 0.0, "end": 10.0, "text": "first sentence"},
        {"start": 10.0, "end": 20.0, "text": "second sentence"},
        {"start": 20.0, "end": 29.5, "text": "third sentence continues"},
        {"start": 29.5, "end": 36.0, "text": "final thought completes here."},
        {"start": 36.0, "end": 42.0, "text": "next topic"},
    ]

    start, end = snap(0.0, 29.0, sentences, 15.0, 30.0)

    assert start == 0.0
    assert end == 36.0


def test_validate_allows_small_sentence_completion_overrun():
    transcript = {
        "sentences": [
            {"start": 0.0, "end": 18.0, "text": "opening and setup"},
            {"start": 18.0, "end": 36.0, "text": "complete final thought."},
        ]
    }

    clips = validate_clips([raw(0.0, 30.0)], transcript, OPTIONS)

    assert len(clips) == 1
    assert clips[0]["end_seconds"] == 36.0


def test_hosted_long_selection_refills_missing_clips_from_unused_sentences():
    transcript = {
        "language": "en",
        "sentences": [
            {"start": 0.0, "end": 10.0, "text": "first opening"},
            {"start": 10.0, "end": 20.0, "text": "first payoff"},
            {"start": 20.0, "end": 30.0, "text": "second opening"},
            {"start": 30.0, "end": 40.0, "text": "second payoff"},
            {"start": 1100.0, "end": 1110.0, "text": "distant opening"},
            {"start": 1110.0, "end": 1120.0, "text": "distant payoff"},
        ],
    }
    options = {**OPTIONS, "clip_count": 2}
    llm = FakeLLM(
        [
            {"clips": [raw(0, 20, 1)]},
            {"clips": []},
            {"clips": []},
            {"clips": []},
            {"clips": [raw(20, 40, 1)]},
        ]
    )

    result = select_clips(llm, {"title": "Long talk"}, transcript, options)

    assert len(result["clips"]) == 2
    assert {clip["start_seconds"] for clip in result["clips"]} == {0.0, 20.0}
    assert llm.calls == 5


def test_hosted_single_window_selection_refills_missing_clips():
    transcript = {
        "language": "en",
        "sentences": [
            {"start": float(i * 10), "end": float((i + 1) * 10), "text": f"topic sentence {i}"}
            for i in range(12)
        ],
    }
    llm = FakeLLM(
        [
            {"clips": [raw(0, 20, 1), raw(30, 50, 2)]},
            {"clips": [raw(60, 80, 1)]},
        ]
    )

    result = select_clips(llm, {"title": "Podcast", "duration_seconds": 120}, transcript, OPTIONS)

    assert len(result["clips"]) == 3
    assert {clip["start_seconds"] for clip in result["clips"]} == {0.0, 30.0, 60.0}
    assert llm.calls == 2
    assert "Find additional moments only" in llm.prompts[1][1]


def test_campaign_brief_is_added_as_high_priority_selection_guidance(transcript):
    system, _ = build_prompt(
        {"title": "Anime source", "duration_seconds": 60},
        transcript,
        {
            **OPTIONS,
            "campaign_mode": True,
            "campaign_brief": "Use emotional anime scenes. Show English lyrics.",
        },
    )
    assert "CAMPAIGN REQUIREMENTS (highest priority)" in system
    assert "Use emotional anime scenes. Show English lyrics." in system
    assert "hard creative constraints" in system


def test_campaign_brief_is_ignored_when_campaign_mode_is_off(transcript):
    system, _ = build_prompt(
        {"title": "Talk", "duration_seconds": 60},
        transcript,
        {**OPTIONS, "campaign_mode": False, "campaign_brief": "Use anime scenes."},
    )
    assert "CAMPAIGN REQUIREMENTS" not in system


def test_validate_rejects_transcript_with_repeated_whisper_loop():
    repeated = "This is the same sentence repeated again"
    transcript = {
        "sentences": [{"start": float(i * 4), "end": float((i + 1) * 4), "text": repeated} for i in range(5)]
    }

    assert validate_clips([raw(0, 20)], transcript, OPTIONS) == []


def test_validate_replaces_ungrounded_model_metadata_with_spoken_words():
    transcript = {
        "sentences": [
            {"start": 0.0, "end": 10.0, "text": "He has become a new Ashotra in the world."},
            {"start": 10.0, "end": 20.0, "text": "It will be like that for everyone."},
        ]
    }
    candidate = raw(
        0,
        20,
        title="Introduction to Ashotra's Background and Achievements",
        post_title="The Inspiring Story of His Success",
    )
    candidate["caption"] = (
        "This clip introduces the main character, highlighting his background, qualities and achievements."
    )

    result = validate_clips([candidate], transcript, OPTIONS)

    assert len(result) == 1
    assert "Ashotra" in result[0]["title"]
    assert result[0]["post_title"] == result[0]["title"]
    assert result[0]["caption"] == (
        "He has become a new Ashotra in the world. It will be like that for everyone."
    )


def test_validate_caps_unverified_model_scores_below_perfect():
    transcript = {
        "sentences": [
            {"start": 0.0, "end": 10.0, "text": "This is a useful complete thought."},
            {"start": 10.0, "end": 20.0, "text": "It explains the point clearly."},
        ]
    }

    result = validate_clips([raw(0, 20, overall_score=10)], transcript, OPTIONS)

    assert result[0]["score"] == 8.5


def test_repeated_topic_phrases_across_sentences_are_not_treated_as_whisper_loops():
    transcript = {
        "sentences": [
            {
                "start": float(i * 6),
                "end": float((i + 1) * 6),
                "text": f"sentence {i} talks about building great products today.",
            }
            for i in range(10)
        ]
    }

    clips = validate_clips([raw(0, 20)], transcript, OPTIONS)

    assert len(clips) == 1
    assert clips[0]["transcript"].startswith("sentence 0")


def test_repeated_unpunctuated_whisper_loop_is_rejected():
    transcript = {"sentences": [{"start": 0.0, "end": 20.0, "text": "हाँ हाँ हाँ हाँ हाँ हाँ हाँ हाँ हाँ हाँ"}]}

    assert validate_clips([raw(0, 20)], transcript, OPTIONS) == []


def test_validate_rejects_repeated_hindi_sentence_loop():
    transcript = {"sentences": [{"start": 0.0, "end": 20.0, "text": "यह बहुत सुंदर नाम है। यह बहुत सुंदर नाम है।"}]}

    assert validate_clips([raw(0, 20)], transcript, OPTIONS) == []


def test_validate_removes_hashtags_not_grounded_in_spoken_words():
    transcript = {
        "sentences": [
            {"start": 0.0, "end": 10.0, "text": "Discipline creates consistent habits every day."},
            {"start": 10.0, "end": 20.0, "text": "Small habits build lasting progress."},
        ]
    }
    candidate = raw(0, 20, hashtags=["#MyCar", "#discipline"])

    result = validate_clips([candidate], transcript, OPTIONS)

    assert len(result) == 1
    assert result[0]["hashtags"] == ["#discipline"]


class LocalFakeLLM(FakeLLM):
    provider = type("LocalProvider", (), {"local": True})()


def test_local_selection_uses_compact_schema_and_transcript_copy(transcript):
    llm = LocalFakeLLM(
        [{"clips": [{"rank": 1, "start_seconds": 0, "end_seconds": 20, "overall_score": 8.0}]}]
    )

    result = select_clips(
        llm, {"title": "Talk", "duration_seconds": 60}, transcript, {**OPTIONS, "clip_count": 1}
    )

    assert llm.calls == 1
    assert "Return up to 1 distinct non-overlapping clips" in llm.prompts[0][0]
    assert "post_title" not in str(llm.schemas[0])
    assert result["clips"][0]["title"]
    assert result["clips"][0]["post_title"]
    assert result["clips"][0]["caption"]
    assert "sentence" in result["clips"][0]["caption"]


def test_local_selection_discards_unsolicited_model_posting_copy():
    transcript = {
        "language": "en",
        "sentences": [
            {
                "start": 0.0,
                "end": 10.0,
                "text": "The first complete thought explains why progress creates motivation.",
            },
            {
                "start": 10.0,
                "end": 20.0,
                "text": "Consistent action makes the next step easier.",
            },
        ],
    }
    llm = LocalFakeLLM(
        [
            {
                "clips": [
                    {
                        "rank": 1,
                        "start_seconds": 0,
                        "end_seconds": 20,
                        "overall_score": 8.0,
                        "title": "Unrelated model-generated title",
                        "post_title": "Unrelated post title",
                        "caption": "The opening phrase. That you watched it.",
                    }
                ]
            }
        ]
    )

    result = select_clips(
        llm,
        {"title": "Talk", "duration_seconds": 20},
        transcript,
        {**OPTIONS, "clip_count": 1},
    )

    clip = result["clips"][0]
    assert clip["caption"] == (
        "The first complete thought explains why progress creates motivation. "
        "Consistent action makes the next step easier."
    )
    assert "Unrelated" not in clip["title"]
    assert clip["post_title"] == clip["title"]


def test_local_refill_requests_a_shortlist_when_only_one_clip_is_missing():
    transcript = {
        "language": "en",
        "sentences": [
            {
                "start": float(i * 10),
                "end": float((i + 1) * 10),
                "text": f"Complete topic sentence number {i}.",
            }
            for i in range(6)
        ],
    }
    llm = LocalFakeLLM(
        [
            {
                "clips": [
                    {"rank": 1, "start_seconds": 0, "end_seconds": 20, "overall_score": 8.0},
                    {"rank": 2, "start_seconds": 30, "end_seconds": 50, "overall_score": 7.5},
                ]
            },
            {"clips": []},
        ]
    )

    select_clips(
        llm,
        {"title": "Talk", "duration_seconds": 60},
        transcript,
        OPTIONS,
    )

    assert llm.calls == 2
    assert "Return up to 2 distinct non-overlapping clips" in llm.prompts[1][0]


def test_local_campaign_selection_keeps_campaign_requirements(transcript):
    llm = LocalFakeLLM([{"clips": [raw(0, 20)]}])
    options = {
        **OPTIONS,
        "clip_count": 1,
        "campaign_mode": True,
        "campaign_brief": "Use only emotional scenes and preserve the campaign message.",
    }

    result = select_clips(llm, {"title": "Campaign"}, transcript, options)

    assert len(result["clips"]) == 1
    assert "CAMPAIGN REQUIREMENTS (highest priority)" in llm.prompts[0][0]
    assert "post_title" in str(llm.schemas[0])


def test_local_selection_refills_once_from_unselected_transcript():
    transcript = {
        "language": "en",
        "sentences": [
            {
                "start": float(i * 10),
                "end": float((i + 1) * 10),
                "text": f"Complete topic sentence number {i}.",
            }
            for i in range(8)
        ],
    }
    llm = LocalFakeLLM(
        [
            {"clips": [{"rank": 1, "start_seconds": 0, "end_seconds": 20, "overall_score": 8.0}]},
            {"clips": [{"rank": 1, "start_seconds": 40, "end_seconds": 60, "overall_score": 7.5}]},
        ]
    )

    result = select_clips(
        llm, {"title": "Talk", "duration_seconds": 80}, transcript, OPTIONS
    )

    assert llm.calls == 2
    assert len(result["clips"]) == 2
    assert {clip["start_seconds"] for clip in result["clips"]} == {0.0, 40.0}
    assert "Find additional moments only" in llm.prompts[1][1]
    assert "0.0-20.0s" in llm.prompts[1][1]
    assert "Complete topic sentence number 0." not in llm.prompts[1][1]




def test_snap_moves_clip_start_back_to_include_lowercase_sentence_continuation():
    sentences = [
        {
            "start": 23.24,
            "end": 34.10,
            "text": (
                "The issue is that you get excited by one inspirational video "
                "but then two hours later you forget"
            ),
        },
        {"start": 34.10, "end": 34.96, "text": "that you watched it."},
        {
            "start": 35.34,
            "end": 38.86,
            "text": "Motivation is not gonna allow you to put one step in front of the other.",
        },
        {
            "start": 39.06,
            "end": 48.52,
            "text": "The only thing that allows you to do that is discipline even if your mind is not",
        },
        {"start": 48.52, "end": 51.02, "text": "there, right? So you do the discipline first."},
        {
            "start": 51.36,
            "end": 60.24,
            "text": "Through the crap, one week in, two weeks in, you see results.",
        },
    ]

    start, end = snap(34.10, 60.24, sentences, 20.0, 60.0)

    assert start == 23.24
    assert end == 60.24


def test_snap_does_not_move_start_back_after_a_complete_previous_sentence():
    sentences = [
        {"start": 20.0, "end": 30.0, "text": "The previous thought is complete."},
        {"start": 30.0, "end": 31.0, "text": "and this is a separate stylistic sentence."},
        {"start": 31.2, "end": 52.0, "text": "The rest of this clip explains the point in full."},
    ]

    start, _ = snap(30.0, 52.0, sentences, 15.0, 30.0)

    assert start == 30.0


def test_validate_repairs_clip_that_begins_mid_sentence_continuation():
    transcript = {
        "sentences": [
            {
                "start": 23.24,
                "end": 34.10,
                "text": (
                    "The issue is that you get excited by one inspirational video "
                    "but then two hours later you forget"
                ),
            },
            {"start": 34.10, "end": 34.96, "text": "that you watched it."},
            {
                "start": 35.34,
                "end": 38.86,
                "text": "Motivation is not gonna allow you to put one step in front of the other.",
            },
            {
                "start": 39.06,
                "end": 48.52,
                "text": "The only thing that allows you to do that is discipline even if your mind is not",
            },
            {"start": 48.52, "end": 51.02, "text": "there, right? So you do the discipline first."},
            {
                "start": 51.36,
                "end": 60.24,
                "text": "Through the crap, one week in, two weeks in, you see results.",
            },
        ]
    }
    options = {**OPTIONS, "min_seconds": 20, "max_seconds": 60, "clip_count": 3}

    clips = validate_clips([raw(34.10, 60.24)], transcript, options)

    assert len(clips) == 1
    assert clips[0]["start_seconds"] == 23.24
    assert clips[0]["transcript"].startswith("The issue is that you get excited")
