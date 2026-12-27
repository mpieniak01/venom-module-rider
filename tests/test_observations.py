"""Passive observation contract from synthetic native frames only."""

import hashlib
import json
from dataclasses import replace

import httpx
import pytest
from test_stream_client import DEVICE, wire
from test_stream_contract import native
from test_stream_hub import emit, setup

from venom_module_rider.age_anchor import age_anchor
from venom_module_rider.client import PiClient
from venom_module_rider.errors import RiderError
from venom_module_rider.observations import RiderObservationReader


async def test_passive_latest_returns_raw_origin_and_distinct_clocks_once():
    client, domain, profile, hub = setup(clock=lambda: 10.1)
    reader = RiderObservationReader(hub, episode_id="trial-1")
    with pytest.raises(ValueError, match="invalid_episode_id"):
        RiderObservationReader(hub, episode_id=" ")
    with pytest.raises(RiderError, match="stream_unavailable"):
        reader.latest()
    assert client.opened == 0
    async with hub.lease(domain, profile) as conn:
        with pytest.raises(RiderError, match="stream_frame_unavailable"):
            reader.latest()
        # The host clock runs on a different origin from the Pi.
        frame = replace(native(2, now=500.0), received_mono=10.0)
        frame.source.image_transform.rotation = 90
        profile["latest_frame"] = frame.source.model_dump(mode="json")
        conn.anchor = age_anchor(profile, 9.95, 10.0)
        earlier = replace(native(1, now=499.99), received_mono=9.99)
        await emit(client, earlier, frame)
        assert conn.received == 2
        metadata, raw = reader.latest()
        assert raw is frame.payload
        assert json.loads(json.dumps(metadata, allow_nan=False)) == {
            "version": 1,
            "episode_id": "trial-1",
            "source": "rider",
            "session_id": "session",
            "epoch": "session-2",
            "pipeline_revision": "3",
            "frame_id": "session-2",
            "origin_id": hashlib.sha256(raw).hexdigest(),
            "sequence": 2,
            "clock": "pi_monotonic",
            "time_kind": "capture",
            "source_ms": 499995.0,
            "age_floor_ms": 5.0,
            "received_ms": 10000.0,
            "exposure": None,
            "quality": "unknown",
            "profile": None,
            "model_version": None,
            "calibration_id": None,
            "track_id": None,
            "zone": None,
            "features": {},
        }
        assert client.opened == conn.readers == 1
        with pytest.raises(RiderError, match="stream_frame_unavailable"):
            reader.latest()
    await hub.close()


async def test_reopened_stream_requires_new_camera_epoch_to_reuse_sequence():
    client, domain, profile, hub = setup(clock=lambda: 10.0)
    reader = RiderObservationReader(hub, episode_id="trial-2")
    async with hub.lease(domain, profile):
        await emit(client, native(2, now=10.0))
        first, _ = reader.latest()
    async with hub.lease(domain, profile):
        await emit(client, native(1, now=10.0))
        with pytest.raises(RiderError, match="stream_frame_unavailable"):
            reader.latest()
    restarted = native(2, now=10.0, session="restarted")
    profile["camera_session"] = "restarted"
    profile["latest_frame"] = restarted.source.model_dump(mode="json")
    profile["_age_anchor"] = age_anchor(profile, 10.0, 10.0)
    async with hub.lease(domain, profile):
        await emit(client, restarted)
        second, _ = reader.latest()
        assert second["epoch"] != first["epoch"]
        assert second["sequence"] == first["sequence"]
        assert second["origin_id"] == first["origin_id"]
    await hub.close()


@pytest.mark.parametrize(
    "header",
    [
        b"X-Rider-Placeholder: true",
        b"X-Rider-Stale: TRUE",
        b"X-Rider-Sequence: 4",
        b"X-Rider-Frame-Age-Ms: 600",
        b"X-Rider-Frame-Age-Ms: unknown",
        b"X-Rider-Pipeline-Revision: 1",
        b"X-Rider-Camera-Session: previous",
        b"X-Rider-Transport-Epoch: 0",
    ],
)
async def test_wire_exclusions_cannot_be_lost_by_native_ingest(header):
    client, domain, profile, hub = setup(clock=lambda: 10.0)
    frame = native(now=10.0)
    content = wire(frame.payload, frame.source.model_dump(mode="json")).replace(
        b"\r\n\r\n", b"\r\n" + header + b"\r\n\r\n", 1
    )
    response = httpx.Response(
        200,
        headers={"content-type": "multipart/x-mixed-replace; boundary=rider"},
        content=content,
    )
    pi = PiClient(DEVICE, transport=httpx.MockTransport(lambda _: response))
    try:
        (incoming,) = [item async for item in pi.mjpeg()]
    finally:
        await pi.close()
    async with hub.lease(domain, profile) as conn:
        await emit(client, replace(incoming, received_mono=10.0))
        assert conn.received == 1
        reader = RiderObservationReader(hub, episode_id="trial-3")
        with pytest.raises(RiderError, match="stream_frame_unavailable"):
            reader.latest()
    await hub.close()


async def test_corruption_stale_age_and_mid_read_epoch_change_fail_closed():
    client, domain, profile, hub = setup(clock=lambda: 10.0)
    reader = RiderObservationReader(hub, episode_id="trial-4")
    async with hub.lease(domain, profile) as conn:
        await emit(client, native(now=10.0))
        key, frame = next(iter(conn.frames.items()))
        conn.frames[key] = replace(frame, payload=b"other")
        with pytest.raises(RiderError, match="stream_hash_mismatch"):
            reader.latest()
        conn.frames[key] = frame
        hub.clock = lambda: 10.5
        with pytest.raises(RiderError, match="frame_stale"):
            reader.latest()
        conn.anchor = None
        with pytest.raises(RiderError, match="stream_age_unavailable"):
            reader.latest()
        conn.anchor = profile["_age_anchor"]

        def switch_camera():
            conn.binding = (*conn.binding[:2], 3, *conn.binding[3:])
            return 10.0

        hub.clock = switch_camera
        with pytest.raises(RiderError, match="stream_epoch_changed"):
            reader.latest()
    await hub.close()


async def test_transport_loss_blocks_observation_before_async_cleanup():
    import asyncio

    from venom_module_rider.service import RiderService

    client, _, profile, hub = setup(clock=lambda: 10.0)
    service = RiderService(())
    service.client = client
    service.media_hub = hub
    reader = RiderObservationReader(hub, episode_id="trial-5")
    async with hub.lease(service, profile):
        await emit(client, native(now=10.0))
        service.cancel_pending_motion()
        assert reader.latest()[0]["sequence"] == 1
        await emit(client, native(2, now=10.0))
        service._transport_invalidated(client)
        # No await between invalidation and the attempted read.
        with pytest.raises(RiderError, match="stream_unavailable"):
            reader.latest()
        await asyncio.gather(*service.transport_cleanup)
    async with hub.lease(service, profile):
        await emit(client, native(2, now=10.0))
        assert reader.latest()[0]["sequence"] == 2
    await hub.close()
