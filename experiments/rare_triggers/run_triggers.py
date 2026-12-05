import csv
import json
import subprocess
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from backend.camera.cameras import Camera, faa_cameras
from backend.camera.faa_snapshots import FAA_REFERER, fetch_recent_images
from backend.weather_source import (
    fetch_bytes,
    fetch_faa_json,
    fetch_json,
    fetch_text,
    probsevere_source,
)
from experiments.dense_collection.images import decode
from experiments.dense_collection.labels import (
    LABEL_KEYS,
    LABELLING_PROMPT,
    is_valid_label,
    label_path,
    read_label,
)
from experiments.rare_triggers.reports import (
    REPORT_LOOKBACK,
    Post,
    Sighting,
    bluesky_posts,
    extraction_prompt,
    nominatim_geocode,
    parse_extraction,
)
from experiments.rare_triggers.targets import (
    CameraImage,
    FacingCamera,
    Pick,
    Target,
    camera_key,
    facing_cameras,
    pick_frames,
    report_target,
    storm_targets,
)

OUTPUT_DIR = Path("output/rare_triggers")
RUNS_DIR = OUTPUT_DIR / "runs"
PROCESSED_FRAMES = OUTPUT_DIR / "processed_frames.txt"
PROCESSED_POSTS = OUTPUT_DIR / "processed_posts.txt"
GEOCODE_CACHE = OUTPUT_DIR / "geocode_cache.json"
REPORT_BUDGET = 24
STORM_BUDGET = 24
EXTRACTION_BATCH = 25
LABEL_GROUP = 8
LABEL_PARALLEL = 3
FETCH_WORKERS = 8
CLAUDE_TIMEOUT_SECONDS = 1200
NOMINATIM_INTERVAL_SECONDS = 1.1
TRIGGER_COLUMNS = (
    "run_id",
    "trigger_kind",
    "trigger_id",
    "trigger_cloud_type",
    "trigger_detail",
    "trigger_url",
    "trigger_latitude",
    "trigger_longitude",
    "trigger_start",
    "trigger_end",
    "network",
    "camera_id",
    "camera_name",
    "camera_latitude",
    "camera_longitude",
    "camera_azimuth_degrees",
    "distance_km",
    "image_url",
    "captured_at",
    "sun_elevation_degrees",
    "view_path",
)
FRAME_COLUMNS = (*TRIGGER_COLUMNS, *(f"label_{key}" for key in LABEL_KEYS))


def claude(prompt: str, cwd: Path, tools: str, allowed: Sequence[str] = ()) -> str:
    allowed_flags = ["--allowedTools", *allowed] if allowed else []
    command = [
        "claude",
        "-p",
        *allowed_flags,
        "--tools",
        tools,
        "--model",
        "sonnet",
        "--permission-mode",
        "dontAsk",
        "--strict-mcp-config",
        "--setting-sources",
        "",
        "--no-session-persistence",
        prompt,
    ]
    return subprocess.run(
        command,
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=CLAUDE_TIMEOUT_SECONDS,
        check=True,
    ).stdout


def read_lines(path: Path) -> set[str]:
    return set(path.read_text().split()) if path.exists() else set()


def append_lines(path: Path, lines: Sequence[str]) -> None:
    with path.open("a") as handle:
        handle.writelines(f"{line}\n" for line in lines)


def extract_sightings(posts: list[Post]) -> list[Sighting]:
    sightings = []
    for start in range(0, len(posts), EXTRACTION_BATCH):
        batch = posts[start : start + EXTRACTION_BATCH]
        sightings += parse_extraction(
            claude(extraction_prompt(batch), OUTPUT_DIR, ""), batch
        )
    return sightings


def geocoder(
    fetch: Callable[[str], Any],
) -> Callable[[str], tuple[float, float] | None]:
    cache: dict[str, list[float] | None] = (
        json.loads(GEOCODE_CACHE.read_text()) if GEOCODE_CACHE.exists() else {}
    )

    def geocode(place: str) -> tuple[float, float] | None:
        if place not in cache:
            time.sleep(NOMINATIM_INTERVAL_SECONDS)
            found = nominatim_geocode(fetch, place)
            cache[place] = None if found is None else list(found)
            GEOCODE_CACHE.write_text(json.dumps(cache, indent=1, sort_keys=True))
        cached = cache[place]
        return None if cached is None else (cached[0], cached[1])

    return geocode


def report_targets(sightings: list[Sighting]) -> list[Target]:
    geocode = geocoder(fetch_json)
    targets = []
    for sighting in sightings:
        location = geocode(sighting.place)
        if location is None:
            continue
        targets.append(
            report_target(
                report_id=sighting.post.uri,
                cloud_type=sighting.cloud_type,
                detail=f"{sighting.place}: {sighting.post.text[:280]}",
                url=sighting.post.url,
                latitude=location[0],
                longitude=location[1],
                posted_at=sighting.post.posted_at,
                hours_before_post=sighting.hours_before_post,
            )
        )
    return targets


def recent_camera_images(camera: Camera) -> list[CameraImage]:
    if camera.camera_id is None:
        return []
    return [
        CameraImage(
            key=image["imageUri"],
            image_url=image["imageUri"],
            captured_at=datetime.fromisoformat(image["imageDatetime"]),
        )
        for image in fetch_recent_images(camera.camera_id, fetch_faa_json)
    ]


def camera_images(
    facing: dict[str, list[FacingCamera]],
) -> dict[str, list[CameraImage]]:
    cameras = {
        camera_key(candidate.camera): candidate.camera
        for candidates in facing.values()
        for candidate in candidates
    }
    with ThreadPoolExecutor(max_workers=FETCH_WORKERS) as executor:
        fetches = {
            key: executor.submit(recent_camera_images, camera)
            for key, camera in cameras.items()
        }
    return {
        key: fetch.result()
        for key, fetch in fetches.items()
        if fetch.exception() is None
    }


def download(image: CameraImage) -> bytes:
    payload = fetch_bytes(image.image_url, FAA_REFERER)
    decode(payload)  # an empty or corrupt image drops this frame, not the run
    return payload


def label_views(run_dir: Path, views: list[str]) -> None:
    (run_dir / "labels").mkdir(exist_ok=True)
    for _ in range(2):
        missing = [
            view
            for view in views
            if not is_valid_label(read_label(label_path(run_dir, view)))
        ]
        if not missing:
            return
        groups = [
            missing[start : start + LABEL_GROUP]
            for start in range(0, len(missing), LABEL_GROUP)
        ]
        with ThreadPoolExecutor(max_workers=LABEL_PARALLEL) as executor:
            runs = [
                executor.submit(
                    claude,
                    f"{LABELLING_PROMPT}\n\nFrames to check, all in the folder "
                    f"{run_dir.resolve()} (your current directory): {' '.join(group)}\n"
                    f"Labels folder: {(run_dir / 'labels').resolve()}",
                    run_dir,
                    "Read,Write",
                    ("Read", "Edit(labels/*.json)"),
                )
                for group in groups
            ]
        for run in runs:
            if run.exception() is not None:
                print(f"labelling group failed: {run.exception()!r}")


def frame_row(run_id: str, pick: Pick, view: str, label: Any) -> dict[str, Any]:
    target, camera = pick.target, pick.camera.camera
    return {
        "run_id": run_id,
        "trigger_kind": target.kind,
        "trigger_id": target.target_id,
        "trigger_cloud_type": target.cloud_type,
        "trigger_detail": target.detail,
        "trigger_url": target.url,
        "trigger_latitude": round(target.latitude, 4),
        "trigger_longitude": round(target.longitude, 4),
        "trigger_start": target.start.isoformat(timespec="seconds"),
        "trigger_end": target.end.isoformat(timespec="seconds"),
        "network": camera.network,
        "camera_id": camera.provider_id,
        "camera_name": camera.name,
        "camera_latitude": camera.latitude,
        "camera_longitude": camera.longitude,
        "camera_azimuth_degrees": camera.azimuth_degrees,
        "distance_km": pick.camera.distance_km,
        "image_url": pick.image.image_url,
        "captured_at": pick.image.captured_at.isoformat(),
        "sun_elevation_degrees": round(pick.sun_elevation_degrees, 2),
        "view_path": f"runs/{run_id}/{view}",
        **{
            f"label_{key}": label[key] if is_valid_label(label) else ""
            for key in LABEL_KEYS
        },
    }


def record(run_id: str, at: datetime, rows: list[dict[str, Any]]) -> None:
    log = OUTPUT_DIR / f"frames_{at:%Y-%m-%d}.csv"
    is_new = not log.exists()
    with log.open("a", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=FRAME_COLUMNS)
        if is_new:
            writer.writeheader()
        writer.writerows(rows)


def run(at: datetime) -> None:
    run_id = at.strftime("%Y%m%dT%H%MZ")
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    cameras = faa_cameras(fetch_faa_json)
    storms = storm_targets(fetch_json(probsevere_source(None, fetch_text)), at)

    seen_posts = read_lines(PROCESSED_POSTS)
    posts = [
        post
        for post in bluesky_posts(fetch_json, at - REPORT_LOOKBACK)
        if post.uri not in seen_posts
    ]
    sightings = extract_sightings(posts)
    append_lines(PROCESSED_POSTS, [post.uri for post in posts])
    reports = report_targets(sightings)

    targets = reports + storms
    facing = {target.target_id: facing_cameras(target, cameras) for target in targets}
    images = camera_images(facing)
    processed = read_lines(PROCESSED_FRAMES)
    picks = pick_frames(reports, facing, images, processed, REPORT_BUDGET)
    picks += pick_frames(
        storms, facing, images, processed | {p.image.key for p in picks}, STORM_BUDGET
    )
    summary = (
        f"{run_id} cameras={len(cameras)} storms={len(storms)} posts={len(posts)} "
        f"sightings={len(sightings)} reports_located={len(reports)} "
        f"facing_cameras={sum(map(len, facing.values()))} picks={len(picks)}"
    )
    if not picks:
        print(f"{summary} labelled=0")
        return

    run_dir = RUNS_DIR / run_id
    run_dir.mkdir()
    with ThreadPoolExecutor(max_workers=FETCH_WORKERS) as executor:
        downloads = [executor.submit(download, pick.image) for pick in picks]
    kept: list[tuple[Pick, str]] = []
    for pick, fetched in zip(picks, downloads):
        if fetched.exception() is not None:
            continue
        view = f"view_{len(kept):03d}.jpg"
        (run_dir / view).write_bytes(fetched.result())
        kept.append((pick, view))
    label_views(run_dir, [view for _, view in kept])
    rows = [
        frame_row(run_id, pick, view, read_label(label_path(run_dir, view)))
        for pick, view in kept
    ]
    record(run_id, at, rows)
    append_lines(PROCESSED_FRAMES, [pick.image.key for pick, _ in kept])
    rare = [row for row in rows if row["label_type"] not in ("", "none", "not_visible")]
    labelled = sum(row["label_type"] != "" for row in rows)
    print(f"{summary} downloaded={len(kept)} labelled={labelled} rare={len(rare)}")
    for row in rare:
        print(
            f"  {row['label_type']} ({row['label_confidence']}) {row['camera_name']} "
            f"{row['captured_at']} <- {row['trigger_kind']} {row['trigger_detail'][:80]}"
        )


def main() -> None:
    run(datetime.now(UTC))


if __name__ == "__main__":
    main()
