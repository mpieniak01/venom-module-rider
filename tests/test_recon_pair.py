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

from venom_module_rider.vision_loop import VisionLoop

FRAME_COUNT = 24


async def send(worker, payload):
    worker.stdin.write(json.dumps(payload).encode() + b"\n")
    await worker.stdin.drain()


async def receive(worker):
    line = await asyncio.wait_for(worker.stdout.readline(), 10)
    assert line, (await worker.stderr.read()).decode()
    return json.loads(line)


@pytest.mark.parametrize("profile", ["legacy", "fluid"])
async def test_recon_roundtrip_executes_only_qualified_arc_then_reevaluates(
    monkeypatch, profile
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
    detected = assess(scene(), config, evidence=True)
    detected["_navigation_maps"]["gray"] = np.random.default_rng(42).integers(
        0, 255, (240, 320), dtype=np.uint8
    )
    detected.pop("_errors")
    now = [0.0]
    loop = VisionLoop(clock=lambda: now[0])
    monkeypatch.setattr(loop.depth_detector, "status", lambda: {"sha256": SHA})
    monkeypatch.setattr(
        loop.depth_detector, "detect", lambda *_args, **_kwargs: deepcopy(detected)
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
        await send(worker, {"config": policy, "frames": FRAME_COUNT})
        for _ in range(FRAME_COUNT):
            request = await receive(worker)
            assert "frame_id" in request, (request, exchanges[-1:])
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
            reply = await loop.decide("device", parsed, b"synthetic-image")
            assert reply["journey"] == request["journey"]
            assert reply["recon"] == request["recon"]
            assert len(json.dumps(reply).encode()) < 16384
            exchanges.append((request, reply))
            await send(worker, reply)
        result = await receive(worker)
        assert not result["latched"], result
        assert await worker.wait() == 0
    finally:
        if worker.returncode is None:
            worker.kill()
            await worker.wait()
        await loop.close()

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
