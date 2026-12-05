"""Local review page for labelled dense-collection frames.

Run from the checkout root with R2 credentials in the environment:
    uv run --frozen uvicorn experiments.dense_collection.review:app --host 127.0.0.1 --port 8790
"""

import csv
import json
import os
import tarfile
import threading
from datetime import UTC, datetime
from functools import cache
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, Response
from pydantic import BaseModel

from experiments.cloud_detector.live_log import RARE_VISION_TYPES
from experiments.dense_collection.r2 import R2Store

DENSE_DIR = Path(os.environ.get("SKYLIGHT_DENSE_DIR", "output/dense"))
TRIGGERS_DIR = Path(os.environ.get("SKYLIGHT_TRIGGERS_DIR", "output/rare_triggers"))
CACHE_DIR = Path.home() / ".cache" / "skylight-review"
REVIEWS_FILE = Path.home() / ".local" / "share" / "skylight-review" / "reviews.jsonl"
VERDICTS = frozenset({"real", "wrong", "unsure", ""})
FRAME_FIELDS = (
    "pass_id",
    "provider",
    "camera_name",
    "latitude",
    "longitude",
    "captured_at",
    "sun_elevation_degrees",
    "gate_score",
    "selection",
    "label_type",
    "label_confidence",
    "label_sky",
    "label_cloud_cover",
    "label_wave_texture",
    "label_cap_cloud",
    "label_convection",
    "label_obstruction",
    "icon_eastward_wind_700hpa_ms",
    "icon_northward_wind_700hpa_ms",
    "icon_relative_humidity_700hpa_percent",
)

app = FastAPI()
download_locks: dict[str, threading.Lock] = {}
locks_guard = threading.Lock()


class Review(BaseModel):
    key: str
    verdict: str


def frame_key(row: dict[str, str]) -> str:
    return f"{row['labelled_archive']}:{row['labelled_member']}"


def labelled_frames() -> list[dict[str, Any]]:
    frames = []
    for log in sorted(DENSE_DIR.glob("frames_*.csv")):
        with log.open(newline="") as handle:
            for row in csv.DictReader(handle):
                if not row.get("labelled_archive") or not row.get("label_type"):
                    continue
                frame: dict[str, Any] = {
                    field: row.get(field, "") for field in FRAME_FIELDS
                }
                frame["key"] = frame_key(row)
                frame["rare"] = row["label_type"] in RARE_VISION_TYPES
                frame["source"] = "dense"
                frame["image"] = "image?" + urlencode(
                    {
                        "archive": row["labelled_archive"],
                        "member": row["labelled_member"],
                    }
                )
                frames.append(frame)
    return frames


def trigger_frames() -> list[dict[str, Any]]:
    frames = []
    for log in sorted(TRIGGERS_DIR.glob("frames_*.csv")):
        with log.open(newline="") as handle:
            for row in csv.DictReader(handle):
                if not row["label_type"]:
                    continue
                frame: dict[str, Any] = {
                    field: row.get(field, "") for field in FRAME_FIELDS
                }
                frame |= {
                    "pass_id": row["run_id"],
                    "provider": row["network"],
                    "latitude": row["camera_latitude"],
                    "longitude": row["camera_longitude"],
                    "selection": row["trigger_kind"],
                    "key": f"triggers:{row['view_path']}",
                    "rare": row["label_type"] in RARE_VISION_TYPES,
                    "source": row["trigger_kind"],
                    "image": "trigger-image?" + urlencode({"path": row["view_path"]}),
                    "trigger_detail": row["trigger_detail"],
                    "trigger_url": row["trigger_url"],
                    "trigger_cloud_type": row["trigger_cloud_type"],
                    "distance_km": row["distance_km"],
                }
                frames.append(frame)
    return frames


def read_reviews() -> dict[str, dict[str, str]]:
    if not REVIEWS_FILE.exists():
        return {}
    reviews = {}
    for line in REVIEWS_FILE.read_text().splitlines():
        review = json.loads(line)
        reviews[review["key"]] = review
    return {key: review for key, review in reviews.items() if review["verdict"]}


@cache
def store() -> R2Store:
    return R2Store.from_environment()


def cached_archive(key: str) -> Path:
    path = CACHE_DIR / key
    with locks_guard:
        lock = download_locks.setdefault(key, threading.Lock())
    with lock:
        if not path.exists():
            partial = path.with_name(path.name + ".partial")
            store().download(key, partial)
            partial.rename(path)
    return path


@cache
def archive_members(key: str) -> dict[str, tuple[int, int]]:
    with tarfile.open(cached_archive(key)) as archive:
        return {
            member.name: (member.offset_data, member.size)
            for member in archive.getmembers()
            if member.isfile()
        }


@app.get("/api/frames")
def frames() -> dict[str, Any]:
    frames = labelled_frames() + trigger_frames()
    frames.sort(key=lambda frame: frame["captured_at"], reverse=True)
    return {"frames": frames, "reviews": read_reviews()}


@app.get("/image")
def image(archive: str, member: str) -> Response:
    if not archive.startswith("labelled/") or ".." in archive:
        raise HTTPException(400, "not a labelled archive")
    members = archive_members(archive)
    if member not in members:
        raise HTTPException(404, "member not in archive")
    offset, size = members[member]
    with cached_archive(archive).open("rb") as handle:
        handle.seek(offset)
        payload = handle.read(size)
    return Response(
        payload,
        media_type="image/jpeg",
        headers={"Cache-Control": "private, max-age=86400"},
    )


@app.get("/trigger-image")
def trigger_image(path: str) -> FileResponse:
    runs = (TRIGGERS_DIR / "runs").resolve()
    image = (TRIGGERS_DIR / path).resolve()
    if not image.is_relative_to(runs) or image.suffix != ".jpg" or not image.is_file():
        raise HTTPException(404, "no such trigger image")
    return FileResponse(image, media_type="image/jpeg")


@app.post("/api/review")
def review(review: Review) -> dict[str, str]:
    if review.verdict not in VERDICTS:
        raise HTTPException(400, "unknown verdict")
    REVIEWS_FILE.parent.mkdir(parents=True, exist_ok=True)
    with REVIEWS_FILE.open("a") as handle:
        handle.write(
            json.dumps(
                {
                    "key": review.key,
                    "verdict": review.verdict,
                    "reviewed_at": datetime.now(UTC).isoformat(),
                }
            )
            + "\n"
        )
    return {"status": "ok"}


@app.get("/")
def page() -> HTMLResponse:
    return HTMLResponse((Path(__file__).parent / "review.html").read_text())
