"""Native profile proxy and media consumers; Pi remains the only live authority."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse
from pydantic import Field, StrictBool, StrictInt, ValidationError

from ..age_anchor import age_anchor
from ..errors import RiderError
from ..preview_metadata import analysis_header
from ..sample_sources import native_ticket
from ..service import CAMERA_PIPELINE_PATH
from ..stream_contract import (
    PipelineAction,
    SourceReference,
    StreamModel,
    source_headers,
)
from ..stream_contract import PipelineProfile as PipelineProfile
from ..stream_hub import MAX_FRAME_AGE_MS
from .routing import RiderRoute

router = APIRouter(route_class=RiderRoute)
logger = logging.getLogger(__name__)

# Rejected inputs do not end a healthy media subscription. They also do not
# produce a part: browser freshness keeps aging until a new valid source arrives.
TRANSIENT_PREVIEW_ERRORS = {
    "frame_stale",
    "vision_busy",
    "vision_frame_expired",
    "vision_decision_expired",
    "vision_inference_unavailable",
    "vision_inference_timeout",
    "stream_frame_unavailable",
    "stream_disconnected",
}


@router.get("/camera/pipeline")
async def pipeline_status(request: Request):
    status = await request.app.state.rider.pipeline(force=True)
    reactions = getattr(request.app.state, "rider_presence_reactions", None)
    if reactions is not None:
        camera_session = (
            status.get("camera_session") if status.get("state") == "active" else None
        )
        status["presence_reaction"] = reactions.result_for_camera(camera_session)
    return {key: value for key, value in status.items() if not key.startswith("_")}


@router.post("/camera/pipeline")
async def pipeline_action(request: Request):
    try:
        body = PipelineAction.model_validate(await request.json())
    except (ValueError, ValidationError) as exc:
        raise RiderError("camera_pipeline_invalid_request", 400) from exc
    return await request.app.state.rider.configure_pipeline(
        body.model_dump(exclude_none=True), request.headers.get("X-Rider-Session")
    )


class CameraPowerRequest(StreamModel):
    enabled: StrictBool
    session: Annotated[str, Field(min_length=1, max_length=160)]
    revision: Annotated[StrictInt, Field(ge=1, le=2**53 - 1)]


def camera_power_state(domain, *, unsupported=False):
    """Report the last observed Pi pipeline state without contacting the device."""
    result = {
        "available": None,
        "enabled": None,
        "streaming": False,
        "reason": "unknown",
        "controllable": False,
        "session": domain.session,
        "revision": None,
        "frame_age_seconds": None,
    }
    if domain.device is None:
        return {**result, "available": False, "reason": "unavailable"}
    if domain.switching or domain.native_admission_mutating:
        return {**result, "reason": "transition"}
    cached = domain.cache.get(CAMERA_PIPELINE_PATH)
    observation = domain.read_observations.get(CAMERA_PIPELINE_PATH)
    if unsupported or (
        observation is not None
        and observation is domain.pipeline_unsupported_observation
    ):
        return {**result, "available": True, "reason": "unsupported"}
    if observation and (cached is None or observation[0] > cached[0]):
        return {
            **result,
            "available": True if observation[2] else None,
            "reason": "unknown" if observation[2] else "unreachable",
        }
    if cached is None:
        return result
    observed_at, response = cached
    now = time.monotonic()
    if now - observed_at > 60:
        return {**result, "reason": "stale"}
    status = response["data"]
    if (
        status.get("contract_id") != "rider.camera_pipeline"
        or status.get("contract_version") != 1
    ):
        return {**result, "available": True, "reason": "unsupported"}
    state = status.get("state")
    enabled = (
        True
        if state in {"active", "waiting_frame"}
        else False
        if state == "stopped"
        else None
    )
    revision = status.get("power_revision")
    revision = revision if type(revision) is int and 1 <= revision < 2**53 else None
    anchor = age_anchor(
        status,
        response.get("_rider_request_started_mono"),
        response.get("_rider_response_received_mono"),
    )
    age = (
        max(0.0, anchor.frame_age_ms / 1000 + now - anchor.request_started_mono)
        if anchor is not None
        else None
    )
    streaming = state == "active" and age is not None and age * 1000 < MAX_FRAME_AGE_MS
    reason = (
        "live"
        if streaming
        else "powered_off"
        if enabled is False
        else "starting"
        if state == "waiting_frame"
        else "frame_expired"
        if enabled is True
        else "error"
        if state == "failed"
        else state
        if state in {"starting", "stopping", "error"}
        else "unknown"
    )
    return {
        **result,
        "available": True,
        "enabled": enabled,
        "streaming": streaming,
        "reason": reason,
        "controllable": enabled is not None
        and revision is not None
        and type(status.get("revision")) is int
        and status["revision"] >= 1,
        "revision": revision,
        "frame_age_seconds": age,
    }


@router.get("/camera/power")
async def camera_power(request: Request, refresh: bool = False):
    domain = request.app.state.rider
    unsupported = False
    if refresh and domain.device is not None:
        status = await domain.pipeline(force=True)
        unsupported = not status.get("supported")
    return camera_power_state(domain, unsupported=unsupported)


@router.post("/camera/power")
async def set_camera_power(request: Request, body: CameraPowerRequest):
    domain = request.app.state.rider
    domain.check_session(body.session)
    header = request.headers.get("X-Rider-Session")
    if header is not None:
        domain.check_session(header)
    status = await domain.pipeline(force=True)
    if not status.get("supported"):
        raise RiderError("camera_pipeline_unsupported", 503)
    if status.get("power_revision") != body.revision:
        raise RiderError(
            "camera_pipeline_power_revision_conflict",
            409,
            {"current_revision": status.get("power_revision")},
        )
    current = camera_power_state(domain)
    if not current["controllable"]:
        raise RiderError("camera_pipeline_busy", 409)
    if current["enabled"] is not body.enabled:
        action = PipelineAction(
            contract_version=1,
            request_id=uuid.uuid4().hex,
            expected_revision=status["revision"],
            expected_power_revision=body.revision,
            action="start" if body.enabled else "stop",
        )
        await domain.configure_pipeline(
            action.model_dump(exclude_none=True), body.session
        )
        # The response reports observed state, including unfinished teardown.
        domain.check_session(body.session)
        await domain.pipeline(force=True)
    domain.check_session(body.session)
    return camera_power_state(domain)


async def native_pipeline(domain, *, device=None, source=None, preparing=False):
    if device is not None and domain.transport().device.id != device:
        raise RiderError("stream_device_not_selected", 409)
    # Preparation runs before the first RAM capture and must not inherit a
    # cached status from the preceding camera session. It is not a per-frame poll.
    pipeline = await domain.pipeline(force=preparing)
    if source is not None and (
        pipeline.get("revision") != source.pipeline_revision
        or pipeline.get("transport_epoch") != source.transport_epoch
        or pipeline.get("camera_session") != source.camera_session
    ):
        pipeline = await domain.pipeline(force=True)
    if not pipeline.get("supported"):
        raise RiderError("camera_pipeline_unsupported", 503)
    active = (
        pipeline.get("active_profile")
        or (pipeline.get("profile") if preparing else {})
        or {}
    )
    if active.get("remote_transport") != "mjpeg":
        raise RiderError("stream_not_selected", 409)
    return pipeline


async def snapshot_decision_allowed(domain, device):
    """A late legacy sender cannot bypass the selected Pi's live transport."""
    selected = getattr(domain, "device", None)
    if selected is None or selected.id != device or not hasattr(domain, "pipeline"):
        return
    pipeline = await domain.pipeline()
    if pipeline.get("supported"):
        profile = pipeline.get("active_profile") or pipeline.get("profile") or {}
        if profile.get("analysis_location") == "local":
            raise RiderError("vision_remote_disabled", 409)
        if profile.get("remote_transport") == "mjpeg":
            raise RiderError("vision_transport_mismatch", 409)


def multipart(payload, headers):
    lines = [
        "--rider",
        "Content-Type: image/jpeg",
        f"Content-Length: {len(payload)}",
        *(f"{key}: {value}" for key, value in headers.items()),
        "",
        "",
    ]
    return "\r\n".join(lines).encode("ascii") + payload + b"\r\n"


async def processed_native(request, connection, incoming):
    """A live Pi result wins; diagnostics never create another motion run."""
    from ..depth_detector import PerceptionSettings
    from ..vision_contract import VisionFrame
    from .vision_preview import diagnostic_preview_allowed
    from .vision_routes import loop_goals

    domain, loop, hub = (
        request.app.state.rider,
        request.app.state.rider_vision,
        request.app.state.rider_stream,
    )
    policy = (await domain.read("/api/navigation/config", 0.2))["data"]
    models = getattr(request.app.state, "rider_models", None)
    if models is not None:
        models.observe_policy(domain.transport().device.id, policy)
    corridor, revision = tuple(policy["corridor"]), policy["revision"]
    status = (await domain.read("/api/navigation/status", 0.2))["data"]
    run_id = status.get("run_id")
    if status.get("running") is True and status.get("stale") is not True and run_id:
        row = await loop.wait_for_preview(
            domain.transport().device.id,
            corridor=corridor,
            revision=revision,
            run_id=run_id,
            timeout=0.3,
        )
        if row is None or not isinstance(row[2].get("source"), dict):
            raise RiderError("vision_busy", 429)
        source = SourceReference.model_validate(row[2]["source"])
        incoming = await hub.frame(connection, source=source, timeout=0.05)
        image, result, elapsed = row[1], row[2], row[3]
    else:
        goals = await loop_goals(domain, force=False)
        if not await diagnostic_preview_allowed(domain, status, goals):
            raise RiderError("vision_busy", 429)
        # Status/configuration I/O may outlive the candidate selected by the
        # receiver. In diagnostic mode choose the latest source AFTER those
        # awaits; a live Pi result above still pins its exact original source.
        incoming = await hub.frame(connection, timeout=0.5)
        payload = await hub.canonical_frame(connection, incoming)
        _require_open_stream(connection)
        ticket = native_ticket(domain, payload, source_headers(incoming, hub.clock()))
        age = incoming.age_ms(hub.clock())
        if age >= 300:
            raise RiderError("frame_stale", 409)
        frame = VisionFrame(
            protocol_version=1,
            # Configuration edits do not restart the camera. A diagnostic run
            # must still change, or the previous policy's signature rejects every
            # subsequent frame as replay/configuration_changed indefinitely.
            run_id="native-preview-"
            + hashlib.sha256(
                f"{incoming.source.camera_session}:{revision}".encode()
            ).hexdigest()[:40],
            frame_id=incoming.source.frame_id,
            sequence=incoming.source.sequence,
            config_revision=revision,
            age_ms=age,
            deadline_ms=300,
            mode="observe",
            corridor=corridor,
            perception=PerceptionSettings.model_validate(policy.get("perception", {})),
            behavior=policy.get("behavior", {}),
        )

        async def infer():
            return await _infer_native_preview(
                domain, loop, incoming, frame, payload, ticket, (corridor, revision)
            )

        result = dict(
            await loop.share_snapshot(
                (
                    "native-preview",
                    domain.session,
                    domain.epoch,
                    incoming.source.identity(),
                    tuple(corridor),
                    revision,
                    frame.perception.model_dump_json(),
                ),
                infer,
            )
        )
        image = result.pop("_preview", None)
        result.update(result.pop("_preview_analysis", {}))
        if image is None:
            raise RiderError(result["reason"], 503)
        elapsed = result["inference_ms"]
        result["preview_only"] = True
    _require_open_stream(connection)
    if incoming.age_ms(hub.clock()) >= MAX_FRAME_AGE_MS:
        raise RiderError("frame_stale", 409)
    headers = {
        **source_headers(
            incoming, hub.clock(), source="venom", max_age_ms=MAX_FRAME_AGE_MS
        ),
        "x-rider-run-id": result["run_id"],
        "x-rider-config-revision": str(result["config_revision"]),
        "x-rider-vision-state": result["state"],
        "x-rider-vision-reason": result["reason"],
        "x-rider-vision-inference-ms": str(elapsed),
        "x-rider-vision-action": "stop",
        **(
            {"x-rider-capture-key": result["capture_key"]}
            if result.get("capture_key")
            else {}
        ),
        "x-rider-analysis-json": analysis_header(result),
    }
    return incoming, image, headers


@router.get("/camera/stream/{kind}")
async def browser_stream(kind: Literal["raw", "venom"], request: Request):
    """Bind one browser response to the selected pipeline before producing parts."""
    domain, hub = request.app.state.rider, request.app.state.rider_stream
    pipeline = await native_pipeline(domain)
    if (
        kind == "venom"
        and (pipeline.get("active_profile") or {}).get("analysis_location") != "venom"
    ):
        raise RiderError("vision_remote_disabled", 409)
    binding = hub.binding(domain, pipeline)
    return StreamingResponse(
        _browser_parts(kind, request, domain, hub, pipeline, binding),
        media_type="multipart/x-mixed-replace; boundary=rider",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


async def _browser_parts(kind, request, domain, hub, pipeline, binding):
    """Yield distinct fresh parts while retaining the exact stream binding."""
    async with hub.lease(domain, pipeline) as connection:
        previous = None
        last_rejection_log = float("-inf")
        while not await request.is_disconnected():
            if hub.binding(domain, pipeline) != binding:
                return
            frame = None
            try:
                frame = await hub.frame(connection, after=previous, timeout=0.5)
                part = (
                    await processed_native(request, connection, frame)
                    if kind == "venom"
                    else await _raw_browser_part(
                        domain, hub, pipeline, binding, connection, frame
                    )
                )
                if part is None:
                    return
                frame, payload, headers = part
                if frame.source.identity() == previous:
                    # A slower model must not retransmit a cached result as
                    # a fresh source part or spin at full CPU.
                    await asyncio.sleep(0.02)
                    continue
                previous = frame.source.identity()
                yield multipart(payload, headers)
            except RiderError as exc:
                if _transient_error(connection, exc):
                    # Skip work for this source; do not replay the preceding
                    # JPEG or reset its age. The ingest continues latest-only.
                    previous, last_rejection_log = _skipped_source(
                        hub, kind, connection, exc, frame, previous, last_rejection_log
                    )
                    await asyncio.sleep(0.02)
                    continue
                logger.warning(
                    "Native %s preview ended: %s received=%s rejected=%s "
                    "reconnects=%s closed=%s",
                    kind,
                    exc.code,
                    connection.received,
                    connection.rejected,
                    connection.reconnects,
                    connection.closed,
                )
                return


async def _raw_browser_part(domain, hub, pipeline, binding, connection, frame):
    """Build one raw part or terminate when age or binding is no longer valid."""
    payload = await hub.canonical_frame(connection, frame)
    if frame.age_ms(hub.clock()) >= MAX_FRAME_AGE_MS:
        return
    headers = source_headers(frame, hub.clock(), max_age_ms=MAX_FRAME_AGE_MS)
    if connection.closed or hub.binding(domain, pipeline) != binding:
        return
    ticket = native_ticket(domain, payload, headers)
    if ticket:
        headers["x-rider-capture-key"] = ticket
    return frame, payload, headers


def _skipped_source(hub, kind, connection, exc, frame, previous, last_rejection_log):
    """Retire the rejected source and retain the existing warning throttle."""
    if frame is not None:
        previous = frame.source.identity()
    if hub.clock() - last_rejection_log >= 2:
        logger.warning(
            "Native %s preview skipped source: %s received=%s "
            "rejected=%s reconnects=%s",
            kind,
            exc.code,
            connection.received,
            connection.rejected,
            connection.reconnects,
        )
        last_rejection_log = hub.clock()
    return previous, last_rejection_log


def _transient_error(connection, exc):
    """Retry only the pre-existing transient errors on an open connection."""
    return not connection.closed and exc.code in TRANSIENT_PREVIEW_ERRORS


async def _infer_native_preview(
    domain, loop, incoming, frame, payload, ticket, cache_policy
):
    """Reuse only the identical native source or infer within its original frame."""
    corridor, revision = cache_policy
    cached = loop.preview(
        domain.transport().device.id,
        corridor=corridor,
        revision=revision,
    )
    if cached and cached[2].get("source") == (
        incoming.source.reference().model_dump(mode="json")
    ):
        return {**cached[2], "_preview": cached[1], "inference_ms": cached[3]}
    return await loop.decide(
        domain.transport().device.id,
        frame,
        payload,
        with_preview=True,
        input_ticket=ticket,
        source_key=(
            incoming.source.identity(),
            incoming.source.image_transform.model_dump_json(),
        ),
        source_reference=incoming.source.reference().model_dump(mode="json"),
    )


def _require_open_stream(connection):
    """Reject retired stream epochs before publishing or annotating their data."""
    if connection.closed:
        raise RiderError("stream_epoch_changed", 409)
