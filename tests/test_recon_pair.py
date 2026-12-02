"""Run Venom decisions through the paired Pi recon lease with fake outputs."""

import asyncio
import json
import os
from copy import deepcopy
from pathlib import Path

import numpy as np
import pytest
from test_collision_geometry import PERCEPTION, ROI, assess, scene
from test_recon import SHA, frame, settings
from test_recon_places import textured_view

from venom_module_rider.vision_loop import VisionLoop

FRAME_COUNT = 24


async def send(worker, payload):
    worker.stdin.write(json.dumps(payload).encode() + b"\n")
    await worker.stdin.drain()


async def receive(worker):
    line = await asyncio.wait_for(worker.stdout.readline(), 10)
    assert line, (await worker.stderr.read()).decode()
    return json.loads(line)


async def run_pair(
    monkeypatch, profile, scenes, choose_scene, *, frames, probes=0, image_for=None
):
    pi_root = os.getenv("RIDER_COLLISION_PI_ROOT")
    pi_python = os.getenv("RIDER_COLLISION_PI_PYTHON")
    if not pi_root or not pi_python:
        pytest.skip("Explicit paired Pi checkout/interpreter; mock outputs only")

    config = settings()
    behavior = {"version": 1, "profile_id": profile, "profile_revision": 1}
    policy = {
        "revision": 5,
        "mode": "drive",
        "verified": True,
        "calibration_id": "fixture",
        "model_sha256": SHA,
        "speed": 0.1,
        "max_motion_ms": 150,
        "decision_budget_ms": 300,
        "corridor": list(ROI),
        "avoidance": config.model_dump(mode="json"),
        "perception": PERCEPTION.model_dump(mode="json"),
        "behavior": behavior,
    }
    gray = np.random.default_rng(42).integers(0, 255, (240, 320), dtype=np.uint8)
    observations = {}
    for name, depth in scenes.items():
        observation = assess(depth, config, evidence=True)
        observation["_navigation_maps"]["gray"] = gray
        observation.pop("_errors")
        observations[name] = observation
    detected = [observations["clear"]]
    now = [0.0]
    loop = VisionLoop(clock=lambda: now[0])
    monkeypatch.setattr(loop.depth_detector, "status", lambda: {"sha256": SHA})
    monkeypatch.setattr(
        loop.depth_detector, "detect", lambda *_args, **_kwargs: deepcopy(detected[0])
    )
    worker = await asyncio.create_subprocess_exec(
        pi_python,
        str(Path(pi_root) / "tests/fixtures/replay_recon_lease.py"),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    exchanges = []
    try:
        await send(
            worker, {"config": policy, "frames": frames, "probe_after_stop": probes}
        )
        for _ in range(frames):
            request = await receive(worker)
            if "outputs" in request:
                result = request
                break
            detected[0] = observations[choose_scene(request, exchanges)]
            now[0] = request["captured"] + 0.003
            current = frame(
                config,
                request["sequence"],
                frame_id=request["frame_id"],
                run_id="paired-recon",
                deadline_ms=300,
                journey=request["journey"],
                recon=request["recon"],
                motion_phase=request["motion_phase"],
                behavior=behavior,
            )
            # Exercise the serialized frame accepted by the real decision route.
            parsed = type(current).model_validate_json(current.model_dump_json())
            payload = (
                image_for(exchanges) if image_for is not None else b"synthetic-image"
            )
            reply = await loop.decide("device", parsed, payload)
            assert reply["journey"] == request["journey"]
            assert reply["recon"] == request["recon"]
            assert len(json.dumps(reply).encode()) < 16384
            exchanges.append((request, reply))
            await send(worker, reply)
        else:
            result = await receive(worker)
        assert await asyncio.wait_for(worker.wait(), 10) == 0
        return result, exchanges
    finally:
        if worker.returncode is None:
            worker.kill()
            await worker.wait()
        await loop.close()


@pytest.mark.parametrize("profile", ["legacy", "fluid"])
async def test_recon_roundtrip_executes_only_qualified_arc_then_reevaluates(
    monkeypatch, profile
):
    result, exchanges = await run_pair(
        monkeypatch,
        profile,
        {"clear": scene()},
        lambda *_args: "clear",
        frames=FRAME_COUNT,
    )
    assert not result["latched"], result
    assert len(exchanges) == FRAME_COUNT
    outputs = result["outputs"]
    (arc,) = (i for i, output in enumerate(outputs) if output[0] == "steer")
    assert outputs[arc][1] == "left"
    assert result["journey"]["maneuver_epoch"] == 0
    assert result["journey"]["recon"]["turns"] == 1
    assert [outputs[i][0] for i in (arc - 2, arc - 1)] == ["zero", "zero"]
    assert [
        exchanges[i][1]["maneuver_clear_count"] for i in range(arc - 2, arc + 1)
    ] == [
        1,
        2,
        3,
    ]
    requalified = [
        outputs[i][0]
        for i in range(arc + 1, FRAME_COUNT)
        if exchanges[i][0]["motion_phase"] == "ready"
    ]
    assert requalified[:3] == ["zero", "zero", "go"]


def scene_for_avoidance(request, exchanges):
    if request["probe_only"] or not any(
        reply["action"] == "go" for _, reply in exchanges
    ):
        return "clear"
    epoch = request["journey"]["maneuver_epoch"]
    if epoch >= 2:
        return "blocked"
    corrected = any(
        sent["journey"]["maneuver_epoch"] == epoch
        and reply["motion_reason"] == "avoidance_steer"
        and reply["action"].startswith("steer_")
        for sent, reply in exchanges
    )
    return "clear" if corrected else ("left", "right")[epoch]


@pytest.mark.parametrize("profile", ["legacy", "fluid"])
async def test_recon_replays_two_obstacles_then_stays_stopped_at_a_blocked_exit(
    monkeypatch, profile
):
    result, exchanges = await run_pair(
        monkeypatch,
        profile,
        {
            "clear": scene(),
            "left": scene((130, 196, 140, 202, 0.5)),
            "right": scene((180, 196, 190, 202, 0.5)),
            "blocked": scene((155, 219, 165, 226, 0.5)),
        },
        scene_for_avoidance,
        frames=100,
        probes=8,
    )
    corrections = [
        (request["journey"]["maneuver_epoch"], reply["action"])
        for request, reply in exchanges
        if reply["motion_reason"] == "avoidance_steer"
        and reply["action"].startswith("steer_")
    ]
    assert corrections == [(0, "steer_right"), (1, "steer_left")]
    assert result["journey"]["maneuver_epoch"] == 2, result
    assert result["latched"] is True, result["reason"]
    assert result["journey"]["state"] == "blocked"
    assert result["reason"] == "recon_no_safe_exit"
    assert [(out[0], out[1]) for out in result["outputs"] if out[0] == "steer"] == [
        ("steer", "right"),
        ("steer", "left"),
    ]
    blocked = [
        (reply["action"], reply["motion_reason"])
        for request, reply in exchanges
        if request["journey"]["maneuver_epoch"] == 2 and not request["probe_only"]
    ]
    assert blocked == [("stop", "avoidance_near_guard")] * 5
    assert [out[0] for out in result["outputs"][-6:]] == ["zero"] * 5 + ["halt"]
    assert sum(out == ["halt"] for out in result["outputs"]) == 1
    assert any(
        request["probe_only"] and reply["action"] == "go"
        for request, reply in exchanges
    )


async def test_recon_revisits_a_recognized_view_and_selects_its_other_side(monkeypatch):
    first_view, other_view = textured_view(5), textured_view(6)
    return_view = textured_view(5, shift=2)
    views = (first_view, other_view, return_view)

    def arcs(exchanges):
        return [
            row["action"]
            for _, row in exchanges
            if row["motion_reason"] == "recon_heading_clear"
        ]

    result, exchanges = await run_pair(
        monkeypatch,
        "legacy",
        {"clear": scene(), "blocked": scene((155, 219, 165, 226, 0.5))},
        lambda _, history: "blocked" if len(arcs(history)) >= 3 else "clear",
        frames=100,
        image_for=lambda history: views[min(len(arcs(history)), 2)],
    )
    assert arcs(exchanges) == ["steer_left", "steer_right", "steer_right"]
    assert result["journey"]["recon"]["places"] == 2
    assert result["journey"]["recon"]["revisits"] == 1
    assert [row[1] for row in result["outputs"] if row[0] == "steer"] == [
        "left",
        "right",
        "right",
    ]
