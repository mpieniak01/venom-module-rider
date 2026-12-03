"""Recon safety and replay behavior using only synthetic depth scenes."""

from copy import deepcopy

import pytest
from pydantic import ValidationError
from test_axis_guidance import guided
from test_collision_geometry import PERCEPTION, ROI, assess, scene

from venom_module_rider.errors import RiderError
from venom_module_rider.vision_contract import VisionFrame
from venom_module_rider.vision_loop import VisionLoop

SHA = "a" * 64


def settings(**changes):
    return guided(motion_mode="steer", **changes)


def frame(config, seq=1, *, scan=0, side=None, phase="ready", **changes):
    return VisionFrame(
        **{
            "protocol_version": 3,
            "run_id": "recon-test",
            "frame_id": f"frame-{seq}",
            "sequence": seq,
            "config_revision": 5,
            "age_ms": 3.0,
            "deadline_ms": 250,
            "mode": "drive",
            "corridor": ROI,
            "verified": True,
            "calibration_id": "fixture",
            "model_sha256": SHA,
            "avoidance": config,
            "motion_phase": phase,
            "journey": {"version": 1, "id": "test", "maneuver_epoch": 0},
            "recon": {"version": 1, "scan_id": scan, "side": side},
            "perception": PERCEPTION,
            **changes,
        }
    )


@pytest.fixture
async def vision(monkeypatch):
    config, now = settings(), [1.0]
    depth = [assess(scene(), config)]
    loop = VisionLoop(clock=lambda: now[0])
    monkeypatch.setattr(loop.depth_detector, "status", lambda: {"sha256": SHA})
    monkeypatch.setattr(
        loop.depth_detector, "detect", lambda *_args, **_kwargs: deepcopy(depth[0])
    )

    async def decide(seq, **options):
        now[0] += 0.06
        source = options.pop("source", None)
        capture = frame(config, seq, **options)
        return await loop.decide("device", capture, b"fixture", source_reference=source)

    try:
        yield config, loop, depth, now, decide
    finally:
        await loop.close()


@pytest.mark.parametrize(
    "change",
    [
        {"journey": None},
        {"verified": False},
        {"calibration_id": ""},
        {"model_sha256": ""},
        {"avoidance": guided()},
        {"recon": {"scan_id": 0, "side": "left", "version": True}},
        {"recon": {"scan_id": -1, "side": "left", "version": 1}},
        {"recon": {"scan_id": 0, "side": "rear", "version": 1}},
        {"recon": {"scan_id": 0, "version": 1}},
    ],
)
def test_recon_requires_calibrated_journey_and_strict_scan(change):
    with pytest.raises(ValidationError):
        frame(settings(), **change)


async def test_recon_scans_once_then_resumes_normal_motion(vision):
    _, loop, _, _, decide = vision
    assert loop.status()["navigation_recon_version"] == 1
    motion = [await decide(i) for i in range(1, 4)]
    assert [reply["action"] for reply in motion] == ["stop", "stop", "go"]
    replies = [await decide(i, scan=1, side="left") for i in range(4, 8)]
    assert [reply["action"] for reply in replies] == [
        "stop",
        "stop",
        "steer_left",
        "stop",
    ]
    assert [reply["maneuver_clear_count"] for reply in replies] == [1, 2, 3, 0]
    arc = replies[2]
    assert arc["recon"] == {"version": 1, "scan_id": 1, "side": "left"}
    assert arc["state"] == "clear"
    assert arc["motion_reason"] == "recon_heading_clear"
    assert arc["maneuver_clear_count"] == 3
    assert arc["turn_count"] == 0
    assert arc["journey"]["maneuver_epoch"] == 0
    wait = await decide(8, scan=2, phase="steer_wait")
    assert wait["action"] == "stop"
    resumed = [await decide(i, scan=2) for i in range(9, 12)]
    assert [reply["action"] for reply in resumed] == ["stop", "stop", "go"]


@pytest.mark.parametrize("mirrored", [False, True])
async def test_identifies_the_actual_command_side(vision, mirrored):
    config, _, depth, _, decide = vision
    config.mirrored = mirrored
    depth[0]["paths"]["left"]["coverage_complete"] = False
    replies = [await decide(i, scan=1, side="left") for i in range(1, 4)]
    assert [reply["action"] for reply in replies] == [
        "stop",
        "stop",
        "steer_left" if mirrored else "stop",
    ]
    reply = replies[-1]
    assert reply["paths"]["left"]["coverage_complete"] is mirrored


async def test_small_recess_inside_requested_arc_blocks_scan(vision):
    _, _, depth, _, decide = vision
    depth[0]["paths"]["left"]["farther_outlier_pixels"] = 1
    replies = [await decide(i, side="left") for i in range(1, 4)]
    assert [reply["action"] for reply in replies] == ["stop"] * 3


async def test_recon_scan_preserves_existing_obstacle_avoidance(vision):
    config, _, depth, _, decide = vision
    depth[0] = assess(scene((130, 196, 140, 202, 0.5)), config)
    replies = [await decide(i, scan=1, side="left") for i in range(1, 4)]
    assert replies[-1]["action"] == "steer_right"
    assert replies[-1]["motion_reason"] == "avoidance_steer"
    assert replies[-1]["state"] == "obstacle"
    assert replies[-1]["turn_count"] == 1


@pytest.mark.parametrize(
    "conflict",
    [
        {"scan": 0, "side": "left"},
        {"scan": 1, "side": "right"},
        {"scan": 1},
        {"recon": None},
    ],
)
async def test_recon_rejects_replayed_or_mutated_scan_identity(vision, conflict):
    _, _, _, _, decide = vision
    await decide(1, scan=1, side="left")
    with pytest.raises(
        RiderError, match="vision_(recon_scan_changed|replay_or_configuration_changed)"
    ):
        await decide(2, **conflict)


async def test_temporal_veto_and_frame_gap_restart_the_arc_streak(vision, monkeypatch):
    _, loop, _, now, decide = vision
    state = {"action": "go"}

    def observe(*_args):
        return {
            **state,
            "state": "clear",
            "risk": "clear",
            "speed_factor": 1.0,
            "near_guard_clear": True,
            "evidence_frames": 3,
            "spatial": {"valid": True, "hard_stop": False},
            "reason": "fixture_temporal",
        }

    monkeypatch.setattr(loop, "_observe_decision", observe)
    assert (await decide(1, side="left"))["action"] == "stop"
    state["action"] = "stop"
    assert (await decide(2, side="left"))["action"] == "stop"
    state["action"] = "go"
    assert (await decide(3, side="left"))["action"] == "stop"
    now[0] += 0.6
    assert (await decide(4, side="left"))["action"] == "stop"
    assert (await decide(5, side="left"))["action"] == "stop"
    assert (await decide(6, side="left"))["action"] == "steer_left"


async def test_repeated_native_capture_and_incomplete_guard_reset_history(vision):
    _, _, depth, _, decide = vision
    for i, frame_id in enumerate(("a", "a", "b"), 1):
        row = await decide(
            i, side="left", source={"frame_id": frame_id, "camera_session": "camera"}
        )
        assert row["action"] == "stop"
    depth[0]["paths"]["guard"]["coverage_complete"] = False
    assert (
        await decide(
            4, side="left", source={"frame_id": "c", "camera_session": "camera"}
        )
    )["action"] == "stop"
    depth[0]["paths"]["guard"]["coverage_complete"] = True
    replies = [
        await decide(
            i, side="left", source={"frame_id": str(i), "camera_session": "camera"}
        )
        for i in range(5, 8)
    ]
    assert [row["action"] for row in replies] == ["stop", "stop", "steer_left"]


async def test_expired_arc_cannot_consume_scan_or_qualify_next_frame(
    vision, monkeypatch
):
    _, loop, _, now, decide = vision
    for n in (1, 2):
        assert (await decide(n, side="left"))["action"] == "stop"
    record = loop._record_decision_sample
    monkeypatch.setattr(
        loop,
        "_record_decision_sample",
        lambda *_args: now.__setitem__(0, now[0] + 0.25),
    )
    expired = await decide(3, side="left")
    assert expired["action"] == "stop"
    assert expired["valid_for_ms"] == 0
    assert expired["recon"]["scan_id"] == 0
    monkeypatch.setattr(loop, "_record_decision_sample", record)
    replies = [await decide(i, side="left") for i in range(4, 7)]
    assert [row["action"] for row in replies] == ["stop", "stop", "steer_left"]
