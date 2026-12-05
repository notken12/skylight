from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from pyproj import Geod

from backend.camera.camera_matching import faces_circle
from backend.camera.cameras import Camera
from backend.phenomena.event_geometry import enclosing_circle, visual_search_circle
from experiments.dense_collection.selection import sun_elevation_degrees

GEOD = Geod(ellps="WGS84")
MIN_SUN_ELEVATION_DEGREES = 3.0
CAMERAS_PER_TARGET = 4
STORM_MIN_SEVERE_PROBABILITY = 20
STORM_WINDOW = timedelta(minutes=70)
STORM_FRAMES_PER_CAMERA = 1
REPORT_RADIUS_KM = 25.0
REPORT_HALF_WINDOW = timedelta(minutes=45)
REPORT_FRAMES_PER_CAMERA = 3


@dataclass(frozen=True)
class Target:
    kind: str
    target_id: str
    cloud_type: str
    detail: str
    url: str
    latitude: float
    longitude: float
    radius_km: float
    start: datetime
    end: datetime
    priority: float
    frames_per_camera: int


@dataclass(frozen=True)
class CameraImage:
    key: str
    image_url: str
    captured_at: datetime


@dataclass(frozen=True)
class FacingCamera:
    camera: Camera
    distance_km: float


@dataclass(frozen=True)
class Pick:
    target: Target
    camera: FacingCamera
    image: CameraImage
    sun_elevation_degrees: float


def storm_targets(probsevere: dict[str, Any], at: datetime) -> list[Target]:
    targets = []
    for feature in probsevere["features"]:
        probability = int(feature["models"]["probsevere"]["PROB"])
        if probability < STORM_MIN_SEVERE_PROBABILITY:
            continue
        circle = visual_search_circle(enclosing_circle(feature["geometry"]))
        properties = feature["properties"]
        targets.append(
            Target(
                kind="storm",
                target_id=f"probsevere:{properties['ID']}",
                cloud_type="",
                detail=(
                    f"ProbSevere {probability}% severe, "
                    f"{int(properties['AccumFCD'])} flashes in 5 min"
                ),
                url="",
                latitude=circle.center_latitude,
                longitude=circle.center_longitude,
                radius_km=circle.radius_km,
                start=at - STORM_WINDOW,
                end=at,
                priority=probability,
                frames_per_camera=STORM_FRAMES_PER_CAMERA,
            )
        )
    return sorted(targets, key=lambda target: -target.priority)


def report_target(
    report_id: str,
    cloud_type: str,
    detail: str,
    url: str,
    latitude: float,
    longitude: float,
    posted_at: datetime,
    hours_before_post: float,
) -> Target:
    sighted_at = posted_at - timedelta(hours=hours_before_post)
    return Target(
        kind="report",
        target_id=report_id,
        cloud_type=cloud_type,
        detail=detail,
        url=url,
        latitude=latitude,
        longitude=longitude,
        radius_km=REPORT_RADIUS_KM,
        start=sighted_at - REPORT_HALF_WINDOW,
        end=min(sighted_at + REPORT_HALF_WINDOW, posted_at),
        priority=0.0,
        frames_per_camera=REPORT_FRAMES_PER_CAMERA,
    )


def facing_cameras(target: Target, cameras: Iterable[Camera]) -> list[FacingCamera]:
    circle = {
        "center_latitude": target.latitude,
        "center_longitude": target.longitude,
        "radius_km": target.radius_km,
    }
    facing = []
    for camera in cameras:
        if camera.azimuth_degrees is None or camera.bearing_tolerance_degrees is None:
            continue
        if not faces_circle(camera, circle):
            continue
        _, _, distance_m = GEOD.inv(
            camera.longitude, camera.latitude, target.longitude, target.latitude
        )
        facing.append(FacingCamera(camera, round(distance_m / 1000, 1)))
    facing.sort(key=lambda candidate: candidate.distance_km)
    return facing[:CAMERAS_PER_TARGET]


def spread(images: list[CameraImage], count: int) -> list[CameraImage]:
    ordered = sorted(images, key=lambda image: image.captured_at)
    if len(ordered) <= count:
        return ordered
    if count == 1:
        return ordered[-1:]
    step = (len(ordered) - 1) / (count - 1)
    return [ordered[round(index * step)] for index in range(count)]


def pick_frames(
    targets: list[Target],
    facing: Mapping[str, list[FacingCamera]],
    images_by_camera: Mapping[str, list[CameraImage]],
    processed_keys: Collection[str],
    budget: int,
) -> list[Pick]:
    picks: list[Pick] = []
    chosen: set[str] = set()
    for target in targets:
        for candidate in facing[target.target_id]:
            camera = candidate.camera
            usable = []
            for image in images_by_camera.get(camera_key(camera), []):
                if not target.start <= image.captured_at <= target.end:
                    continue
                if image.key in processed_keys or image.key in chosen:
                    continue
                elevation = sun_elevation_degrees(
                    image.captured_at, camera.latitude, camera.longitude
                )
                if elevation >= MIN_SUN_ELEVATION_DEGREES:
                    usable.append((image, elevation))
            elevations = {image.key: elevation for image, elevation in usable}
            for image in spread(
                [image for image, _ in usable], target.frames_per_camera
            ):
                if len(picks) == budget:
                    return picks
                picks.append(Pick(target, candidate, image, elevations[image.key]))
                chosen.add(image.key)
    return picks


def camera_key(camera: Camera) -> str:
    return f"{camera.network}:{camera.provider_id}"
