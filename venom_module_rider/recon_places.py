"""Bounded recognition of a similar camera view during a stopped recon scan."""

from dataclasses import dataclass, replace
from importlib import import_module
from io import BytesIO
from types import ModuleType

import numpy as np
from PIL import Image

from .recon import MAX_CAPTURE_GAP_S, usable_scan_view


def _load_opencv() -> ModuleType | None:
    try:
        return import_module("cv2")
    except ImportError:
        return None


cv2 = _load_opencv()

VIEW_SIZE = (224, 168)
MAX_PLACES = 12
MIN_POINTS = 14
MIN_BUDGET_MS = 60


@dataclass(frozen=True)
class View:
    points: np.ndarray
    descriptors: np.ndarray


@dataclass(frozen=True)
class Observation:
    scan_id: int
    sequence: int
    frame_id: str
    captured: float
    view: View

    def follows(self, previous):
        return (
            self.scan_id == previous.scan_id
            and self.sequence == previous.sequence + 1
            and self.frame_id != previous.frame_id
            and 0 < self.captured - previous.captured <= MAX_CAPTURE_GAP_S
        )


@dataclass(frozen=True)
class Places:
    entries: tuple[tuple[int, View], ...] = ()
    next_id: int = 1
    previous: Observation | None = None

    def interrupt(self):
        return replace(self, previous=None)

    def observe(self, sample):
        updated = replace(self, previous=sample)
        if (
            self.previous is None
            or not sample.follows(self.previous)
            or not matches(self.previous.view, sample.view)
        ):
            return updated, None
        known = [place for place, view in self.entries if matches(view, sample.view)]
        if len(known) > 1:
            return updated, None
        if known:
            return updated, known[0]
        entries = (*self.entries, (self.next_id, sample.view))[-MAX_PLACES:]
        return replace(updated, entries=entries, next_id=self.next_id + 1), self.next_id


def signature(payload):
    """Retain distributed feature points and descriptors, with no image archive."""
    if cv2 is None:
        return None
    try:
        with Image.open(BytesIO(payload)) as image:
            if min(image.size) < 64 or max(image.size) > 1920:
                return None
            image.draft("L", VIEW_SIZE)
            gray = np.asarray(
                image.convert("L").resize(VIEW_SIZE, Image.Resampling.BILINEAR)
            )
        orb = cv2.ORB.create(nfeatures=120, edgeThreshold=15, fastThreshold=24)
        points, descriptors = orb.detectAndCompute(gray, None)
    except (OSError, ValueError, Image.DecompressionBombError, cv2.error):
        return None
    if descriptors is None or len(points) < MIN_POINTS:
        return None
    locations = np.asarray([point.pt for point in points], dtype=np.float32)
    return View(locations, descriptors)


def matches(reference, current):
    """Recognize near-aligned views via unique, spread-out feature matches."""
    if cv2 is None:
        return False
    try:
        pairs = cv2.BFMatcher(cv2.NORM_HAMMING).knnMatch(
            reference.descriptors, current.descriptors, k=2
        )
    except cv2.error:
        return False
    accepted = sorted(
        (
            pair[0]
            for pair in pairs
            if len(pair) == 2
            and pair[0].distance < 0.75 * pair[1].distance
            and pair[0].distance <= 48
        ),
        key=lambda match: match.distance,
    )
    unique: dict[int, int] = {}
    for match in accepted:
        unique.setdefault(match.trainIdx, match.queryIdx)
    if len(unique) < MIN_POINTS:
        return False

    original = reference.points[list(unique.values())]
    delta = current.points[list(unique)] - original
    shift = np.median(delta, axis=0)
    if np.linalg.norm(shift) > 18:
        return False
    inliers = np.linalg.norm(delta - shift, axis=1) <= 4
    if int(inliers.sum()) < max(MIN_POINTS, len(unique) * 0.65):
        return False
    coverage = np.ptp(original[inliers], axis=0)
    return bool(coverage[0] >= 54 and coverage[1] >= 38)


def remember_view(run, result, signals, temporal, payload, source, remaining_ms):
    previous = (run.previous or {}).get("recon_places", Places())
    run.state["recon_places"] = previous.interrupt()
    request = run.frame.recon
    if (
        request.side is None
        or remaining_ms < MIN_BUDGET_MS
        or not usable_scan_view(run, result, signals, temporal)
    ):
        return
    view = signature(payload)
    if view is None:
        return
    frame_id = source["frame_id"] if source is not None else run.frame.frame_id
    memory, identity = previous.observe(
        Observation(
            request.scan_id,
            run.frame.sequence,
            frame_id,
            run.now - run.frame.age_ms / 1000,
            view,
        )
    )
    run.state["recon_places"] = memory
    if identity is not None:
        result["recon_place"] = {"version": 1, "id": identity}


def expire_view(run, response):
    if run.frame.recon is not None:
        previous = (run.previous or {}).get("recon_places", Places())
        run.state["recon_places"] = previous.interrupt()
        response.pop("recon_place", None)
