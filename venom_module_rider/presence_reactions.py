"""Translate fresh presence observations into opt-in face and speech reactions."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from dataclasses import dataclass

from venom_core.core.module_data_policy import ensure_module_mutation_allowed
from venom_core.services.agent_personality import current_personality

from .client import PRESENCE_PLAYBACK_PATH, cancel_playback
from .engines import AUDIO_SYNTHESIZE, EngineError
from .errors import RiderError

_FACE_EVENT = "/api/face-studio/runtime/event"
_POLL_SECONDS = 1.0
_MAX_AGE_MS = 1500
_MIN_ABSENCE_SECONDS = 1.5
_MIN_REPEAT_SECONDS = 15.0
_SPEECH_DELAY_SECONDS = 1.2
_SPEECH_BUDGET_SECONDS = 8.0


@dataclass(frozen=True)
class PresenceSample:
    camera_session: str
    sequence: int
    captured_monotonic_ns: int
    present: bool

    def binding(self) -> dict:
        return {
            "camera_session": self.camera_session,
            "sequence": self.sequence,
            "captured_monotonic_ns": self.captured_monotonic_ns,
        }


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
    def __init__(self, domain, *, compute=None, clock=time.monotonic):
        self.domain = domain
        self.clock = clock
        self.compute = compute
        self.binding: tuple[str, int] | None = None
        self.window = PresenceWindow()
        self.last_attempt = float("-inf")
        self.last_result = "awaiting_observation"

    @property
    def current_result(self) -> str:
        return (
            self.last_result if self._current(self.binding) else "awaiting_observation"
        )

    async def tick(self):
        domain = self.domain
        device = domain.device
        binding = (domain.session, domain.epoch)
        if self.binding != binding:
            self.binding = binding
            self.window = PresenceWindow()
            self.last_attempt = float("-inf")
            self.last_result = "awaiting_observation"
        if device is None or device.mode != "device" or domain.switching:
            self.last_result = "device_unavailable"
            return
        ensure_module_mutation_allowed(
            module_id="rider", operation_name="personality_face"
        )
        observation = await self._observe(binding)
        if observation is None:
            self.window = PresenceWindow()
            self.last_result = "presence_unavailable"
            return
        if self.window.camera_session != observation.camera_session:
            self.last_result = "awaiting_observation"
        now = self.clock()
        if not self.window.observe(
            observation.camera_session, observation.sequence, observation.present, now
        ):
            return
        if now - self.last_attempt < _MIN_REPEAT_SECONDS:
            self.last_result = "rate_limited"
            return
        self.last_attempt = now
        profile = current_personality()
        speech = profile.presence_greeting()
        await self._gesture(binding, observation)
        if speech is not None:
            self.last_result = await self._speak(
                binding, observation, profile.revision, speech
            )

    def _current(self, binding):
        return (
            binding == (self.domain.session, self.domain.epoch)
            and not self.domain.switching
        )

    async def _observe(self, binding) -> PresenceSample | None:
        started = self.clock()
        pipeline = await self.domain.pipeline(force=True)
        if not self._current(binding):
            return None
        sample = pipeline.get("person_presence")
        if not isinstance(sample, dict) or pipeline.get("state") != "active":
            return None
        session, sequence, captured, age, present = (
            sample.get("camera_session"),
            sample.get("sequence"),
            sample.get("captured_monotonic_ns"),
            sample.get("age_ms"),
            sample.get("present"),
        )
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
            or age + (self.clock() - started) * 1000 >= _MAX_AGE_MS
            or type(present) is not bool
        ):
            return None
        return PresenceSample(session, sequence, captured, present)

    async def _gesture(self, binding, observation):
        try:
            result = await asyncio.wait_for(
                self.domain.mutate(
                    _FACE_EVENT,
                    {"intent": "person_presence", **observation.binding()},
                    binding[0],
                ),
                timeout=1.2,
            )
        except (RiderError, TimeoutError):
            self.last_result = "gesture_unavailable"
            return
        if self._current(binding):
            self.last_result = (
                "gesture_accepted"
                if result.get("data", {}).get("ok") is True
                else "gesture_unavailable"
            )

    async def _speak(self, binding, observation, profile_revision, speech):
        if self.compute is None:
            return "presence_voice_unavailable"
        try:
            async with asyncio.timeout(_SPEECH_BUDGET_SECONDS):
                return await self._speak_current(
                    binding, observation, profile_revision, speech
                )
        except (EngineError, RiderError) as error:
            return error.code
        except TimeoutError:
            return "presence_voice_expired"

    async def _speak_current(self, binding, observation, profile_revision, speech):
        # Give an immediate utterance time to start before reserving the speaker.
        await asyncio.sleep(_SPEECH_DELAY_SECONDS)
        sample = await self._refresh_speech(binding, observation, profile_revision)
        if sample is None:
            return "presence_voice_skipped"
        assert self.compute is not None
        language, text = speech
        audio = await self.compute.engines.execute(
            AUDIO_SYNTHESIZE, {"language": language}, text.encode(), {}
        )
        if not audio.binary:
            return "presence_voice_unavailable"
        sample = await self._refresh_speech(binding, sample, profile_revision)
        if sample is None:
            return "presence_voice_skipped"
        return await self._play(binding, sample, audio.binary, profile_revision)

    async def _refresh_speech(self, binding, observation, profile_revision):
        if (
            not self._current(binding)
            or current_personality().revision != profile_revision
        ):
            return None
        device = self.domain.device
        assert self.compute is not None
        if device is None or self.compute.voice_busy(device.id):
            return None
        sample = await self._observe(binding)
        if (
            sample is None
            or not sample.present
            or sample.camera_session != observation.camera_session
            or sample.sequence < observation.sequence
            or current_personality().revision != profile_revision
            or self.compute.voice_busy(device.id)
        ):
            return None
        return sample

    async def _play(
        self, binding, sample: PresenceSample, audio: bytes, profile_revision
    ):
        domain = self.domain
        client = domain.transport()
        device_id = domain.device.id if self.compute is not None else None
        playback_id = uuid.uuid4().hex
        task = asyncio.create_task(
            client.json(
                PRESENCE_PLAYBACK_PATH,
                method="POST",
                body=audio,
                headers={
                    "Content-Type": "audio/wav",
                    "X-Rider-Playback-Id": playback_id,
                    "X-Rider-Playback-TTL-Ms": "4500",
                    "X-Rider-Presence": json.dumps(
                        sample.binding(), separators=(",", ":")
                    ),
                },
            )
        )
        domain.operations.add(task)
        confirmed = False
        try:
            while not task.done():
                await asyncio.wait({task}, timeout=0.1)
                if (
                    not self._current(binding)
                    or current_personality().revision != profile_revision
                    or (self.compute is not None and self.compute.voice_busy(device_id))
                ):
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                    return "presence_voice_skipped"
            result = await task
            confirmed = result.get("data", {}).get("state") == "played"
            return (
                "presence_voice_played" if confirmed else "presence_voice_unavailable"
            )
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is None or current.cancelling():
                raise
            return "presence_voice_skipped"
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            domain.operations.discard(task)
            if not confirmed:
                await cancel_playback(client, playback_id)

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
