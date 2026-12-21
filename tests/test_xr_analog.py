"""Rider XR integration through the panel API, always in-process."""

import asyncio
import time

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from test_motion_study import snapshot
from test_panel_control import bind
from test_rider import command, domain
from xr_demo_server import create_app

from venom_module_rider.api.schemas import Command
from venom_module_rider.errors import RiderError
from venom_module_rider.samples_registry import SamplesRegistry
from venom_module_rider.service import RiderService

PREFIX = "/api/v1/rider/"
PANEL = "xr-fixture"


def hold(vx=0.5, yaw=-0.25, direction="forward", **kwargs):
    return dict(
        direction=direction,
        mode="hold",
        device_settings=True,
        panel_id=PANEL,
        analog={"vx": vx, "yaw": yaw},
        **kwargs,
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"analog": None},
        {"analog": {"vx": 0.5}},
        {"analog": {"vx": 0, "yaw": 0}},
        {"analog": {"vx": 1.01, "yaw": 0}},
        {"analog": {"vx": 1, "yaw": float("nan")}},
        {"analog": {"vx": True, "yaw": 0}},
        {"analog": {"vx": "1", "yaw": 0}},
        {"analog": {"vx": 1, "yaw": 0, "other": 1}},
        {"mode": "pulse"},
        {"mode": "release"},
        {"direction": "backward"},
        {"device_settings": False},
        {"intervene": False},
        {"panel_id": None},
        {"operator_consent": True},
        {"direction": "right", "analog": {"vx": 0, "yaw": 1}},
        {"direction": "left", "turn_mode": "in_place", "analog": {"vx": 0, "yaw": 1}},
    ],
)
def test_bad_axes_and_mismatched_metadata_are_rejected(changes):
    with pytest.raises(ValidationError):
        Command(action="move", **(hold() | changes))


@pytest.mark.parametrize("version", [True, 1.0, "1", 2, None])
async def test_old_firmware_never_receives_analog(version):
    service, pi = domain()
    pi.controls["control_modes"]["analog_hold_version"] = version
    await service.select("demo", service.session)
    try:
        await bind(service, pi, PANEL)
        with pytest.raises(RiderError, match="analog_hold_unsupported"):
            await service.control(command(pi, "move", **hold()), service.session)
        assert not pi.safety()["moving"]
    finally:
        await service.close()


@pytest.fixture
def simulator(monkeypatch):
    async def no_transport(*args, **kwargs):
        raise AssertionError("offline test opened a real transport")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", no_transport)
    app = create_app()
    with TestClient(app) as client:
        config = client.get(PREFIX + "config").json()
        assert config["demo_guard_version"] == 1
        assert config["devices"] == [{"id": "demo", "label": "Demo", "mode": "demo"}]
        client.headers.update(
            {
                "X-Rider-Session": config["session"],
                "X-Rider-Demo-Session": config["session"],
            }
        )
        yield client, app.state.rider.demo_states["demo"]


def arm(client, pi):
    response = client.post(
        PREFIX + "control",
        json=command(
            pi,
            "arm",
            owner="manual",
            arming_mode="operator",
            panel_id=PANEL,
            operator_consent=True,
            operator_plan="XR simulation only",
        ),
    )
    assert response.status_code == 200, response.text


def test_camera_analog_release_stop_and_session(simulator):
    client, pi = simulator
    assert (
        client.post(
            PREFIX + "goal/s2_camera_preview", json={"enabled": True}
        ).status_code
        == 200
    )
    first = client.get(PREFIX + "camera/raw")
    assert first.headers["x-rider-source"] == "demo"
    assert first.headers["x-rider-stale"] == "false"
    arm(client, pi)
    rows = pi.controls["directions"]
    for vx, yaw, direction in (
        (0.5, -0.25, "forward"),
        (-0.9, 0.75, "backward"),
        (0, 1, "right"),
        (0, -1, "left"),
    ):
        fields = hold(
            vx, yaw, direction, **({"turn_mode": "in_place"} if not vx else {})
        )
        result = client.post(PREFIX + "control", json=command(pi, "move", **fields))
        assert result.status_code == 200, result.text
        safety = result.json()["data"]["safety"]
        assert safety["moving"] and safety["simulated"]
        assert safety["output"]["lx"] == pytest.approx(vx * rows[direction]["speed"])
        assert safety["output"]["az"] == pytest.approx(
            yaw * rows["right" if yaw > 0 else "left"]["speed"]
        )
        fields.pop("analog")
        fields["mode"] = "release"
        assert (
            client.post(
                PREFIX + "control", json=command(pi, "move", **fields)
            ).status_code
            == 200
        )
        assert pi.state == "ARMED" and not pi.safety()["moving"]
    second = client.get(PREFIX + "camera/raw")
    assert second.headers["x-rider-frame-id"] != first.headers["x-rider-frame-id"]
    assert (
        client.post(
            PREFIX + "control", json={"action": "stop", "analog": "bad"}
        ).status_code
        == 200
    )
    assert pi.state == "DISARMED"
    client.headers["X-Rider-Demo-Session"] = "stale"
    assert client.get(PREFIX + "camera/raw").status_code == 409
    assert client.post(PREFIX + "control", json={"action": "stop"}).status_code == 409


def test_analog_bounded_by_ownership_expiry_and_preset(simulator):
    client, pi = simulator
    arm(client, pi)

    def send(**changes):
        return client.post(
            PREFIX + "control", json=command(pi, "move", **(hold() | changes))
        )

    assert send(panel_id="another").status_code == 409
    pi.stale = True
    assert send().status_code == 409
    pi.stale = False
    pi.arming_mode = "timed"
    assert send().status_code == 409
    pi.arming_mode = "operator"
    assert send(ts=time.time() - 1).status_code == 409
    assert send(settings_revision=-1).status_code == 409
    left = pi.controls["directions"]["left"]
    left["speed"] = 0
    assert send().status_code == 409
    assert not pi.safety()["moving"]
    left.update(speed=0.3, minimum=0.1)
    assert send().status_code == 200
    assert pi.safety()["output"]["az"] == -0.1
    pi.deadline = time.monotonic() - 1
    assert pi.safety()["output"] == {"lx": 0, "az": 0}
    assert pi.state == "ARMED"


async def test_scoped_read_prevents_device_switch_but_never_blocks_stop(monkeypatch):
    app = create_app()
    async with app.router.lifespan_context(app):
        service = app.state.rider
        pi = service.demo_states["demo"]
        began, resume = asyncio.Event(), asyncio.Event()

        async def delayed_image(stream):
            began.set()
            await resume.wait()
            return b"fixture", "image/png", {}

        monkeypatch.setattr(service, "camera", delayed_image)
        await bind(service, pi, PANEL)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers={"X-Rider-Demo-Session": service.session},
        ) as client:
            pending = asyncio.create_task(client.get(PREFIX + "camera/raw"))
            try:
                await asyncio.wait_for(began.wait(), 2)
                with pytest.raises(RiderError, match="demo_request_in_progress"):
                    await service.select(None, service.session)
                response = await client.post(
                    PREFIX + "control", json={"action": "stop"}
                )
                assert response.status_code == 200 and pi.state == "DISARMED"
            finally:
                resume.set()
                await pending
            assert not service.demo_requests
            await service.select(None, service.session)
            assert "demo_guard_version" not in service.config()
            client.headers["X-Rider-Demo-Session"] = service.session
            assert (await client.get(PREFIX + "camera/raw")).status_code == 409


async def test_stop_preempts_hold_waiting_for_negotiation(monkeypatch):
    app = create_app()
    async with app.router.lifespan_context(app):
        service = app.state.rider
        pi = service.demo_states["demo"]
        await bind(service, pi, PANEL)
        real_read = service.read

        async def stop_then_return_capabilities(path, ttl):
            await service.control({"action": "stop"}, service.session)
            return await real_read(path, ttl)

        monkeypatch.setattr(service, "read", stop_then_return_capabilities)
        with pytest.raises(RiderError, match="command_superseded"):
            await service.control(command(pi, "move", **hold()), service.session)
        assert not pi.safety()["moving"]


async def test_motion_study_retains_axes_instead_of_full_preset(tmp_path):
    service = RiderService(())
    registry = SamplesRegistry(tmp_path)
    try:
        await service.restore("demo")
        pi = service.demo_states["demo"]
        await service.status("calibration")
        service.samples = registry
        study = await registry.start(
            "study", "demo", {"kind": "manual", "scene_group": "motion-study-v1:wood"}
        )
        sid = study["session_id"]
        await bind(service, pi, PANEL)
        await service.control(command(pi, "move", **hold()), service.session)
        await registry.end(sid)
        rows = (await snapshot(registry, sid))["evidence"]["records"]
        events = [row["host"]["intent"] for row in rows if row["kind"] == "command"]
        moves = [event for event in events if event["action"] == "move"]
        assert len(moves) == 2
        for intent in moves:
            assert intent["intensity"] is None
            assert intent["analog"] == hold()["analog"]
        assert all("analog" not in e for e in events if e["action"] == "arm")
    finally:
        await registry.close()
        await service.close()


def test_device_guard_rejects_demo_before_commands(simulator):
    client, pi = simulator
    del client.headers["X-Rider-Demo-Session"]
    client.headers["X-Rider-Device-Session"] = client.headers["X-Rider-Session"]
    assert client.get(PREFIX + "status").status_code == 409
    assert client.post(PREFIX + "control", json={"action": "stop"}).status_code == 409
    assert pi.state == "DISARMED"


async def test_device_guard_pins_reads_and_stop_to_selected_session(monkeypatch):
    from test_rider import host_app

    from venom_module_rider.config import Device

    service, pi = domain()
    # The injected ASGI transport has no network access, even in device mode.
    service.devices["fixture"] = Device("fixture", "Fixture", "http://127.0.0.1")
    await service.select("fixture", service.session)
    began, resume = asyncio.Event(), asyncio.Event()

    async def delayed_image(stream):
        began.set()
        await resume.wait()
        return b"fixture", "image/jpeg", {}

    monkeypatch.setattr(service, "camera", delayed_image)
    try:
        await bind(service, pi, PANEL)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=host_app(service)), base_url="http://test"
        ) as client:
            config = (await client.get(PREFIX + "config")).json()
            assert config["device_guard_version"] == 1
            assert "demo_guard_version" not in config
            session = config["session"]
            device = {"X-Rider-Device-Session": session}
            both = {**device, "X-Rider-Session": session}
            for invalid in (
                device,
                {**both, "X-Rider-Session": "old"},
                {**both, "X-Rider-Demo-Session": session},
                {"X-Rider-Device-Session": "old", "X-Rider-Session": "old"},
            ):
                assert (
                    await client.get(PREFIX + "camera/raw", headers=invalid)
                ).status_code == 409
                denied = await client.post(
                    PREFIX + "control", headers=invalid, json={"action": "stop"}
                )
                assert denied.status_code == 409 and pi.state == "ARMED"
            assert not began.is_set()
            pending = asyncio.create_task(
                client.get(PREFIX + "camera/raw", headers=both)
            )
            try:
                await asyncio.wait_for(began.wait(), 2)
                with pytest.raises(RiderError, match="device_request_in_progress"):
                    await service.select(None, service.session)
                response = await client.post(
                    PREFIX + "control", headers=both, json={"action": "stop"}
                )
                assert response.status_code == 200 and pi.state == "DISARMED"
            finally:
                resume.set()
                await pending
            assert not service.device_requests
            switched = await client.post(
                PREFIX + "config", headers=both, json={"device_id": None}
            )
            assert switched.status_code == 200, switched.text
            assert "device_guard_version" not in service.config()
            assert (
                await client.get(PREFIX + "camera/raw", headers=both)
            ).status_code == 409
    finally:
        await service.close()


def test_demo_config_does_not_pin_itself(simulator):
    client, _ = simulator
    response = client.post(PREFIX + "config", json={"device_id": None})
    assert response.status_code == 200, response.text


def test_null_intervention_cannot_enter_analog_takeover(simulator):
    client, pi = simulator
    arm(client, pi)
    body = command(pi, "move", **hold())
    body["operator_intervention_version"] = None
    response = pi._apply_control(body, "move")
    assert b"analog_hold_requires_panel_arm" in response.body
    assert response.status_code == 409
    assert not pi.safety()["moving"]


def test_arc_is_independent_of_camera_polling(monkeypatch):
    from venom_module_rider import simulation

    now = 0.0
    monkeypatch.setattr(
        simulation, "time", type("Clock", (), {"monotonic": lambda: now})
    )
    single = simulation.DemoSimulation()
    frequent = simulation.DemoSimulation()
    single.linear = frequent.linear = 2.0
    single.yaw = frequent.yaw = 1.0
    for i in range(1, 11):
        now = i / 10
        frequent.update(1)
    single.update(1)
    assert (single.x, single.y, single.heading) == pytest.approx(
        (frequent.x, frequent.y, frequent.heading)
    )
    assert single.y < 0 and single.x > 0
