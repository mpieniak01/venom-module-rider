"""Passive, single-frame ObservationV1 export from the existing native stream."""

from __future__ import annotations

import math

from .errors import RiderError
from .stream_contract import NativeFrame
from .stream_hub import MAX_FRAME_AGE_MS, NativeStreamHub, StreamConnection


class RiderObservationReader:
    """One cursor per episode on the hub's event loop. Never acquires a lease."""

    def __init__(self, hub: NativeStreamHub, *, episode_id: str):
        if not isinstance(episode_id, str) or not episode_id.strip():
            raise ValueError("invalid_episode_id")
        self._hub = hub
        self._episode_id = episode_id
        self._epoch: str | None = None
        self._sequence = 0

    def latest(self) -> tuple[dict[str, object], bytes]:
        """Return metadata and original JPEG or raise RiderError without waiting."""
        hub = self._hub
        conn = hub.connection
        if (
            hub.closed
            or conn is None
            or conn.closed
            or conn.transport_invalidated
            or conn.error
            or conn.reader is None
            or conn.reader.done()
        ):
            raise RiderError("stream_unavailable", 503)
        binding = conn.binding
        frame = next(reversed(conn.frames.values()), None)
        if frame is None or not frame.observation_eligible:
            raise RiderError("stream_frame_unavailable")

        source = frame.source
        epoch = f"{source.camera_session}-{source.transport_epoch}"
        if self._epoch == epoch and source.sequence <= self._sequence:
            raise RiderError("stream_frame_unavailable")
        frame.validate_payload()
        now = hub.clock()
        if (
            hub.closed
            or hub.connection is not conn
            or conn.closed
            or conn.transport_invalidated
            or conn.binding != binding
            or binding[2:]
            != (source.transport_epoch, source.camera_session, source.pipeline_revision)
            or getattr(conn.domain, "session", None) != binding[1]
            or conn.frames.get(source.identity()) is not frame
            or conn.sequence != source.sequence
        ):
            raise RiderError("stream_epoch_changed")

        _check_age(conn, frame, now)
        self._epoch, self._sequence = epoch, source.sequence
        return _metadata(self._episode_id, epoch, frame), frame.payload


def _check_age(conn: StreamConnection, frame: NativeFrame, now: float) -> None:
    anchor = conn.anchor
    if anchor is None or anchor.authority() != conn.binding[2:]:
        raise RiderError("stream_age_unavailable", 503)
    if (
        not math.isfinite(now)
        or not 0 <= frame.received_mono <= now
        or frame.age_ms(now) >= MAX_FRAME_AGE_MS
    ):
        raise RiderError("frame_stale")


def _metadata(episode_id: str, epoch: str, frame: NativeFrame) -> dict[str, object]:
    source = frame.source
    return {
        "version": 1,
        "episode_id": episode_id,
        "source": "rider",
        "session_id": source.camera_session,
        "epoch": epoch,
        "pipeline_revision": str(source.pipeline_revision),
        "frame_id": source.frame_id,
        "origin_id": source.sha256,
        "sequence": source.sequence,
        "clock": "pi_monotonic",
        "time_kind": "capture",
        "source_ms": source.captured_monotonic_ns / 1e6,
        # The hub may include an upper estimate from a status RTT in age_ms().
        # Only the Pi's own elapsed time is a known lower bound at host receipt.
        "age_floor_ms": source.frame_age_ms,
        "received_ms": frame.received_mono * 1000,
        "exposure": None,
        "quality": "unknown",
        "profile": None,
        "model_version": None,
        "calibration_id": None,
        "track_id": None,
        "zone": None,
        "features": {},
    }
