import json
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

from backend.camera.cameras import Camera
from experiments.rare_triggers.reports import (
    Post,
    bluesky_posts,
    parse_extraction,
    post_url,
)
from experiments.rare_triggers.targets import (
    CameraImage,
    FacingCamera,
    Target,
    camera_key,
    facing_cameras,
    pick_frames,
    report_target,
    spread,
    storm_targets,
)

NOON_DENVER = datetime(2026, 6, 21, 18, 0, tzinfo=UTC)
MIDNIGHT_DENVER = datetime(2026, 6, 21, 6, 0, tzinfo=UTC)


def camera(provider_id: str, latitude: float, longitude: float, azimuth: float):
    return Camera(
        network="FAA WeatherCams",
        name=f"Camera {provider_id}",
        latitude=latitude,
        longitude=longitude,
        url="",
        azimuth_degrees=azimuth,
        bearing_tolerance_degrees=30.0,
        camera_id=int(provider_id),
        provider_id=provider_id,
    )


BASE_TARGET = Target(
    kind="report",
    target_id="report:1",
    cloud_type="mammatus",
    detail="",
    url="",
    latitude=39.74,
    longitude=-104.6,
    radius_km=25.0,
    start=NOON_DENVER - timedelta(hours=1),
    end=NOON_DENVER,
    priority=0.0,
    frames_per_camera=3,
)


def target(**changes: Any) -> Target:
    return replace(BASE_TARGET, **changes)


def square(latitude: float, longitude: float, size: float) -> dict:
    return {
        "type": "Polygon",
        "coordinates": [
            [
                [longitude, latitude],
                [longitude + size, latitude],
                [longitude + size, latitude + size],
                [longitude, latitude + size],
                [longitude, latitude],
            ]
        ],
    }


class StormTargetTests(unittest.TestCase):
    def test_keeps_likely_severe_storms_strongest_first(self) -> None:
        def feature(storm_id: str, probability: int) -> dict:
            return {
                "geometry": square(39.0, -100.0, 0.1),
                "models": {"probsevere": {"PROB": str(probability)}},
                "properties": {"ID": storm_id, "AccumFCD": "12"},
            }

        targets = storm_targets(
            {"features": [feature("a", 35), feature("b", 5), feature("c", 80)]},
            NOON_DENVER,
        )
        self.assertEqual(
            [item.target_id for item in targets], ["probsevere:c", "probsevere:a"]
        )
        self.assertGreater(targets[0].radius_km, 40.0)
        self.assertEqual(targets[0].end - targets[0].start, timedelta(minutes=70))


class FacingCameraTests(unittest.TestCase):
    def test_keeps_cameras_pointing_at_the_target_nearest_first(self) -> None:
        east_far = camera("1", 39.74, -105.4, 90.0)
        east_near = camera("2", 39.74, -105.0, 90.0)
        west = camera("3", 39.74, -105.0, 270.0)
        too_far = camera("4", 39.74, -108.5, 90.0)
        facing = facing_cameras(target(), [east_far, west, too_far, east_near])
        self.assertEqual(
            [candidate.camera.provider_id for candidate in facing], ["2", "1"]
        )


class FramePickTests(unittest.TestCase):
    def test_spread_keeps_first_last_and_middle(self) -> None:
        images = [
            CameraImage(str(minute), "", NOON_DENVER + timedelta(minutes=minute))
            for minute in range(0, 70, 10)
        ]
        self.assertEqual([image.key for image in spread(images, 3)], ["0", "30", "60"])
        self.assertEqual([image.key for image in spread(images, 1)], ["60"])

    def test_picks_daylit_unprocessed_frames_in_window_within_budget(self) -> None:
        facing_camera = FacingCamera(camera("2", 39.74, -105.0, 90.0), 34.0)
        night_target = target(
            target_id="report:2",
            start=MIDNIGHT_DENVER - timedelta(hours=1),
            end=MIDNIGHT_DENVER,
        )
        images = [
            CameraImage("old", "", NOON_DENVER - timedelta(hours=2)),
            CameraImage("done", "", NOON_DENVER - timedelta(minutes=40)),
            CameraImage("a", "", NOON_DENVER - timedelta(minutes=30)),
            CameraImage("b", "", NOON_DENVER - timedelta(minutes=20)),
            CameraImage("night", "", MIDNIGHT_DENVER - timedelta(minutes=10)),
        ]
        picks = pick_frames(
            [target(), night_target],
            {"report:1": [facing_camera], "report:2": [facing_camera]},
            {camera_key(facing_camera.camera): images},
            {"done"},
            budget=1,
        )
        self.assertEqual([pick.image.key for pick in picks], ["a"])
        picks = pick_frames(
            [target(), night_target],
            {"report:1": [facing_camera], "report:2": [facing_camera]},
            {camera_key(facing_camera.camera): images},
            {"done"},
            budget=10,
        )
        self.assertEqual([pick.image.key for pick in picks], ["a", "b"])


class ReportTests(unittest.TestCase):
    def test_report_window_ends_at_the_post(self) -> None:
        posted = NOON_DENVER
        early = report_target("r", "mammatus", "", "", 1.0, 2.0, posted, 4.0)
        self.assertEqual(early.start, posted - timedelta(hours=4, minutes=45))
        self.assertEqual(early.end, posted - timedelta(hours=3, minutes=15))
        now = report_target("r", "mammatus", "", "", 1.0, 2.0, posted, 0.0)
        self.assertEqual(now.end, posted)

    def test_post_url_and_search_merge_duplicates(self) -> None:
        uri = "at://did:plc:abc/app.bsky.feed.post/3k2"
        self.assertEqual(post_url(uri), "https://bsky.app/profile/did:plc:abc/post/3k2")
        found = {
            "uri": uri,
            "indexedAt": "2026-12-04T20:45:55.147Z",
            "record": {"text": "mammatus over town"},
        }
        posts = bluesky_posts(lambda url: {"posts": [found]}, NOON_DENVER)
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0].posted_at.tzinfo, UTC)

    def test_extraction_keeps_only_valid_recent_sightings(self) -> None:
        posts = [
            Post(f"at://did:x/app.bsky.feed.post/{index}", "", "", NOON_DENVER)
            for index in range(5)
        ]
        reply = "Here you go:\n" + json.dumps(
            [
                {
                    "index": 0,
                    "sighting": True,
                    "cloud_type": "mammatus",
                    "place": " Silver City, New Mexico, USA ",
                    "hours_before_post": 4,
                },
                {
                    "index": 1,
                    "sighting": False,
                    "cloud_type": "mammatus",
                    "place": "Lyon, France",
                    "hours_before_post": 0,
                },
                {
                    "index": 2,
                    "sighting": True,
                    "cloud_type": "other",
                    "place": "Denver",
                    "hours_before_post": 0,
                },
                {
                    "index": 3,
                    "sighting": True,
                    "cloud_type": "shelf_cloud",
                    "place": None,
                    "hours_before_post": 0,
                },
                {
                    "index": 4,
                    "sighting": True,
                    "cloud_type": "shelf_cloud",
                    "place": "Denver",
                    "hours_before_post": None,
                },
            ]
        )
        sightings = parse_extraction(reply, posts)
        self.assertEqual(len(sightings), 1)
        self.assertEqual(sightings[0].place, "Silver City, New Mexico, USA")
        self.assertEqual(sightings[0].hours_before_post, 4.0)

    def test_extraction_without_array_is_an_error(self) -> None:
        with self.assertRaises(ValueError):
            parse_extraction("no idea", [])


if __name__ == "__main__":
    unittest.main()
