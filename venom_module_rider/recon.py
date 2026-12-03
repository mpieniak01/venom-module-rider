"""Qualify Pi-requested reconnaissance arcs with current collision evidence."""

from .errors import RiderError

CLEAR_FRAMES = 3
MAX_CAPTURE_GAP_S = 0.5
ARC_GRANTED = "recon_heading_clear"


def begin_scan(request, previous, state):
    """Keep scan IDs monotonic and initialize each frame's scan evidence."""
    if request is None:
        return
    old = previous.get("recon") if previous else None
    same_scan = old is not None and request.scan_id == old["id"]
    if old is not None and (
        request.scan_id < old["id"] or (same_scan and request.side != old["side"])
    ):
        raise RiderError("vision_recon_scan_changed", 409)
    state["recon"] = {
        "id": request.scan_id,
        "side": request.side,
        "granted": old is not None and same_scan and old["granted"] is True,
        "samples": (),
    }


def _no_recess(evidence):
    pixels = evidence.get("farther_outlier_pixels")
    return type(pixels) is int and pixels == 0


def _clear_path(paths, key):
    row = paths.get(key)
    return (
        isinstance(row, dict)
        and row.get("state") == "clear"
        and row.get("coverage_complete") is True
        and row.get("geometry") == "image_collision_corridor"
        and type(row.get("zone_pixels")) is int
        and row["zone_pixels"] >= 64
        and _no_recess(row)
    )


def _temporal_allows_arc(temporal):
    if temporal is None:
        return True
    spatial = temporal.get("spatial", {})
    return (
        temporal["action"] == "go"
        and temporal["state"] == "clear"
        and temporal["risk"] == "clear"
        and temporal["speed_factor"] == 1
        and temporal["near_guard_clear"] is True
        and temporal["evidence_frames"] >= CLEAR_FRAMES
        and spatial.get("valid") is True
        and spatial.get("hard_stop") is not True
    )


def usable_scan_view(run, result, signals, temporal):
    # The existing collision planner has verified the geometry identity
    # and mirrored the paths when it issues one of these clear reasons.
    return (
        signals.permitted
        and signals.reason in {"clear_frames_pending", "clear_frames_ready"}
        and run.frame.motion_phase == "ready"
        and result.get("raw_state", result["state"]) == "clear"
        and _no_recess(result)
        and all(_clear_path(result["paths"], key) for key in ("center", "guard"))
        and _temporal_allows_arc(temporal)
    )


def _append_sample(run, source):
    now = run.now - run.frame.age_ms / 1000
    frame = source["frame_id"] if source is not None else run.frame.frame_id
    sequence = run.frame.sequence
    scan = run.state["recon"]
    previous = run.previous.get("recon") if run.previous else None
    history = previous["samples"] if previous and previous["id"] == scan["id"] else ()
    if history:
        last_time, last_seq, _ = history[-1]
        if (
            not 0 < now - last_time <= MAX_CAPTURE_GAP_S
            or sequence != last_seq + 1
            or any(seen == frame for _, _, seen in history)
        ):
            history = ()
    samples = (*history, (now, sequence, frame))
    scan["samples"] = samples
    return len(samples)


def qualify_scan(run, result, signals, temporal, source):
    """Replace clear-scene straight motion with one bounded requested arc."""
    request = run.frame.recon
    if request is None or request.side is None:
        return
    if result["state"] != "clear":
        # The normal obstacle planner keeps its qualified corrections and
        # terminal reasons. A degraded forward suggestion cannot leave a scan.
        if signals.action in {"go", "slow"}:
            signals.action, signals.reason = "stop", result["reason"]
        return

    scan = run.state["recon"]
    count = (
        _append_sample(run, source)
        if not scan["granted"]
        and usable_scan_view(run, result, signals, temporal)
        and _clear_path(result["paths"], request.side)
        else 0
    )
    granted = count >= CLEAR_FRAMES
    if granted:
        scan["granted"] = True
    signals.action = f"steer_{request.side}" if granted else "stop"
    signals.reason = ARC_GRANTED if granted else "recon_scanning"
    result.update(
        maneuver_clear_count=count,
        maneuver_phase=signals.reason,
    )


def expire_scan(state, reason):
    """Expired output cannot advance scan history or consume an arc."""
    scan = state.get("recon")
    if scan is not None:
        scan["samples"] = ()
        if reason == ARC_GRANTED:
            scan["granted"] = False
