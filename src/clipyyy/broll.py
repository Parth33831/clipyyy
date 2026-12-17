"""Optional B-roll from Pexels. Windows without a match fall back to the speaker."""

from __future__ import annotations

import logging
import subprocess
from pathlib import Path

import httpx

from clipyyy.media import probe

logger = logging.getLogger(__name__)

FALLBACK_QUERIES = ["city", "nature", "people", "technology", "abstract"]


def fill_broll(timeline: dict, work_dir: Path, api_key: str, orientation: str) -> dict:
    """Download a unique stock video for every B-roll window; returns the updated timeline."""
    windows = [w for clip in timeline["clips"] for w in clip["windows"] if w["type"] == "broll"]
    if not windows:
        return timeline
    if not api_key:
        logger.info("B-roll requested but no Pexels key is set; using the speaker instead")
        return _without_broll(timeline, "no Pexels API key")

    used: set[int] = set()
    with httpx.Client(timeout=60, headers={"Authorization": api_key}) as client:
        for clip in timeline["clips"]:
            for window in clip["windows"]:
                if window["type"] != "broll":
                    continue
                video = _find(client, window["query"], window["duration"], orientation, used)
                if video is None:
                    window.update(type="speaker", note="no stock match")
                    continue
                path = work_dir / f"broll-{clip['rank']:02d}-{window['index']:02d}.mp4"
                try:
                    _download(video["url"], path)
                    width, height, duration = probe(path)
                    if width <= 0 or height <= 0 or duration <= 0:
                        raise ValueError("downloaded file has no usable video stream")
                except (
                    httpx.HTTPError,
                    OSError,
                    RuntimeError,
                    subprocess.SubprocessError,
                    ValueError,
                ) as exc:
                    logger.warning(
                        "Pexels download or validation failed for B-roll window %s: %s",
                        window["index"],
                        exc,
                    )
                    try:
                        path.unlink(missing_ok=True)
                    except OSError as cleanup_error:
                        logger.warning("Could not remove partial B-roll file %s: %s", path, cleanup_error)
                    window.update(type="speaker", note="B-roll download failed")
                    continue
                used.add(video["id"])
                window.update(
                    broll_path=str(path),
                    broll_credit=f"Video by {video['author']} on Pexels",
                    broll_page=video["page"],
                )
    return timeline


def _find(client: httpx.Client, query: str, duration: float, orientation: str, used: set[int]) -> dict | None:
    for q in [query, *FALLBACK_QUERIES]:
        for min_duration in (duration, 3.0):
            for video in _search(client, q, orientation):
                if video["id"] not in used and video["duration"] >= min_duration:
                    return video
    return None


def _search(client: httpx.Client, query: str, orientation: str) -> list[dict]:
    try:
        response = client.get(
            "https://api.pexels.com/videos/search",
            params={"query": query, "orientation": orientation, "per_page": 15},
        )
        response.raise_for_status()
    except httpx.HTTPError as exc:
        logger.warning("Pexels search failed for %r: %s", query, exc)
        return []
    try:
        payload = response.json()
    except ValueError as exc:
        logger.warning("Pexels returned invalid JSON for %r: %s", query, exc)
        return []
    if not isinstance(payload, dict) or not isinstance(payload.get("videos"), list):
        logger.warning("Pexels returned an unexpected search response for %r", query)
        return []

    results = []
    for item in payload["videos"]:
        if not isinstance(item, dict) or not isinstance(item.get("video_files"), list):
            continue
        files = []
        for video_file in item["video_files"]:
            if not isinstance(video_file, dict) or not video_file.get("link"):
                continue
            try:
                width = int(video_file.get("width") or 0)
            except (TypeError, ValueError):
                continue
            if width > 0:
                files.append((video_file, width))
        files.sort(key=lambda entry: (abs(entry[1] - 1080), -entry[1]))
        if not files or item.get("id") is None:
            continue
        try:
            duration = float(item.get("duration") or 0)
        except (TypeError, ValueError):
            continue
        user = item.get("user") if isinstance(item.get("user"), dict) else {}
        results.append(
            {
                "id": item["id"],
                "duration": duration,
                "url": files[0][0]["link"],
                "author": user.get("name", "Pexels"),
                "page": item.get("url", ""),
            }
        )
    return results


def _download(url: str, path: Path) -> None:
    with httpx.stream("GET", url, follow_redirects=True, timeout=120) as response:
        response.raise_for_status()
        with path.open("wb") as fh:
            for chunk in response.iter_bytes():
                fh.write(chunk)


def _without_broll(timeline: dict, note: str) -> dict:
    for clip in timeline["clips"]:
        for window in clip["windows"]:
            if window["type"] == "broll":
                window.update(type="speaker", note=note)
    return timeline
