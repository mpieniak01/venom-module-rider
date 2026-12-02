"""Translate fresh, opt-in presence observations into one bounded LCD gesture."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass

from venom_core.core.module_data_policy import ensure_module_mutation_allowed
from venom_core.services.agent_personality import current_personality

from .errors import RiderError

_FACE_EVENT = "/api/face-studio/runtime/event"
_POLL_SECONDS = 1.0
_MAX_AGE_MS = 1500
_MIN_ABSENCE_SECONDS = 1.5
_MIN_REPEAT_SECONDS = 15.0


@dataclass
class PresenceWindow:
    camera_session: str = ""
    sequence: int = 0
    absent_since: float | None = None
    ready: bool = False
    first_positive: bool = False

    def observe(self, session: str, sequence: int, present: bool, now: float) -> bool:
        if session != self.camera_session:
            self.camera_session = session
            self.sequence, self.absent_since = 0, None
            self.ready = self.first_positive = False
        if sequence <= self.sequence:
            return False
        self.sequence = sequence
        if not present:
            self.first_positive = False
            if self.absent_since is None:
                self.absent_since = now
            self.ready = now - self.absent_since >= _MIN_ABSENCE_SECONDS
            return False
        self.absent_since = None
        if not self.ready:
            return False
        if not self.first_positive:
            self.first_positive = True
            return False
        self.ready = self.first_positive = False
        return True


class PresenceReactions:
    def __init__(self, domain, *, clock=time.monotonic):
        self.domain = domain
        self.clock = clock
        self.binding: tuple[str, int] | None = None
        self.window = PresenceWindow()
        self.last_attempt = float("-inf")
        self.last_result = "awaiting_observation"

    async def tick(self):
        domain = self.domain
        device = domain.device
        binding = (domain.session, domain.epoch)
        if self.binding != binding:
            self.binding = binding
            self.window = PresenceWindow()
            self.last_attempt = float("-inf")
        if device is None or device.mode != "device" or domain.switching:
            self.last_result = "device_unavailable"
            return
        ensure_module_mutation_allowed(
            module_id="rider", operation_name="personality_face"
        )
        started = self.clock()
        pipeline = await domain.pipeline(force=True)
        if binding != (domain.session, domain.epoch) or domain.switching:
            return
        sample = pipeline.get("person_presence")
        if not isinstance(sample, dict) or pipeline.get("state") != "active":
            self.window = PresenceWindow()
            self.last_result = "presence_unavailable"
            return
        session, sequence, captured, age, present = (
            sample.get("camera_session"),
            sample.get("sequence"),
            sample.get("captured_monotonic_ns"),
            sample.get("age_ms"),
            sample.get("present"),
        )
        now = self.clock()
        if (
            not isinstance(session, str)
            or not session
            or session != pipeline.get("camera_session")
            or type(sequence) is not int
            or sequence < 1
            or type(captured) is not int
            or captured < 0
            or isinstance(age, bool)
            or not isinstance(age, (int, float))
            or not 0 <= age < _MAX_AGE_MS
            or age + (now - started) * 1000 >= _MAX_AGE_MS
            or type(present) is not bool
        ):
            self.window = PresenceWindow()
            self.last_result = "presence_unavailable"
            return
        if not self.window.observe(session, sequence, present, now):
            return
        if now - self.last_attempt < _MIN_REPEAT_SECONDS:
            self.last_result = "rate_limited"
            return
        self.last_attempt = now
        result = await domain.mutate(
            _FACE_EVENT,
            {
                "intent": "person_presence",
                "camera_session": session,
                "sequence": sequence,
                "captured_monotonic_ns": captured,
            },
            binding[0],
        )
        if binding == (domain.session, domain.epoch):
            self.last_result = (
                "gesture_accepted"
                if result.get("data", {}).get("ok") is True
                else "gesture_unavailable"
            )

    async def run(self):
        while current_personality().reacts_to_presence():
            try:
                await self.tick()
            except (RiderError, PermissionError) as error:
                self.window = PresenceWindow()
                self.last_result = (
                    error.code
                    if isinstance(error, RiderError)
                    else "environment_read_only"
                )
            await asyncio.sleep(_POLL_SECONDS)
