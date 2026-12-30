"""Production-shaped two-panel/native-reference flows use an isolated Pi fixture."""

import asyncio
import copy
import json
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from test_stream_contract import jpeg, native

from venom_module_rider.api.routes import router
from venom_module_rider.config import Device
from venom_module_rider.errors import RiderError
from venom_module_rider.service import RiderService
from venom_module_rider.vision_contract import VisionFrame

AUTH = {"X-Rider-Device": "pi", "Authorization": "Bearer fixture-compute"}
PROFILE = {
    "analysis_location": "venom",
    "local_engine": "canny",
    "remote_transport": "mjpeg",
}


class PiFixture:
    def __init__(self, device):
        self.device = device
        self.pipeline = {
            "contract_id": "rider.camera_pipeline",
            "contract_version": 1,
            "ok": True,
            "revision": 3,
            "power_revision": 3,
            "profile": PROFILE.copy(),
            "active_profile": PROFILE.copy(),
            "state": "active",
            "operation_id": None,
            "transport_epoch": 2,
            "camera_session": "session",
            "capabilities": {
                "analysis_locations": ["local", "venom"],
                "local_engines": ["canny"],
                "remote_transports": ["snapshots", "mjpeg"],
                "stream_drive_supported": False,
                "local_drive_supported": False,
            },
            "consumers": [],
            "effective_stages": {},
            "latest_frame": None,
            "error": None,
        }
        self.calls = []
        self.opened = self.ended = 0
        self.frames = asyncio.Queue()
        self.supported = True
        self.running = False
        self.latest = None
        self.snapshot_requests = 0

    async def json(self, path, *, method="GET", body=None, **kwargs):
        self.calls.append((method, path, copy.deepcopy(body)))
        requested_at = time.monotonic()
        if path == "/api/resource/camera/pipeline":
            if not self.supported:
                raise RiderError("not_found", 404)
            if method == "POST":
                if body["expected_revision"] != self.pipeline["revision"]:
                    raise RiderError(
                        "camera_pipeline_revision_conflict",
                        409,
                        {"current_revision": self.pipeline["revision"]},
                    )
                if (
                    body.get("expected_power_revision", self.pipeline["power_revision"])
                    != self.pipeline["power_revision"]
                ):
                    raise RiderError("camera_pipeline_power_revision_conflict", 409)
                self.pipeline["power_revision"] += 1
                if body["action"] == "configure":
                    self.pipeline["profile"] = body["profile"]
                    self.pipeline["revision"] += 1
                    self.pipeline.update(
                        active_profile=None, state="stopped", camera_session=None
                    )
                elif body["action"] == "stop":
                    self.pipeline.update(state="stopped", active_profile=None)
                elif body["action"] == "start":
                    self.pipeline.update(
                        state="waiting_frame", active_profile=PROFILE.copy()
                    )
                self.pipeline["operation_id"] = body["request_id"]
            if self.pipeline["state"] in {"active", "waiting_frame"}:
                self.latest = self.latest or native(1)
                metadata = self.latest.source.model_dump(mode="json")
                metadata["frame_age_ms"] = max(
                    0, (time.monotonic_ns() - metadata["captured_monotonic_ns"]) / 1e6
                )
                self.pipeline["latest_frame"] = metadata
            else:
                self.latest = None
                self.pipeline["latest_frame"] = None
            return {
                "data": copy.deepcopy(self.pipeline),
                "_rider_request_started_mono": requested_at,
                "_rider_response_received_mono": time.monotonic(),
            }
        if path == "/api/navigation/config":
            return {
                "data": {
                    "corridor": [0.35, 0.8, 0.65, 0.95],
                    "revision": 4,
                    "perception": {"engine": "segformer"},
                }
            }
        if path == "/api/navigation/status":
            return {
                "data": {"running": self.running, "stale": False, "run_id": "pi-run"}
            }
        if path == "/api/logic/state":
            return {
                "data": {
                    "features": {
                        "s15_venom_perception": {"requested": self.running},
                        "s14_venom_navigation": {"requested": False},
                    }
                }
            }
        if path == "/api/control/state":
            return {"data": {"safety": {"state": "DISARMED", "moving": False}}}
        raise RiderError("not_found", 404)

    async def image(self, *args, **kwargs):
        self.snapshot_requests += 1
        raise AssertionError("Native frames must not re-enter the snapshot/file path")

    async def mjpeg(self):
        self.opened += 1
        try:
            self.latest = self.latest or native(1)
            yield self.latest
            while True:
                frame = await self.frames.get()
                yield frame
        finally:
            self.ended += 1

    async def emit(self, sequence):
        frame = native(sequence)
        self.latest = frame
        await self.frames.put(frame)
        await asyncio.sleep(0.01)
        return frame.source.reference().model_dump(mode="json")

    async def close(self):
        pass


class Detector:
    def __init__(self):
        self.calls = 0
        self.inputs = []

    def status(self):
        return {"sha256": "a" * 64}

    def detect(self, payload, corridor):
        self.calls += 1
        self.inputs.append(payload)
        return {"state": "clear", "reason": "floor_candidate", "_preview": jpeg()}


def fixture(monkeypatch):
    monkeypatch.setenv("RIDER_COMPUTE_TOKEN", "fixture-compute")
    device = Device("pi", "Pi fixture", "http://127.0.0.1", "device")
    instances = []

    def factory(device):
        pi = PiFixture(device)
        instances.append(pi)
        return pi

    service = RiderService((device,), client_factory=factory)
    asyncio.run(service.select("pi", service.session))
    app = FastAPI()
    app.state.rider = service
    app.include_router(router)
    return app, service, instances[0]


def descriptor(source, sequence=1, *, mode="observe", **updates):
    frame = VisionFrame(
        protocol_version=1,
        run_id="pi-run",
        frame_id=source["frame_id"],
        sequence=sequence,
        config_revision=4,
        age_ms=5.0,
        deadline_ms=300,
        mode=mode,
        verified=mode == "drive",
        calibration_id="fixture",
        model_sha256="a" * 64,
    ).model_dump(mode="json")
    return {"frame": {**frame, **updates}, "source": source}


def warmup(client):
    response = client.get(
        "/api/v1/rider/compute/vision/status?stream=true", headers=AUTH
    )
    assert response.status_code == 200, response.text
    state = response.json()["stream"]
    assert state["ready"] is True
    return {
        key: state["latest_source"][key]
        for key in (
            "camera_session",
            "sequence",
            "transport_epoch",
            "pipeline_revision",
            "frame_id",
            "sha256",
        )
    }


@pytest.mark.parametrize("stream", [False, True])
def test_detector_advertises_recon_capability_on_both_transports(monkeypatch, stream):
    app, _service, pi = fixture(monkeypatch)
    with TestClient(app) as client:
        detector = Detector()
        app.state.rider_vision.detector = detector
        path = "/api/v1/rider/compute/vision/status"
        response = client.get(
            path, params={"stream": "true"} if stream else {}, headers=AUTH
        )
        assert response.status_code == 200
        assert type(response.json()["navigation_recon_version"]) is int
        assert response.json()["navigation_recon_version"] == 1
        if stream:
            assert response.json()["stream"]["ready"] is True
        assert detector.calls == 0
        assert pi.snapshot_requests == 0


def test_raw_preview_and_two_panels_share_reader_without_model_or_legacy_file(
    monkeypatch,
):
    app, service, pi = fixture(monkeypatch)
    with TestClient(app) as client:
        detector = Detector()
        app.state.rider_vision.detector = detector
        current = warmup(client)
        first = client.get("/api/v1/rider/camera/raw")
        second = client.get("/api/v1/rider/camera/raw")
        assert first.status_code == second.status_code == 200
        assert first.content == second.content == jpeg()
        assert first.headers["x-rider-frame-id"] == current["frame_id"]
        assert first.headers["x-rider-source"] == "pi-camera"
        assert pi.opened == 1
        assert pi.snapshot_requests == 0
        assert detector.calls == 0
        assert all(method == "GET" for method, _, _ in pi.calls)
    assert pi.ended == 1


def test_preview_then_pi_reference_uses_one_inference_but_keeps_run_gates(monkeypatch):
    app, service, pi = fixture(monkeypatch)
    with TestClient(app) as client:
        detector = Detector()
        app.state.rider_vision.detector = detector
        current = warmup(client)
        preview = client.get("/api/v1/rider/camera/venom")
        assert preview.status_code == 200, preview.text
        assert preview.headers["x-rider-frame-id"] == current["frame_id"]
        assert preview.headers["x-rider-vision-action"] == "stop"
        assert detector.calls == 1
        response = client.post(
            "/api/v1/rider/compute/vision/decision-reference",
            headers=AUTH,
            json=descriptor(current, mode="drive"),
        )
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["source"] == current
        assert result["action"] == "stop"
        assert result["clear_count"] == 1
        assert detector.calls == 1
        assert pi.opened == 1
        duplicate = client.post(
            "/api/v1/rider/compute/vision/decision-reference",
            headers=AUTH,
            json=descriptor(current, mode="drive"),
        )
        assert duplicate.status_code == 409
        for sequence in (2, 3):
            current = client.portal.call(pi.emit, sequence)
            response = client.post(
                "/api/v1/rider/compute/vision/decision-reference",
                headers=AUTH,
                json=descriptor(current, sequence, mode="drive"),
            )
            assert response.status_code == 200, response.text
        assert response.json()["action"] == "go"  # Fixture decision, no actuator path.
        assert detector.calls == 3
        assert not any(method == "POST" for method, _, _ in pi.calls)
        assert pi.snapshot_requests == 0


def test_reference_is_exact_and_expiry_epoch_hash_errors_never_infer(monkeypatch):
    app, service, pi = fixture(monkeypatch)
    with TestClient(app) as client:
        detector = Detector()
        app.state.rider_vision.detector = detector
        current = warmup(client)
        endpoint = "/api/v1/rider/compute/vision/decision-reference"
        malformed = client.post(endpoint, headers=AUTH, json={"frame": {}})
        assert malformed.status_code == 400
        bad_type = client.post(
            endpoint, headers={**AUTH, "Content-Type": "image/jpeg"}, content=b"x"
        )
        assert bad_type.status_code == 415
        old_epoch = {**current, "transport_epoch": 1}
        old = client.post(endpoint, headers=AUTH, json=descriptor(old_epoch))
        assert old.status_code == 409
        assert old.json()["detail"]["code"] == "stream_epoch_changed"
        expired = client.post(
            endpoint, headers=AUTH, json=descriptor(current, age_ms=300.0)
        )
        assert expired.status_code == 409
        altered = {**current, "sha256": "b" * 64}
        missing = client.post(
            endpoint, headers=AUTH, json=descriptor(altered, deadline_ms=50)
        )
        assert missing.status_code == 409
        assert missing.json()["detail"]["code"] == "stream_frame_unavailable"
        assert detector.calls == 0
        assert pi.snapshot_requests == 0
        denied = client.post(endpoint, json=descriptor(current))
        assert denied.status_code == 403


def test_camera_power_is_passive_and_confirmed_on_pi(monkeypatch):
    app, service, pi = fixture(monkeypatch)
    with TestClient(app) as client:
        route = "/api/v1/rider/camera/power"
        calls = len(pi.calls)
        client.get(route).raise_for_status()
        assert len(pi.calls) == calls
        data = client.get(route, params={"refresh": True}).json()
        assert data["enabled"] is True and data["controllable"] is True
        assert data["revision"] == 3
        calls = len(pi.calls)
        assert client.get(route).json()["enabled"] is True
        assert len(pi.calls) == calls
        request = {"enabled": False, "session": service.session, "revision": 3}
        stale = client.post(route, json={**request, "session": "stale"})
        assert stale.status_code == 409
        assert client.post(route, json={**request, "revision": 2}).status_code == 409
        result = client.post(route, json=request)
        assert result.status_code == 200, result.text
        assert result.json()["enabled"] is False
        assert result.json()["streaming"] is False
        assert result.json()["reason"] == "powered_off"
        mutations = [call for call in pi.calls if call[0] == "POST"]
        assert len(mutations) == 1
        assert mutations[0][1] == "/api/resource/camera/pipeline"
        assert mutations[0][2]["action"] == "stop"
        calls = len(pi.calls)
        assert client.get(route).json()["enabled"] is False
        assert len(pi.calls) == calls
        restarted = client.post(
            route,
            json={**request, "enabled": True, "revision": result.json()["revision"]},
        )
        assert restarted.status_code == 200 and restarted.json()["enabled"] is True
        assert restarted.json()["revision"] > result.json()["revision"]
        calls = len([call for call in pi.calls if call[0] == "POST"])
        assert client.post(route, json=request).status_code == 409
        assert len([call for call in pi.calls if call[0] == "POST"]) == calls

        async def offline(path, **kwargs):
            raise RiderError("pi_unreachable", 503)

        monkeypatch.setattr(pi, "json", offline)
        assert client.get(route, params={"refresh": True}).status_code == 503
        state = client.get(route).json()
        assert state["available"] is None and state["enabled"] is None
        assert state["controllable"] is False and state["reason"] == "unreachable"


def test_camera_power_classifies_observed_states(monkeypatch):
    app, service, pi = fixture(monkeypatch)
    with TestClient(app) as client:
        route = "/api/v1/rider/camera/power"
        pi.supported = False
        assert (
            client.get(route, params={"refresh": True}).json()["reason"]
            == "unsupported"
        )
        service.pipeline_unavailable_until = 0
        calls = len(pi.calls)
        assert client.get(route).json()["reason"] == "unsupported"
        assert len(pi.calls) == calls
        pi.supported = True
        pi.pipeline["state"] = "failed"
        failed = client.get(route, params={"refresh": True}).json()
        assert failed["reason"] == "error"
        assert failed["enabled"] is None and not failed["controllable"]
        pi.pipeline["state"] = "stopped"
        pi.pipeline.pop("power_revision")
        legacy = client.get(route, params={"refresh": True}).json()
        assert legacy["enabled"] is False and not legacy["controllable"]


def test_profile_proxy_preserves_pi_authority_and_old_device_capability(monkeypatch):
    app, service, pi = fixture(monkeypatch)
    with TestClient(app) as client:
        status = client.get("/api/v1/rider/camera/pipeline").json()
        assert status["supported"] is True
        assert status["revision"] == 3
        assert service.preview_owner() == "venom"
        source = warmup(client)
        connection = app.state.rider_stream.connection
        result = client.post(
            "/api/v1/rider/camera/pipeline",
            headers={"X-Rider-Session": service.session},
            json={
                "contract_version": 1,
                "action": "configure",
                "request_id": "configure-1",
                "expected_revision": 3,
                "profile": {**PROFILE, "remote_transport": "snapshots"},
            },
        )
        assert result.status_code == 200, result.text
        assert result.json()["revision"] == 4
        assert connection.closed
        assert app.state.rider_stream.connection is None
        conflict = client.post(
            "/api/v1/rider/camera/pipeline",
            headers={"X-Rider-Session": service.session},
            json={
                "contract_version": 1,
                "action": "stop",
                "request_id": "stop-old",
                "expected_revision": 3,
            },
        )
        assert conflict.status_code == 409
        assert service.preview_owner() == "unknown"
        assert conflict.json()["detail"]["details"]["current_revision"] == 4
        pi.supported = False
        service.cache.clear()
        unsupported = client.get("/api/v1/rider/camera/pipeline").json()
        assert unsupported["supported"] is False
        assert unsupported["capabilities"]["remote_transports"] == ["snapshots"]
        assert pi.snapshot_requests == 0
        assert source["pipeline_revision"] == 3


def test_local_analysis_never_schedules_venom_model(monkeypatch):
    app, service, pi = fixture(monkeypatch)
    pi.pipeline["profile"]["analysis_location"] = "local"
    pi.pipeline["active_profile"]["analysis_location"] = "local"
    with TestClient(app) as client:
        detector = Detector()
        app.state.rider_vision.detector = detector
        current = warmup(client)  # Explicit RAW stream is allowed.
        assert service.preview_owner() == "local"
        response = client.get("/api/v1/rider/camera/venom")
        assert response.status_code == 409
        reference = client.post(
            "/api/v1/rider/compute/vision/decision-reference",
            headers=AUTH,
            json=descriptor(current),
        )
        assert reference.status_code == 409
        assert reference.json()["detail"]["code"] == "vision_remote_disabled"
        assert detector.calls == 0


@pytest.mark.parametrize(
    "body",
    [
        {
            "contract_version": 1,
            "request_id": "x",
            "expected_revision": 3,
            "action": "configure",
        },
        {
            "contract_version": 1,
            "request_id": "x",
            "expected_revision": 3,
            "action": "start",
            "profile": PROFILE,
        },
        {
            "contract_version": True,
            "request_id": "x",
            "expected_revision": 3,
            "action": "start",
        },
        {
            "contract_version": 1,
            "request_id": "x",
            "expected_revision": True,
            "action": "stop",
        },
    ],
)
def test_invalid_profile_operations_never_reach_pi(monkeypatch, body):
    app, service, pi = fixture(monkeypatch)
    with TestClient(app) as client:
        response = client.post(
            "/api/v1/rider/camera/pipeline",
            headers={"X-Rider-Session": service.session},
            json=body,
        )
        assert response.status_code == 400, response.text
        assert not any(method == "POST" for method, _path, _body in pi.calls)


def test_shared_wire_examples_match_runtime_models():
    from pathlib import Path

    from venom_module_rider.api.pipeline_routes import PipelineAction, PipelineProfile
    from venom_module_rider.stream_contract import SourceDescription, SourceReference

    examples = json.loads(
        (
            Path(__file__).resolve().parents[1]
            / "config/contracts/camera_pipeline_v1.examples.json"
        ).read_text()
    )
    for operation in ("configure", "start", "stop"):
        assert PipelineAction.model_validate(examples[operation])
    assert PipelineProfile.model_validate(examples["profiles"][0])
    descriptor = SourceDescription.model_validate(examples["source"])
    assert descriptor.reference() == SourceReference.model_validate(
        examples["reference_source"]
    )


@pytest.mark.parametrize(
    "body",
    [
        {
            "contract_version": 1,
            "request_id": "null-profile",
            "expected_revision": 3,
            "action": "start",
            "profile": None,
        },
        {
            "contract_version": 1,
            "request_id": "null-profile",
            "expected_revision": 3,
            "action": "stop",
            "profile": None,
        },
        {
            "contract_version": 1,
            "request_id": "zero-revision",
            "expected_revision": 0,
            "action": "start",
        },
    ],
)
def test_null_profile_and_zero_revision_match_shared_schema(monkeypatch, body):
    app, service, pi = fixture(monkeypatch)
    with TestClient(app) as client:
        result = client.post(
            "/api/v1/rider/camera/pipeline",
            headers={"X-Rider-Session": service.session},
            json=body,
        )
        assert result.status_code == 400
        assert not any(method == "POST" for method, _path, _body in pi.calls)


def test_active_pi_result_is_the_only_processed_preview_without_second_inference(
    monkeypatch,
):
    app, service, pi = fixture(monkeypatch)
    pi.running = True
    with TestClient(app) as client:
        detector = Detector()
        app.state.rider_vision.detector = detector
        current = warmup(client)
        computed = client.post(
            "/api/v1/rider/compute/vision/decision-reference",
            headers=AUTH,
            json=descriptor(current),
        )
        assert computed.status_code == 200, computed.text
        preview = client.get("/api/v1/rider/camera/venom")
        assert preview.status_code == 200, preview.text
        assert preview.headers["x-rider-run-id"] == "pi-run"
        assert preview.headers["x-rider-frame-id"] == current["frame_id"]
        assert json.loads(preview.headers["x-rider-analysis-json"])["source"] == current
        assert detector.calls == 1
        assert pi.snapshot_requests == 0


def test_active_pi_without_a_current_result_never_creates_diagnostic_inference(
    monkeypatch,
):
    app, service, pi = fixture(monkeypatch)
    pi.running = True
    with TestClient(app) as client:
        detector = Detector()
        app.state.rider_vision.detector = detector
        warmup(client)
        preview = client.get("/api/v1/rider/camera/venom")
        assert preview.status_code == 429
        assert preview.json()["detail"]["code"] == "vision_busy"
        assert detector.calls == 0
        assert pi.snapshot_requests == 0


def test_empty_native_warmup_reports_not_ready_without_inference_or_legacy_fallback(
    monkeypatch,
):
    app, service, pi = fixture(monkeypatch)

    async def silent():
        await asyncio.Event().wait()
        yield

    pi.mjpeg = silent
    with TestClient(app) as client:
        detector = Detector()
        app.state.rider_vision.detector = detector
        response = client.get(
            "/api/v1/rider/compute/vision/status?stream=true", headers=AUTH
        )
        assert response.status_code == 200
        assert response.json()["stream"]["ready"] is False
        assert response.json()["stream"]["latest_source"] is None
        assert detector.calls == 0
        assert pi.snapshot_requests == 0


async def test_old_pipeline_capability_is_not_polled_per_camera_frame():
    from test_rider import domain

    service, pi = domain()
    await service.select("demo", service.session)
    pi.camera_on = True
    for _ in range(4):
        payload, _mime, _headers = await service.camera("raw")
        assert payload
    assert sum(row["path"] == "/api/resource/camera/pipeline" for row in pi.trace) == 1
    assert not (await service.pipeline(force=True))["supported"]
    assert sum(row["path"] == "/api/resource/camera/pipeline" for row in pi.trace) == 2
    await service.close()


def test_request_identity_pattern_matches_pi_and_contract(monkeypatch):
    app, service, pi = fixture(monkeypatch)
    with TestClient(app) as client:
        response = client.post(
            "/api/v1/rider/camera/pipeline",
            headers={"X-Rider-Session": service.session},
            json={
                "contract_version": 1,
                "action": "stop",
                "request_id": "bad request!",
                "expected_revision": 3,
            },
        )
        assert response.status_code == 400
        assert not any(method == "POST" for method, _path, _body in pi.calls)


def test_delayed_binary_and_legacy_preview_cannot_restart_old_inference_after_switch(
    monkeypatch,
):
    app, service, pi = fixture(monkeypatch)
    snapshots = {**PROFILE, "remote_transport": "snapshots"}
    pi.pipeline.update(profile=snapshots, active_profile=snapshots)
    with TestClient(app) as client:
        detector = Detector()
        app.state.rider_vision.detector = detector
        current = native(1).source.reference().model_dump(mode="json")
        binary_headers = {
            **AUTH,
            "Content-Type": "image/jpeg",
            "X-Rider-Vision": json.dumps(descriptor(current)["frame"]),
        }
        before = client.post(
            "/api/v1/rider/compute/vision/decision",
            headers=binary_headers,
            content=jpeg(),
        )
        assert before.status_code == 200, before.text
        assert detector.calls == 1
        changed = client.post(
            "/api/v1/rider/camera/pipeline",
            headers={"X-Rider-Session": service.session},
            json={
                "contract_version": 1,
                "request_id": "native-switch",
                "expected_revision": 3,
                "action": "configure",
                "profile": PROFILE,
            },
        )
        assert changed.status_code == 200
        delayed = client.post(
            "/api/v1/rider/compute/vision/decision",
            headers=binary_headers,
            content=jpeg(),
        )
        assert delayed.status_code == 409
        assert delayed.json()["detail"]["code"] == "vision_transport_mismatch"
        legacy_preview = client.get("/api/v1/rider/camera/venom")
        assert legacy_preview.status_code == 503
        assert detector.calls == 1
        assert pi.snapshot_requests == 0


def test_local_profile_rejects_binary_vision_but_keeps_explicit_raw_consumer(
    monkeypatch,
):
    app, service, pi = fixture(monkeypatch)
    pi.pipeline["profile"]["analysis_location"] = "local"
    pi.pipeline["active_profile"]["analysis_location"] = "local"
    with TestClient(app) as client:
        detector = Detector()
        app.state.rider_vision.detector = detector
        current = warmup(client)
        delayed = client.post(
            "/api/v1/rider/compute/vision/decision",
            headers={
                **AUTH,
                "Content-Type": "image/jpeg",
                "X-Rider-Vision": json.dumps(descriptor(current)["frame"]),
            },
            content=jpeg(),
        )
        assert delayed.status_code == 409
        assert delayed.json()["detail"]["code"] == "vision_remote_disabled"
        preview = client.get("/api/v1/rider/camera/venom")
        assert preview.status_code == 409
        raw = client.get("/api/v1/rider/camera/raw")  # S12/manual explicit source.
        assert raw.status_code == 200
        assert raw.content == jpeg()
        assert detector.calls == 0
        assert pi.snapshot_requests == 0


def test_network_delayed_part_is_stale_despite_small_send_age_and_never_infers(
    monkeypatch,
):
    from venom_module_rider.stream_contract import NativeFrame

    app, service, pi = fixture(monkeypatch)

    async def backlogged():
        # Introduce the measured network delay at delivery, not before ASGI
        # startup: 350ms is stale for inference but still within the 500ms
        # display window. Lifespan scheduling is not part of that experiment.
        delayed = native(1)
        descriptor_source = delayed.source.model_copy(
            update={
                "captured_monotonic_ns": time.monotonic_ns() - 350_000_000,
                "frame_age_ms": 10.0,
            }
        )
        yield NativeFrame(descriptor_source, delayed.payload, time.monotonic())
        await asyncio.Event().wait()

    pi.mjpeg = backlogged
    with TestClient(app) as client:
        detector = Detector()
        app.state.rider_vision.detector = detector
        # The Pi status describes a fresh capture independently of the older
        # network part delivered below.
        pi.latest = native(2)
        current = warmup(client)
        raw = client.get("/api/v1/rider/camera/raw")
        assert raw.status_code == 200
        assert float(raw.headers["x-rider-frame-age-ms"]) >= 350
        assert raw.headers["x-rider-stale"] == "true"
        assert (
            raw.headers["x-rider-frame-age-source"]
            == "pi-status-anchor-plus-host-elapsed"
        )
        preview = client.get("/api/v1/rider/camera/venom")
        assert preview.status_code == 409
        assert preview.json()["detail"]["code"] == "frame_stale"
        # Pi measures this exact capture on its own monotonic clock. A truly
        # old request stays rejected independently of the preview's upper bound.
        reference = client.post(
            "/api/v1/rider/compute/vision/decision-reference",
            headers=AUTH,
            json=descriptor(current, age_ms=350.0),
        )
        assert reference.status_code == 409
        assert reference.json()["detail"]["code"] == "vision_frame_expired"
        assert detector.calls == 0
        assert pi.snapshot_requests == 0


async def test_cached_status_timing_is_never_redated_as_a_new_age_anchor():
    device = Device("pi", "Fixture", "http://127.0.0.1", "device")
    pi = PiFixture(device)
    domain = RiderService((device,), client_factory=lambda _device: pi)
    await domain.select("pi", domain.session)
    first = await domain.pipeline()
    anchor = first["_age_anchor"]
    assert anchor is not None
    source = pi.latest.source
    age_before = anchor.upper_age_ms(source, time.monotonic())
    await asyncio.sleep(0.03)
    second = await domain.pipeline()
    assert second["_age_anchor"].request_started_mono == anchor.request_started_mono
    assert (
        second["_age_anchor"].upper_age_ms(source, time.monotonic()) >= age_before + 25
    )
    assert sum(path == "/api/resource/camera/pipeline" for _, path, _ in pi.calls) == 1
    await domain.close()


def test_native_prepare_rechecks_cold_pipeline_and_retires_old_camera_authority(
    monkeypatch,
):
    app, service, pi = fixture(monkeypatch)
    with TestClient(app) as client:
        detector = Detector()
        app.state.rider_vision.detector = detector
        old_source = warmup(client)
        old_connection = app.state.rider_stream.connection
        assert old_connection is not None
        assert not old_connection.closed

        # Direct Pi start/stop changes can happen while the host's previous
        # active pipeline response is still inside its normal 200 ms cache.
        pi.pipeline.update(
            active_profile=None,
            state="starting",
            camera_session=None,
            transport_epoch=3,
            revision=4,
        )
        waiting = client.get(
            "/api/v1/rider/compute/vision/status?stream=true", headers=AUTH
        )
        assert waiting.status_code == 200, waiting.text
        assert waiting.json()["stream"] == {
            "ready": False,
            "latest_source": None,
            "frame_age_ms": None,
            "error": "stream_not_ready",
        }
        assert old_connection.closed
        assert app.state.rider_stream.connection is None

        pi.pipeline.update(
            active_profile=PROFILE.copy(), state="active", camera_session="next-camera"
        )
        pi.latest = native(session="next-camera", epoch=3, revision=4)
        ready = warmup(client)
        assert ready["camera_session"] == "next-camera"
        assert ready["transport_epoch"] == 3
        assert ready["pipeline_revision"] == 4
        assert ready != old_source
        assert pi.opened == 2
        assert detector.calls == 0
        assert pi.snapshot_requests == 0
        assert all(method == "GET" for method, _path, _body in pi.calls)


@pytest.mark.parametrize("state", ["stopped", "stopping", "starting", "waiting_frame"])
def test_native_prepare_reports_pending_without_a_camera_session_or_automatic_start(
    monkeypatch, state
):
    app, service, pi = fixture(monkeypatch)
    pi.pipeline.update(state=state, active_profile=None, camera_session=None)
    with TestClient(app) as client:
        response = client.get(
            "/api/v1/rider/compute/vision/status?stream=true", headers=AUTH
        )
        assert response.status_code == 200, response.text
        assert response.json()["stream"]["ready"] is False
        assert response.json()["stream"]["latest_source"] is None
        assert pi.opened == 0
        assert pi.snapshot_requests == 0
        assert all(method == "GET" for method, _path, _body in pi.calls)


def test_native_prepare_does_not_turn_real_camera_failure_into_pending(monkeypatch):
    app, service, pi = fixture(monkeypatch)
    pi.pipeline.update(state="failed", active_profile=None)
    with TestClient(app) as client:
        response = client.get(
            "/api/v1/rider/compute/vision/status?stream=true", headers=AUTH
        )
        assert response.status_code == 503
        assert response.json()["detail"]["code"] == "stream_unavailable"
        assert pi.opened == 0


def test_active_native_preview_keeps_camera_source_distinct_from_pi_run_identity(
    monkeypatch,
):
    import hashlib

    app, service, pi = fixture(monkeypatch)
    with TestClient(app) as client:
        # Startup must not age the fixture before the camera has started.
        pi.latest = native(100)
        detector = Detector()
        app.state.rider_vision.detector = detector
        warmup(client)
        pi.running = True
        for request_sequence, camera_sequence in ((1, 101), (2, 107)):
            # Warmup may consume the initial frame budget on a busy test host.
            # Publish a fresh capture after setup without relaxing any deadline.
            current = client.portal.call(pi.emit, camera_sequence)
            # Pi hashes its request input and counts admitted loop cycles. Those
            # identifiers need not equal sensor frame IDs or camera sequence.
            request_id = hashlib.sha256(
                json.dumps(current, sort_keys=True).encode()
            ).hexdigest()
            response = client.post(
                "/api/v1/rider/compute/vision/decision-reference",
                headers=AUTH,
                json=descriptor(current, request_sequence, frame_id=request_id),
            )
            assert response.status_code == 200, response.text
            decision = response.json()
            assert decision["frame_id"] == request_id
            assert decision["sequence"] == request_sequence
            assert decision["source"] == current

            preview = client.get("/api/v1/rider/camera/venom")
            assert preview.status_code == 200, preview.text
            source = json.loads(preview.headers["x-rider-source-json"])
            analysis = json.loads(preview.headers["x-rider-analysis-json"])
            assert source["frame_id"] == f"session-{camera_sequence}"
            assert source["sequence"] == camera_sequence
            assert preview.headers["x-rider-frame-id"] == source["frame_id"]
            assert analysis["source"] == current
            assert analysis["source"]["frame_id"] == source["frame_id"]
            assert analysis["source"]["sequence"] == source["sequence"]
            assert analysis["frame_id"] == request_id
            assert analysis["sequence"] == request_sequence
            assert preview.content == jpeg()
            assert detector.calls == request_sequence
            assert (
                app.state.rider_vision.runs[("pi", "pi-run")]["sequence"]
                == request_sequence
            )
        assert pi.opened == 1
        assert pi.snapshot_requests == 0
        assert all(method == "GET" for method, _path, _body in pi.calls)


@pytest.mark.asyncio
async def test_personality_presence_uses_current_device_and_never_replays(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from venom_module_rider import presence_reactions

    now = 0.0
    monkeypatch.setattr(
        presence_reactions, "ensure_module_mutation_allowed", lambda **_: None
    )
    status = AsyncMock()
    mutate = AsyncMock(return_value={"data": {"ok": True}})
    domain = SimpleNamespace(
        device=SimpleNamespace(mode="device"),
        session="pi-bound",
        epoch=1,
        switching=False,
        pipeline=status,
        mutate=mutate,
    )
    reactions = presence_reactions.PresenceReactions(domain, clock=lambda: now)

    async def frame(sequence, present, *, camera="camera", age=10):
        nonlocal now
        now += 1
        status.return_value = {
            "state": "active",
            "camera_session": camera,
            "person_presence": {
                "camera_session": camera,
                "sequence": sequence,
                "captured_monotonic_ns": sequence * 100,
                "age_ms": age,
                "present": present,
            },
        }
        await reactions.tick()

    await frame(1, True)
    await frame(2, True)
    mutate.assert_not_awaited()  # No greeting on startup.
    await frame(3, False)
    await frame(4, False)
    await frame(5, False)
    await frame(6, True)
    await frame(6, True)
    mutate.assert_not_awaited()
    await frame(7, True)
    mutate.assert_awaited_once_with(
        "/api/face-studio/runtime/event",
        {
            "intent": "person_presence",
            "camera_session": "camera",
            "sequence": 7,
            "captured_monotonic_ns": 700,
        },
        "pi-bound",
    )
    assert reactions.last_result == "gesture_accepted"
    await frame(8, True, age=3000)
    assert reactions.last_result == "presence_unavailable"
    domain.epoch += 1
    await frame(9, True)
    await frame(10, True)
    assert mutate.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "voice_phase", [None, "before_tts", "during_tts", "disconnect"]
)
async def test_presence_speech_has_one_delivery_and_yields_to_voice_turn(
    monkeypatch, voice_phase
):
    import json
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    from venom_core.services.agent_personality import AgentPersonality

    from venom_module_rider import presence_reactions

    now = 0.0
    busy = Mock(return_value=voice_phase == "before_tts")
    client = SimpleNamespace(json=AsyncMock(return_value={"data": {"state": "played"}}))
    domain = SimpleNamespace(
        device=SimpleNamespace(id="pi-bound", mode="device"),
        session="pi-bound",
        epoch=1,
        switching=False,
        pipeline=AsyncMock(),
        mutate=AsyncMock(return_value={"data": {"ok": True}}),
        transport=lambda: client,
        operations=set(),
    )

    async def synthesize(*args):
        if voice_phase == "during_tts":
            busy.return_value = True
        if voice_phase == "disconnect":
            domain.epoch += 1
        return SimpleNamespace(binary=b"bounded-fixture-wav")

    synth = AsyncMock(side_effect=synthesize)
    compute = SimpleNamespace(voice_busy=busy, engines=SimpleNamespace(execute=synth))
    monkeypatch.setattr(
        presence_reactions, "ensure_module_mutation_allowed", lambda **_: None
    )
    monkeypatch.setattr(presence_reactions, "_SPEECH_DELAY_SECONDS", 0)
    monkeypatch.setattr(
        presence_reactions,
        "current_personality",
        lambda: AgentPersonality("professional", "pl", "face_and_voice"),
    )
    reactions = presence_reactions.PresenceReactions(
        domain, clock=lambda: now, compute=compute
    )
    for sequence, present in enumerate((False, False, False, True, True, True), 1):
        now += 1
        domain.pipeline.return_value = {
            "state": "active",
            "camera_session": "camera",
            "person_presence": {
                "camera_session": "camera",
                "sequence": sequence,
                "captured_monotonic_ns": sequence * 100,
                "age_ms": 5,
                "present": present,
            },
        }
        await reactions.tick()
    domain.mutate.assert_awaited_once()
    if voice_phase is not None:
        client.json.assert_not_awaited()
        if voice_phase == "before_tts":
            synth.assert_not_awaited()
        return
    synth.assert_awaited_once()
    assert synth.call_args.args[0:2] == ("audio.synthesize", {"language": "pl"})
    client.json.assert_awaited_once()
    assert client.json.call_args.args == ("/api/voice/playback/presence",)
    assert client.json.call_args.kwargs["body"] == b"bounded-fixture-wav"
    headers = client.json.call_args.kwargs["headers"]
    assert json.loads(headers["X-Rider-Presence"]) == {
        "camera_session": "camera",
        "sequence": 5,
        "captured_monotonic_ns": 500,
    }
    assert not domain.operations
    assert reactions.last_result == "presence_voice_played"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "interrupt", ["select_another_pi", "voice_turn", "transport_cancelled", "shutdown"]
)
async def test_presence_playback_cancels_the_original_id(monkeypatch, interrupt):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    from venom_core.services.agent_personality import AgentPersonality

    from venom_module_rider import presence_reactions

    profile = AgentPersonality("friendly", "en", "face_and_voice")
    monkeypatch.setattr(presence_reactions, "current_personality", lambda: profile)
    accepted = asyncio.Event()
    cancellation = AsyncMock()

    async def request(path, **metadata):
        if path.endswith("/presence"):
            accepted.set()
            await asyncio.Event().wait()
        await cancellation(path, **metadata)

    transport = SimpleNamespace(json=AsyncMock(side_effect=request))
    busy = Mock(return_value=False)
    domain = SimpleNamespace(
        device=SimpleNamespace(id="pi-bound"),
        session="previous",
        epoch=1,
        switching=False,
        transport=lambda: transport,
        operations=set(),
    )
    reactions = presence_reactions.PresenceReactions(
        domain, compute=SimpleNamespace(voice_busy=busy)
    )
    sample = presence_reactions.PresenceSample("camera", 3, 5, True)
    work = asyncio.create_task(
        reactions._play(("previous", 1), sample, b"example", profile.revision)
    )
    await asyncio.wait_for(accepted.wait(), timeout=1)
    if interrupt == "shutdown":
        work.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(work, timeout=1)
    else:
        if interrupt == "voice_turn":
            busy.return_value = True
        elif interrupt == "transport_cancelled":
            next(iter(domain.operations)).cancel()
        else:
            domain.switching = True
        assert await asyncio.wait_for(work, timeout=1) == "presence_voice_skipped"
    request_id = transport.json.call_args_list[0].kwargs["headers"][
        "X-Rider-Playback-Id"
    ]
    cancellation.assert_awaited_once_with(
        "/api/voice/playback/cancel",
        method="POST",
        body={"playback_id": request_id},
        stop=True,
    )
    assert not domain.operations


@pytest.mark.asyncio
async def test_presence_stays_on_selected_pi_and_rearms_after_reconnect(monkeypatch):
    from unittest.mock import AsyncMock

    from venom_core.services.agent_personality import AgentPersonality

    from venom_module_rider import presence_reactions

    monkeypatch.setattr(
        presence_reactions, "ensure_module_mutation_allowed", lambda **_: None
    )
    monkeypatch.setattr(
        presence_reactions,
        "current_personality",
        lambda: AgentPersonality("friendly", "pl", "face_and_voice"),
    )
    monkeypatch.setattr(presence_reactions, "_SPEECH_DELAY_SECONDS", 0)

    class PresencePi(PiFixture):
        async def json(self, path, *, method="GET", body=None, **kwargs):
            if path in {
                "/api/face-studio/runtime/event",
                "/api/voice/playback/presence",
            }:
                self.calls.append((method, path, body))
                return {"data": {"ok": True, "state": "played"}}
            return await super().json(path, method=method, body=body, **kwargs)

    devices = (
        Device("pi-a", "Pi A", "http://127.0.0.1", "device"),
        Device("pi-b", "Pi B", "http://127.0.0.2", "device"),
    )
    clients = {device.id: PresencePi(device) for device in devices}
    current_time = 0.0
    service = RiderService(devices, client_factory=lambda device: clients[device.id])
    from types import SimpleNamespace

    engines = SimpleNamespace(
        execute=AsyncMock(return_value=SimpleNamespace(binary=b"wav"))
    )
    compute = SimpleNamespace(engines=engines, voice_busy=lambda _: False)
    reactions = presence_reactions.PresenceReactions(
        service, clock=lambda: current_time, compute=compute
    )

    async def frame(sequence, present, camera_session="session"):
        nonlocal current_time
        current_time += 1
        for pi in clients.values():
            pi.pipeline["camera_session"] = camera_session
            pi.pipeline["person_presence"] = {
                "camera_session": camera_session,
                "sequence": sequence,
                "captured_monotonic_ns": sequence * 100,
                "age_ms": 5,
                "present": present,
            }
        await reactions.tick()

    def playback(device_id):
        return [
            path
            for method, path, _ in clients[device_id].calls
            if method == "POST" and path.endswith("/presence")
        ]

    try:
        await service.select("pi-a", service.session, persist=False)
        for sequence in range(1, 6):
            await frame(sequence, sequence > 3)
        assert len(playback("pi-a")) == 1
        assert reactions.result_for_camera("session") == "presence_voice_played"

        from venom_module_rider.api.pipeline_routes import pipeline_status

        state = SimpleNamespace(rider=service, rider_presence_reactions=reactions)
        api_request = SimpleNamespace(app=SimpleNamespace(state=state))
        clients["pi-a"].pipeline["camera_session"] = "restarted-camera"
        status = await pipeline_status(api_request)
        assert status["presence_reaction"] == "awaiting_observation"
        assert not playback("pi-b")
        assert not clients["pi-b"].calls

        await service.select(None, service.session, persist=False)
        await frame(6, True)
        assert reactions.last_result == "device_unavailable"
        await service.select("pi-b", service.session, persist=False)
        assert reactions.result_for_camera("new-session") == "awaiting_observation"
        clients["pi-b"].supported = False  # Older Pi without a camera contract.
        await frame(1, True, "old-session")
        assert reactions.result_for_camera(None) == "presence_unavailable"
        clients["pi-b"].supported = True
        await frame(1, True, "new-session")
        await frame(2, True, "new-session")
        assert reactions.result_for_camera("new-session") == "awaiting_observation"
        assert not playback("pi-b")
        for sequence in range(3, 8):
            await frame(sequence, sequence > 5, "new-session")
        assert len(playback("pi-b")) == len(playback("pi-a")) == 1
        assert engines.execute.await_count == 2
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_presence_worker_survives_cancellation_of_a_shared_camera_read(
    monkeypatch,
):
    from venom_core.services.agent_personality import AgentPersonality

    from venom_module_rider import presence_reactions

    monkeypatch.setattr(
        presence_reactions, "ensure_module_mutation_allowed", lambda **_: None
    )
    monkeypatch.setattr(
        presence_reactions,
        "current_personality",
        lambda: AgentPersonality("friendly", "pl", "face"),
    )
    monkeypatch.setattr(presence_reactions, "_POLL_SECONDS", 0.01)
    first_read = asyncio.Event()
    new_read = asyncio.Event()

    class SwitchingPi(PiFixture):
        async def json(self, path, *, method="GET", body=None, **kwargs):
            if path == "/api/resource/camera/pipeline":
                if self.device.id == "pi-a":
                    first_read.set()
                    await asyncio.Event().wait()
                else:
                    new_read.set()
            return await super().json(path, method=method, body=body, **kwargs)

    devices = (
        Device("pi-a", "Pi A", "http://127.0.0.1", "device"),
        Device("pi-b", "Pi B", "http://127.0.0.2", "device"),
    )
    service = RiderService(devices, client_factory=SwitchingPi)
    await service.select("pi-a", service.session, persist=False)
    worker = asyncio.create_task(presence_reactions.PresenceReactions(service).run())
    try:
        await asyncio.wait_for(first_read.wait(), timeout=1)
        await service.select("pi-b", service.session, persist=False)
        await asyncio.wait_for(new_read.wait(), timeout=1)
        assert not worker.done()
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
        await service.close()
    assert worker.cancelled()
