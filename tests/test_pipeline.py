import json
from pathlib import Path

from clipyyy import db, pipeline


def test_failed_run_resumes_from_failed_stage(monkeypatch):
    calls = []
    fail = {"plan": True}

    def make(name):
        def fn(ctx):
            calls.append(name)
            if fail.get(name):
                raise RuntimeError("kaboom")
            return {"stage": name}

        return fn

    monkeypatch.setattr(
        pipeline, "STAGES", [(n, n, make(n)) for n in ("download", "transcribe", "plan", "render")]
    )
    monkeypatch.setattr(pipeline, "STAGE_NAMES", ["download", "transcribe", "plan", "render"])
    run = db.create_run("file.mp4", pipeline.ClipOptions().model_dump(), status="running")

    pipeline.execute(run)
    failed = db.get_run(run["id"])
    assert failed["status"] == "failed" and failed["error"] == "plan: kaboom"
    assert calls == ["download", "transcribe", "plan"]

    fail["plan"] = False
    pipeline.retry(run["id"])
    assert db.claim_next_run()["id"] == run["id"]
    pipeline.execute(db.get_run(run["id"]))
    assert calls[3:] == ["plan", "render"]
    assert db.get_run(run["id"])["status"] == "completed"
    assert {s["name"]: s["status"] for s in db.list_stages(run["id"])}["render"] == "done"

    pipeline.retry(run["id"], from_stage="plan")
    db.update_run(run["id"], status="running")
    pipeline.execute(db.get_run(run["id"]))
    assert calls[5:] == ["plan", "render"]


def test_run_next_marks_unhandled_worker_crashes_as_failed(monkeypatch):
    run = db.create_run("file.mp4", pipeline.ClipOptions().model_dump())

    def crash_during_transcribe(claimed_run):
        db.update_run(claimed_run["id"], current_stage="transcribe")
        db.set_stage(claimed_run["id"], "transcribe", "running")
        raise RuntimeError("cached transcript JSON is invalid")

    monkeypatch.setattr(pipeline, "execute", crash_during_transcribe)

    assert pipeline.run_next() == run["id"]

    failed = db.get_run(run["id"])
    assert failed["status"] == "failed"
    assert failed["current_stage"] is None
    assert failed["claimed_by"] is None
    assert failed["error"] == "transcribe: cached transcript JSON is invalid"
    stage = {item["name"]: item for item in db.list_stages(run["id"])}["transcribe"]
    assert stage["status"] == "failed"
    assert stage["error"] == "cached transcript JSON is invalid"


def test_options_validation():
    import pytest

    with pytest.raises(ValueError):
        pipeline.ClipOptions(min_seconds=50, max_seconds=52)
    assert pipeline.ClipOptions().aspect_ratio == "9:16"


def test_requeue_only_touches_runs_of_dead_processes():
    import os

    mine = db.create_run("a.mp4", {}, status="running")  # claimed by this (live) process
    orphan = db.create_run("b.mp4", {}, status="running")
    db.update_run(orphan["id"], claimed_by=2**22 + 12345)  # no such pid
    db.update_run(mine["id"], claimed_by=os.getppid())
    db.requeue_interrupted_runs()
    assert db.get_run(mine["id"])["status"] == "running"
    assert db.get_run(orphan["id"])["status"] == "queued"


def test_pipeline_renders_real_uploaded_mp4_through_export_stages(tmp_path, monkeypatch, transcript):
    import pytest

    from clipyyy.media import find_ffmpeg, has_audio, probe, run_ffmpeg

    if not find_ffmpeg().ffmpeg:
        pytest.skip("needs ffmpeg")

    source = tmp_path / "uploaded-source.mp4"
    run_ffmpeg(
        [
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=1280x720:rate=30:duration=20",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=20",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-c:a",
            "aac",
            "-shortest",
            str(source),
        ]
    )

    selected_clip = {
        "rank": 1,
        "start_seconds": 2.0,
        "end_seconds": 12.0,
        "duration_seconds": 10.0,
        "title": "Synthetic highlight",
        "post_title": "Synthetic highlight",
        "caption": "A useful point.",
        "hashtags": ["#demo"],
        "rationale": "A complete test moment",
        "score": 8.0,
        "transcript": "A useful point about building products.",
        "broll_queries": ["technology"],
    }

    def fake_transcribe(ctx):
        return transcript

    def fake_select(ctx):
        return {"model": "test", "clips": [selected_clip]}

    stages = [
        (name, label, fake_transcribe if name == "transcribe" else fake_select if name == "select" else fn)
        for name, label, fn in pipeline.STAGES
    ]
    monkeypatch.setattr(pipeline, "STAGES", stages)
    run_root = tmp_path / "runs" / "real-media-e2e"
    monkeypatch.setattr(pipeline, "run_dir", lambda run_id: run_root)

    import httpx

    from clipyyy import broll

    video = {
        "id": 42,
        "duration": 8.0,
        "url": "https://example.test/video.mp4",
        "author": "Test creator",
        "page": "https://example.test/video",
    }
    monkeypatch.setattr(broll, "_find", lambda *args: video)

    def fail_after_partial_download(url, path):
        path.write_bytes(b"partial video data")
        raise httpx.ReadTimeout("download timed out")

    monkeypatch.setattr(broll, "_download", fail_after_partial_download)
    monkeypatch.setattr(
        pipeline, "get_setting", lambda key: "test-api-key" if key == "pexels_api_key" else ""
    )

    options = pipeline.ClipOptions(
        clip_count=1,
        min_seconds=5,
        max_seconds=10,
        aspect_ratio="9:16",
        captions=True,
        face_tracking=False,
        broll=True,
    ).model_dump()
    run = db.create_run(str(source), options)

    pipeline.execute(run)

    broll_result = json.loads((run_root / "work" / "broll.json").read_text(encoding="utf-8"))
    fallback_windows = [
        window
        for clip in broll_result["clips"]
        for window in clip["windows"]
        if window.get("note") == "B-roll download failed"
    ]
    assert len(fallback_windows) >= 1
    assert all(window["type"] == "speaker" for window in fallback_windows)
    assert not list((run_root / "work").glob("broll-*.mp4"))

    completed = db.get_run(run["id"])
    clips = db.list_clips(run["id"])
    assert completed["status"] == "completed", completed.get("error")
    assert len(clips) == 1
    assert clips[0]["status"] == "ready", clips[0].get("error")
    output = Path(clips[0]["file_path"])
    assert output.is_file() and output.stat().st_size > 1024
    width, height, duration = probe(output)
    assert (width, height) == (1080, 1920)
    assert abs(duration - 10.0) < 0.5
    assert has_audio(output)
    assert (output.with_suffix(".jpg")).is_file()
    assert {stage["name"]: stage["status"] for stage in db.list_stages(run["id"])}["render"] == "done"


def test_campaign_selection_uses_local_ollama_without_cloud_fallback(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from clipyyy import campaign, llm, vision

    local_llm = SimpleNamespace(provider=SimpleNamespace(local=True), model="qwen2.5vl:3b")
    monkeypatch.setattr(llm, "get_llm", lambda model=None: local_llm)
    monkeypatch.setattr(pipeline, "get_setting", lambda key: "")
    monkeypatch.setattr(
        campaign,
        "parse_campaign_brief",
        lambda client, brief: {
            "campaign_name": "Local campaign",
            "output_count": 1,
            "target_duration_seconds": 8,
        },
    )
    monkeypatch.setattr(
        vision,
        "analyze_campaign_video",
        lambda *args: {
            "frames": [
                {"timestamp": 1.0, "description": "opening scene", "mood": "calm", "subjects": "person"},
                {"timestamp": 5.0, "description": "action scene", "mood": "energetic", "subjects": "person"},
                {"timestamp": 9.0, "description": "closing scene", "mood": "hopeful", "subjects": "person"},
            ]
        },
    )
    monkeypatch.setattr(
        campaign,
        "build_montage_plan",
        lambda *args, **kwargs: [
            {
                "rank": 1,
                "title": "Local edit",
                "shots": [{"source_index": 0, "start_seconds": 1.0, "end_seconds": 3.0}],
            }
        ],
    )

    source = {
        "title": "Source video",
        "duration_seconds": 12.0,
        "video_path": str(tmp_path / "source.mp4"),
    }
    ctx = pipeline.Context(
        run_id="local-campaign-test",
        source="source.mp4",
        options=pipeline.ClipOptions(
            campaign_mode=True,
            campaign_brief="Make a hopeful campaign edit",
        ).model_dump(),
        work_dir=tmp_path,
        out_dir=tmp_path / "clips",
        state={"download": {"title": "Source video", "sources": [source]}},
    )

    result = pipeline.stage_select(ctx)

    assert result["campaign_plan"]["campaign_name"] == "Local campaign"
    assert result["clips"][0]["title"] == "Local edit"
    assert result["clips"][0]["campaign_shots"][0]["source_index"] == 0


def test_campaign_options_preserve_creative_settings():
    options = pipeline.ClipOptions(
        campaign_mode=True,
        campaign_lyrics_style="karaoke",
        campaign_hook_text="Stay until the end",
        include_campaign_hook=True,
    ).model_dump()
    assert options["campaign_lyrics_style"] == "karaoke"
    assert options["campaign_hook_text"] == "Stay until the end"
    assert options["include_campaign_hook"] is True


def test_campaign_transcribe_skips_source_videos_for_manual_dialogue():
    ctx = pipeline.Context(
        run_id="campaign-manual-dialogue-test",
        source="[]",
        options=pipeline.ClipOptions(campaign_mode=True).model_dump(),
        work_dir=Path("unused-work"),
        out_dir=Path("unused-out"),
        state={"download": {"sources": [{"video_path": "unused.mp4"}]}},
    )

    result = pipeline.stage_transcribe(ctx)

    assert result == {"language": "campaign", "sources": []}


def test_filler_removal_option_is_off_by_default_and_preserved():
    options = pipeline.ClipOptions().model_dump()
    assert options["remove_filler_words"] is False
    assert pipeline.ClipOptions(remove_filler_words=True).model_dump()["remove_filler_words"] is True


def _campaign_edit_fixture(tmp_path, run_id):
    run_root = tmp_path / run_id
    work_dir = run_root / "work"
    work_dir.mkdir(parents=True)
    shots = [
        {"source_index": 0, "start_seconds": 0.0, "end_seconds": 2.5, "reason": "opening"},
        {"source_index": 0, "start_seconds": 3.0, "end_seconds": 5.5, "reason": "build"},
        {"source_index": 0, "start_seconds": 6.0, "end_seconds": 8.5, "reason": "payoff"},
    ]
    source_data = {
        "sources": [
            {
                "title": "Campaign footage",
                "duration_seconds": 40.0,
                "video_path": str(tmp_path / "source.mp4"),
            }
        ]
    }
    edit = {"rank": 1, "title": "Campaign cut", "shots": shots}
    selection = {
        "campaign_plan": {"target_duration_seconds": 10.0},
        "campaign_edits": [edit],
        "campaign_original_edits": [edit],
        "clips": [
            {
                "rank": 1,
                "start_seconds": 0.0,
                "end_seconds": 7.5,
                "duration_seconds": 7.5,
                "campaign_shots": shots,
            }
        ],
    }
    (work_dir / "download.json").write_text(json.dumps(source_data), encoding="utf-8")
    (work_dir / "select.json").write_text(json.dumps(selection), encoding="utf-8")
    return run_root, selection, edit


def test_campaign_shot_edits_rebuild_cached_montage_and_keep_ai_reset(tmp_path, monkeypatch):
    run = db.create_run("campaign", {"campaign_mode": True}, status="completed")
    run_root, original_selection, original_edit = _campaign_edit_fixture(tmp_path, run["id"])
    monkeypatch.setattr(pipeline, "run_dir", lambda run_id: run_root)
    calls = []

    def fake_render(source, selection, work_dir, out_dir, options):
        calls.append((selection, options["reuse_campaign_montage"]))
        return {
            "renders": [
                {
                    "rank": 1,
                    "status": "ready",
                    "file_path": str(tmp_path / "campaign.mp4"),
                    "width": 1080,
                    "height": 1920,
                    "duration_seconds": 10.0,
                }
            ]
        }

    from clipyyy import render

    monkeypatch.setattr(render, "render_campaign_montages", fake_render)
    edited = {
        "rank": 1,
        "title": "Campaign cut",
        "shots": [
            original_edit["shots"][1],
            original_edit["shots"][0],
            original_edit["shots"][2],
        ],
    }

    result = pipeline.update_campaign_montage(run["id"], [edited])

    saved = json.loads((run_root / "work" / "select.json").read_text(encoding="utf-8"))
    assert result["renders"][0]["status"] == "ready"
    assert [shot["start_seconds"] for shot in saved["campaign_edits"][0]["shots"]] == [3.0, 0.0, 6.0]
    assert saved["campaign_original_edits"] == original_selection["campaign_original_edits"]
    assert calls[0][1] is False
    assert db.get_run(run["id"])["status"] == "completed"

    pipeline.rerender_campaign(run["id"])
    assert calls[1][1] is True


def test_campaign_shot_edit_rejects_invalid_ranges_without_overwriting_plan(tmp_path, monkeypatch):
    run = db.create_run("campaign", {"campaign_mode": True}, status="completed")
    run_root, original_selection, original_edit = _campaign_edit_fixture(tmp_path, run["id"])
    monkeypatch.setattr(pipeline, "run_dir", lambda run_id: run_root)
    invalid = {
        "rank": 1,
        "title": "Campaign cut",
        "shots": [
            {**original_edit["shots"][0], "source_index": 4},
            original_edit["shots"][1],
            original_edit["shots"][2],
        ],
    }

    import pytest

    with pytest.raises(ValueError, match="unknown source"):
        pipeline.update_campaign_montage(run["id"], [invalid])

    saved = json.loads((run_root / "work" / "select.json").read_text(encoding="utf-8"))
    assert saved["campaign_edits"] == original_selection["campaign_edits"]
    assert db.get_run(run["id"])["status"] == "completed"


def test_campaign_shot_edit_requires_three_valid_shots(tmp_path, monkeypatch):
    run = db.create_run("campaign", {"campaign_mode": True}, status="completed")
    run_root, _, original_edit = _campaign_edit_fixture(tmp_path, run["id"])
    monkeypatch.setattr(pipeline, "run_dir", lambda run_id: run_root)
    invalid = {"rank": 1, "title": "Campaign cut", "shots": original_edit["shots"][:2]}

    import pytest

    with pytest.raises(ValueError, match="at least 3 shots"):
        pipeline.update_campaign_montage(run["id"], [invalid])


def test_campaign_camera_motion_is_enabled_by_default_and_can_be_disabled():
    assert pipeline.ClipOptions(campaign_mode=True).campaign_camera_motion is True
    options = pipeline.ClipOptions(campaign_mode=True, campaign_camera_motion=False)
    assert options.campaign_camera_motion is False


def test_campaign_lyric_draft_groups_words_and_offsets_to_selected_music():
    cues_text, cues = pipeline._campaign_lyric_draft(
        [
            {"word": "We", "start": 10.0, "end": 10.2},
            {"word": "rise", "start": 10.25, "end": 10.6},
            {"word": "together", "start": 11.0, "end": 11.6},
            {"word": "outside", "start": 30.0, "end": 30.4},
        ],
        music_start=10.0,
        target_seconds=8.0,
    )

    assert cues_text.startswith("[00:10.00] We rise together")
    assert cues == [{"text": "We rise together", "start_seconds": 0.0, "end_seconds": 1.6}]


def test_campaign_selection_keeps_creator_lyrics_and_uses_whisper_timing_cues(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from clipyyy import campaign, llm, render, vision

    local_llm = SimpleNamespace(provider=SimpleNamespace(local=True), model="qwen2.5vl:3b")
    monkeypatch.setattr(llm, "get_llm", lambda model=None: local_llm)
    monkeypatch.setattr(pipeline, "get_setting", lambda key: "tiny" if key == "whisper_model" else "")
    monkeypatch.setattr(
        campaign,
        "parse_campaign_brief",
        lambda client, brief: {
            "campaign_name": "Local campaign",
            "output_count": 1,
            "target_duration_seconds": 8,
        },
    )
    monkeypatch.setattr(
        vision,
        "analyze_campaign_video",
        lambda *args: {
            "frames": [
                {"timestamp": 1.0, "description": "opening scene"},
                {"timestamp": 5.0, "description": "action scene"},
                {"timestamp": 9.0, "description": "closing scene"},
            ]
        },
    )
    monkeypatch.setattr(render, "analyze_campaign_music", lambda path, target: {"best_start_seconds": 10.0})
    monkeypatch.setattr(
        "clipyyy.transcribe.transcribe_music",
        lambda *args: {
            "words": [
                {"word": "We", "start": 10.0, "end": 10.2},
                {"word": "rise", "start": 10.25, "end": 10.6},
            ]
        },
    )
    captured = {}

    def build_plan(*args, **kwargs):
        captured.update(kwargs)
        return [
            {
                "rank": 1,
                "title": "Local edit",
                "shots": [
                    {"source_index": 0, "start_seconds": 1.0, "end_seconds": 3.0},
                    {"source_index": 0, "start_seconds": 4.0, "end_seconds": 6.0},
                    {"source_index": 0, "start_seconds": 7.0, "end_seconds": 9.0},
                ],
            }
        ]

    monkeypatch.setattr(campaign, "build_montage_plan", build_plan)
    run = db.create_run(
        "campaign",
        {"campaign_mode": True, "campaign_lyrics": "My exact campaign line"},
        status="running",
    )
    source = {
        "title": "Source video",
        "duration_seconds": 12.0,
        "video_path": str(tmp_path / "source.mp4"),
    }
    options = pipeline.ClipOptions(
        campaign_mode=True,
        campaign_brief="Make a hopeful campaign edit",
        campaign_music_path=str(tmp_path / "song.mp3"),
        campaign_lyrics="My exact campaign line",
    ).model_dump()
    ctx = pipeline.Context(
        run_id=run["id"],
        source="source.mp4",
        options=options,
        work_dir=tmp_path,
        out_dir=tmp_path / "clips",
        state={"download": {"title": "Source video", "sources": [source]}},
    )

    result = pipeline.stage_select(ctx)

    assert captured["campaign_lyrics"] == "My exact campaign line"
    assert captured["lyric_cues"] == [{"text": "We rise", "start_seconds": 0.0, "end_seconds": 0.6}]
    assert result["campaign_lyrics"] == "My exact campaign line"
    assert result["campaign_lyric_words"] == []
    assert result["campaign_lyrics_source"] == "Creator-supplied lyrics; local Whisper timing reference"
    assert result["campaign_lyric_transcription_attempted"] is True


def test_campaign_text_overlay_pipeline_persists_only_valid_output_layers(monkeypatch):
    run = {
        "id": "overlay-run",
        "status": "completed",
        "options": {"campaign_mode": True, "other_option": "keep"},
    }
    saved = {}
    monkeypatch.setattr(pipeline.db, "get_run", lambda run_id: run)
    monkeypatch.setattr(
        pipeline.db,
        "list_clips",
        lambda run_id: [{"rank": 1, "duration_seconds": 8.0}],
    )
    monkeypatch.setattr(
        pipeline.db,
        "update_run",
        lambda run_id, **fields: saved.update(fields),
    )
    monkeypatch.setattr(
        pipeline,
        "rerender_campaign",
        lambda run_id: {"renders": [{"rank": 1, "status": "ready"}]},
    )

    result = pipeline.update_campaign_text_overlays(
        "overlay-run",
        [
            {
                "rank": 1,
                "text": "  SHOP   NOW  ",
                "start_seconds": 1.0,
                "end_seconds": 3.5,
                "position_x": 45,
                "position_y": 60,
                "font_size_percent": 110,
                "font_family": "Georgia",
                "font_weight": "regular",
                "text_effect": "outline",
                "color": "#ff3b4f",
                "animation": "slide",
                "background": False,
            }
        ],
    )

    assert result["renders"][0]["status"] == "ready"
    assert saved["options"]["other_option"] == "keep"
    assert saved["options"]["campaign_text_overlays"][0]["text"] == "SHOP NOW"
    assert saved["options"]["campaign_text_overlays"][0]["color"] == "#FF3B4F"
    assert saved["options"]["campaign_text_overlays"][0]["font_family"] == "Georgia"
    assert saved["options"]["campaign_text_overlays"][0]["font_weight"] == "regular"
    assert saved["options"]["campaign_text_overlays"][0]["text_effect"] == "outline"


def test_campaign_text_overlay_normalizes_each_line_without_flattening_layout(monkeypatch):
    run = {"id": "overlay-run", "status": "completed", "options": {"campaign_mode": True}}
    saved = {}
    monkeypatch.setattr(pipeline.db, "get_run", lambda run_id: run)
    monkeypatch.setattr(
        pipeline.db,
        "list_clips",
        lambda run_id: [{"rank": 1, "duration_seconds": 8.0}],
    )
    monkeypatch.setattr(pipeline.db, "update_run", lambda run_id, **fields: saved.update(fields))
    monkeypatch.setattr(pipeline, "rerender_campaign", lambda run_id: {"renders": []})

    pipeline.update_campaign_text_overlays(
        "overlay-run",
        [{"rank": 1, "text": "  SUMMER   SALE  \n TODAY ", "start_seconds": 0, "end_seconds": 2}],
    )

    assert saved["options"]["campaign_text_overlays"][0]["text"] == "SUMMER SALE\nTODAY"


def test_campaign_text_overlay_pipeline_rejects_out_of_bounds_timing(monkeypatch):
    import pytest

    run = {"id": "overlay-run", "status": "completed", "options": {"campaign_mode": True}}
    monkeypatch.setattr(pipeline.db, "get_run", lambda run_id: run)
    monkeypatch.setattr(
        pipeline.db,
        "list_clips",
        lambda run_id: [{"rank": 1, "duration_seconds": 4.0}],
    )

    with pytest.raises(ValueError, match="inside output #1"):
        pipeline.update_campaign_text_overlays(
            "overlay-run",
            [{"rank": 1, "text": "Late", "start_seconds": 3.0, "end_seconds": 5.0}],
        )


def test_campaign_text_overlay_pipeline_rejects_unapproved_font_family(monkeypatch):
    import pytest

    run = {"id": "overlay-run", "status": "completed", "options": {"campaign_mode": True}}
    monkeypatch.setattr(pipeline.db, "get_run", lambda run_id: run)
    monkeypatch.setattr(
        pipeline.db,
        "list_clips",
        lambda run_id: [{"rank": 1, "duration_seconds": 4.0}],
    )

    with pytest.raises(ValueError, match="unsupported font family"):
        pipeline.update_campaign_text_overlays(
            "overlay-run",
            [
                {
                    "rank": 1,
                    "text": "Title",
                    "start_seconds": 0,
                    "end_seconds": 2,
                    "font_family": "Untrusted Font",
                }
            ],
        )


def test_retry_marks_previous_clips_stale_without_deleting_them(tmp_path, monkeypatch):
    run = db.create_run("file.mp4", pipeline.ClipOptions().model_dump(), status="completed")
    run_root = tmp_path / run["id"]
    (run_root / "work").mkdir(parents=True)
    monkeypatch.setattr(pipeline, "run_dir", lambda run_id: run_root)

    original = db.replace_clips(
        run["id"],
        [
            {
                "rank": 1,
                "start_seconds": 10.0,
                "end_seconds": 40.0,
                "title": "Previous clip",
                "post_title": "Previous post",
                "caption": "Old caption",
                "hashtags": [],
                "rationale": "Old result",
                "score": 7.0,
                "transcript": "Old transcript",
                "file_path": str(tmp_path / "old-clip.mp4"),
                "status": "ready",
            }
        ],
    )[0]

    pipeline.retry(run["id"], from_stage="transcribe")

    clips = db.list_clips(run["id"])
    assert len(clips) == 1
    assert clips[0]["id"] == original["id"]
    assert clips[0]["status"] == "failed"
    assert "stale" in clips[0]["error"]
    assert clips[0]["file_path"] == str(tmp_path / "old-clip.mp4")


def test_url_transcription_prefers_available_hindi_subtitles(tmp_path, monkeypatch):
    from clipyyy import source, transcribe

    expected = {
        "language": "hi",
        "model": "YouTube subtitles",
        "words": [{"word": f"शब्द{i}", "start": float(i), "end": float(i + 1)} for i in range(5)],
        "sentences": [],
    }
    monkeypatch.setattr(source, "fetch_hindi_subtitles", lambda url, work_dir: tmp_path / "captions.vtt")
    monkeypatch.setattr(transcribe, "transcribe_subtitles", lambda path: expected)
    monkeypatch.setattr(
        transcribe,
        "transcribe",
        lambda *args: (_ for _ in ()).throw(AssertionError("Whisper should not run")),
    )

    ctx = pipeline.Context(
        run_id="youtube-subtitle-test",
        source="https://youtu.be/example",
        options=pipeline.ClipOptions(language="auto").model_dump(),
        work_dir=tmp_path,
        out_dir=tmp_path / "clips",
        state={"download": {"video_path": str(tmp_path / "source.mp4")}},
    )

    assert pipeline.stage_transcribe(ctx) == expected
