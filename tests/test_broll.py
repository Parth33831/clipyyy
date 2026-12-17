import httpx

from clipyyy import broll


def test_fill_broll_falls_back_to_speaker_when_download_fails(monkeypatch, tmp_path):
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    window = {
        "index": 1,
        "type": "broll",
        "duration": 4.0,
        "query": "technology",
    }
    timeline = {"clips": [{"rank": 1, "windows": [window]}]}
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

    result = broll.fill_broll(timeline, work_dir, "test-api-key", "portrait")

    partial_file = work_dir / "broll-01-01.mp4"
    assert result is timeline
    assert window["type"] == "speaker"
    assert window["note"] == "B-roll download failed"
    assert "broll_path" not in window
    assert not partial_file.exists()
