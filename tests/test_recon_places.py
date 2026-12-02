"""Recon carries only confirmed landmark identities across bounded scans."""

from copy import deepcopy
from io import BytesIO

import numpy as np
from PIL import Image
from test_collision_geometry import assess, scene
from test_recon import SHA, frame, settings

from venom_module_rider.recon_places import (
    MAX_PLACES,
    Observation,
    Places,
    matches,
    signature,
)
from venom_module_rider.vision_loop import VisionLoop


def textured_view(seed, *, shift=0):
    random = np.random.default_rng(seed)
    pixels = random.integers(10, 245, (168, 224), dtype=np.uint8)
    image = Image.fromarray(np.roll(pixels, shift, axis=1))
    output = BytesIO()
    image.save(output, format="JPEG", quality=92)
    return output.getvalue()


def test_nearby_textured_view_matches_but_different_views_and_blank_frames_do_not():
    view = signature(textured_view(1))
    shifted = signature(textured_view(1, shift=4))
    far = signature(textured_view(1, shift=32))
    assert view is not None and shifted is not None and far is not None
    assert matches(view, shifted)
    assert not matches(view, far)
    assert not matches(view, signature(textured_view(2)))
    plain = BytesIO()
    Image.new("L", (224, 168), color=90).save(plain, "JPEG")
    assert signature(plain.getvalue()) is None


def test_archive_is_bounded_and_ambiguous_views_do_not_return_a_place(monkeypatch):
    from venom_module_rider import recon_places

    def fake_matches(reference, current):
        return current == "ambiguous" or reference == current

    monkeypatch.setattr(recon_places, "matches", fake_matches)
    memory = Places()
    for i in range(1, MAX_PLACES + 3):
        memory, identity = memory.observe(
            Observation(i, 2 * i, str(2 * i), float(i), i)
        )
        assert identity is None
        memory, identity = memory.observe(
            Observation(i, 2 * i + 1, str(2 * i + 1), i + 0.1, i)
        )
        assert identity == i
    assert len(memory.entries) == MAX_PLACES
    assert memory.entries[0][0] == 3
    memory, _ = memory.observe(Observation(50, 1000, "a", 100.0, "ambiguous"))
    _, identity = memory.observe(Observation(50, 1001, "b", 100.1, "ambiguous"))
    assert identity is None


async def test_loop_uses_two_distinct_captures_to_reidentify_a_prior_view(monkeypatch):
    config, clock = settings(), [1.0]
    depth = assess(scene(), config)
    loop = VisionLoop(clock=lambda: clock[0])
    monkeypatch.setattr(loop.depth_detector, "status", lambda: {"sha256": SHA})
    monkeypatch.setattr(
        loop.depth_detector, "detect", lambda *_a, **_kw: deepcopy(depth)
    )
    image_a, image_b = textured_view(5), textured_view(6)
    try:
        replies = []
        scans = [
            (1, image_a, image_a),
            (2, image_b, image_b),
            (3, image_a, textured_view(5, shift=2)),
        ]
        sequence = 0
        for scan, first, second in scans:
            for image in (first, second):
                sequence += 1
                clock[0] += 0.07
                capture = frame(config, sequence, scan=scan, side="left")
                replies.append(await loop.decide("device", capture, image))
        assert [row.get("recon_place", {}).get("id") for row in replies] == [
            None,
            1,
            None,
            2,
            None,
            1,
        ]
        assert [row["action"] for row in replies] == ["stop"] * 6
        assert all("_navigation_maps" not in row for row in replies)
    finally:
        await loop.close()
