"""In-process Pi contract model and test fixture; no sockets or hardware drivers."""

from __future__ import annotations

import copy
import hashlib
import io
import json
import math
import time
import uuid
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from PIL import Image, ImageDraw

from .demo_compute import GOALS, compute_response, goal_rows

NAVIGATION_CONTRACT = "rider.navigation_loop"
TASKS_CONTRACT = "rider.tasks"
FACE_STUDIO_CONTRACT = "rider.face_studio"
FACE_CONTRACT = "rider.face"

CONTRACTS = json.loads(
    (Path(__file__).parent / "fixtures/pi-contracts.json").read_text()
)


def envelope(data, family="rider.safety", version=1, *, status=200, operation=None):
    return JSONResponse(
        {
            "meta": {
                "envelope_version": 1,
                "contract_id": family,
                "contract_version": version,
                "host": "pi",
                "source": "demo",
                "observed_at": data.get("observed_at"),
                "generated_at": time.time(),
                "server_time": time.time(),
                "stale": False,
                "offline": False,
                "partial": False,
            },
            "ok": status < 400,
            "data": data,
            "error": {"code": data["error"]} if status >= 400 else None,
            "operation": operation,
        },
        status_code=status,
        media_type="application/vnd.rider.api+json;version=1",
    )


class DemoPi:
    def __init__(self, *, navigation=None, simulate=False):
        from .demo_conversation import attach

        attach(self)
        from .simulation import DemoSimulation

        self.simulation = DemoSimulation() if simulate else None
        self.controls = copy.deepcopy(CONTRACTS["settings"])
        if simulate:
            self.controls["control_modes"]["in_place_turn_version"] = 1
            self.controls["control_modes"]["analog_hold_version"] = 1
        self.library = copy.deepcopy(CONTRACTS["face"])
        self.runtime = {"running": False, **copy.deepcopy(self.library)}
        self.generation = uuid.uuid4().hex
        self.instance = "demo-pi"
        self.state = "DISARMED"
        self.seq = -1
        self.deadline = 0.0
        self.height: dict[str, Any] = {"value": 95, "ts": None}
        self.balance: dict[str, Any] = {"enabled": True, "ts": None}
        self.camera_on = False
        self.lcd_on = False
        self.goals = {"s2_camera_preview": False, "s5_voice": False, "s0_core": True}
        self.goals.update(dict.fromkeys(GOALS, False))
        self.compute_executor = None
        self.compute_revision = 1
        self.trace: list[dict] = []
        self.history: list[dict] = []
        self.ack = None
        self.offline = False
        self.stale = False
        self.owner = None
        self.panel_id = None
        self.arming_deadline = None
        self.arming_mode = "operator"
        self.navigation = navigation
        if navigation:
            navigation.attach(self)

    def safety(self):
        """Report simulated safety and expire timed arming before publication."""
        self._advance_simulation()
        now = time.time()
        if (
            self.arming_deadline is not None
            and time.monotonic() >= self.arming_deadline
        ):
            self.state, self.owner, self.deadline = "DISARMED", None, 0.0
            self.arming_deadline = None
            self.panel_id = None
        moving = self.deadline > time.monotonic()
        if not moving:
            self.deadline = 0.0
        return {
            "contract_version": 1,
            **(
                {"operator_control": self.navigation.operator_status()}
                if self.navigation
                else {}
            ),
            "remote_decision_deadline_supported": self.navigation is not None,
            "scoped_stop_generation_supported": self.navigation is not None,
            "state": self.state,
            "ready": not self.stale,
            "can_move": self.state == "ARMED" and not self.stale,
            "panel_motion_enabled": self.state == "ARMED"
            and not self.stale
            and self.owner in {None, "manual"},
            "test_motion_enabled": False,
            "panel_control": {"version": 1, "holder": self.panel_id},
            "owner": (self.owner or "manual") if self.state == "ARMED" else None,
            "execution_context": "panel" if self.state == "ARMED" else None,
            "arming_mode": self.arming_mode,
            "generation": self.generation,
            "instance_id": self.instance,
            "last_seq": self.seq,
            "observed_at": now - 10 if self.stale else now,
            "stale": self.stale,
            "hardware_ready": True,
            "read_only": self.state != "ARMED",
            "moving": moving,
            "deadline": self.deadline,
            "output": {"lx": 0.1 if moving else 0, "az": 0},
            "target": {"lx": 0.1 if moving else 0, "az": 0},
            "last_ack": self.ack,
            "lease_remaining_s": (
                max(0.0, self.arming_deadline - time.monotonic())
                if self.arming_deadline is not None
                else None
            ),
            "manual_settings": copy.deepcopy(self.controls),
            "actuators": {"height": self.height, "balance": self.balance},
            "capabilities": {
                name: {
                    "available": name != "action",
                    "stop_verified": name in {"move", "turn"},
                    "verification": "fixture",
                    "physical_completion": "not_applicable",
                    **({"parameter": descriptor} if descriptor else {}),
                }
                for name, descriptor in {
                    "move": None,
                    "turn": None,
                    "action": None,
                    **self.controls["parameter_schema"]["actuator_fields"],
                }.items()
            },
            **(self.simulation.snapshot(self) if self.simulation else {}),
        }

    def control(self, body):
        """Apply a simulated command and record one accepted acknowledgement."""
        action = body.get("action")
        if self.simulation:
            self.simulation.update(self.deadline)
        if action in {"stop", "disarm"}:
            error = self._stop_control(body)
        else:
            error = self._apply_control(body, action)
        if error is not None:
            return error
        self.ack = {
            "request_id": body.get("request_id"),
            "action": action,
            "source": body.get("source"),
            "execution_context": body.get("execution_context"),
            "channel": body.get("channel"),
            "panel_id": body.get("panel_id"),
            "seq": body.get("seq"),
            "command_generation": body.get("generation"),
            "generation": self.generation,
            "observed_at": time.time(),
            "accepted": True,
            "status": "executed",
            "reason": "fixture_accepted",
            "physical_completion": "not_applicable",
        }
        self.history.insert(0, self.ack)
        self.history = self.history[:10]
        return envelope(
            {
                "safety": self.safety(),
                "server_time": time.time(),
                "ack": self.ack,
                "confirmed": True,
                "pending": False,
                "request_id": body.get("request_id"),
                "physical_completion": "not_applicable",
            },
            operation={
                "status": "executed",
                "confirmed": True,
                "actuation": False,
                "physical_completion": "not_applicable",
                "evidence": "fixture",
                "request_id": body.get("request_id"),
            },
        )

    def settings(self, body):
        """Validate and store a copied calibration candidate atomically."""
        if body.get("revision") != self.controls["revision"]:
            return envelope({"error": "manual_settings_conflict"}, status=409)
        if self.safety()["moving"]:
            return envelope({"error": "manual_settings_requires_idle"}, status=409)
        candidate = copy.deepcopy(self.controls)
        candidate["values"].update(body.get("values") or {})
        for direction, patch in (body.get("directions") or {}).items():
            if direction not in candidate["directions"]:
                return envelope({"error": "manual_direction"}, status=400)
            candidate["directions"][direction].update(patch)
        for row in candidate["directions"].values():
            if self._invalid_direction(row):
                return envelope(
                    {"error": "manual_settings_direction_range"}, status=400
                )
        profile = body.get("profile")
        if profile:
            error = self._update_profile(candidate, profile)
            if error is not None:
                return error
        candidate["revision"] += 1
        candidate["observed_at"] = time.time()
        active = candidate["profiles"].get(candidate["active_profile"])
        candidate["profile_modified"] = bool(
            active
            and any(active[key] != candidate[key] for key in ("values", "directions"))
        )
        self.controls = candidate
        return envelope(copy.deepcopy(candidate), "rider.calibration")

    def resource(self, name):
        state = (
            self.camera_on
            if name == "camera"
            else self.lcd_on
            if name == "lcd"
            else False
        )
        return {
            "name": name,
            "contract_version": 2,
            "state": "on" if state else "off",
            "known": True,
            "free": not state,
            "holders": [],
            "consumers": [],
            "activity": {
                "state": "on" if state else "off",
                "enabled": state,
                "on": state,
                "known": True,
                "observed_at": time.time(),
            },
            "observed_at": time.time(),
            "generation": 0,
        }

    def image(self, spec=None, *, camera=False):
        """Render a fixture image without starting a physical camera or display."""
        image = Image.new("RGB", (320, 180) if camera else (240, 240), "#0d1c2e")
        draw = ImageDraw.Draw(image)
        if camera:
            draw.rectangle((32, 30, 286, 142), outline="#61c8d4", width=3)
            draw.text((45, 65), "DEMO - no physical camera", fill="#cce3ee")
            if self.simulation:
                self.simulation.update(self.deadline)
                draw.text(
                    (45, 88),
                    f"vx {self.simulation.linear:+.2f}  yaw {self.simulation.yaw:+.2f}",
                    fill="#6ef7d7",
                )
                draw.text((45, 108), f"t {time.monotonic():.2f}", fill="#adc4de")
        else:
            self._draw_face(draw, spec)
        output = io.BytesIO()
        image.save(output, format="PNG")
        return Response(
            output.getvalue(),
            media_type="image/png",
            headers={
                "Cache-Control": "no-store",
                "X-Rider-Source": "demo",
                "X-Rider-Frame-Id": str(time.monotonic_ns()),
                "X-Rider-Observed-At": str(time.time()),
                "X-Rider-Stale": "false",
            },
        )

    def _update_profile(self, candidate, profile):
        """Apply one profile operation to the copied calibration candidate."""
        action = profile.get("action")
        id_ = profile.get("id")
        if action == "create":
            if len(candidate["profiles"]) >= 16:
                return envelope({"error": "manual_profile_limit"}, status=400)
            id_ = uuid.uuid4().hex
            candidate["profiles"][id_] = {
                "name": profile.get("name", "Demo"),
                "values": copy.deepcopy(candidate["values"]),
                "directions": copy.deepcopy(candidate["directions"]),
            }
            candidate["active_profile"] = id_
        elif id_ not in candidate["profiles"]:
            return envelope({"error": "manual_profile_unknown"}, status=400)
        elif action == "apply":
            row = candidate["profiles"][id_]
            candidate["values"] = copy.deepcopy(row["values"])
            candidate["directions"] = copy.deepcopy(row["directions"])
            candidate["active_profile"] = id_
        elif action == "save":
            candidate["profiles"][id_].update(
                values=copy.deepcopy(candidate["values"]),
                directions=copy.deepcopy(candidate["directions"]),
                name=profile.get("name", candidate["profiles"][id_]["name"]),
            )
            candidate["active_profile"] = id_
        elif action == "rename":
            candidate["profiles"][id_]["name"] = profile.get("name", "Demo")
        elif action == "delete":
            del candidate["profiles"][id_]
            if candidate["active_profile"] == id_:
                candidate["active_profile"] = None
        else:
            return envelope({"error": "manual_profile_action"}, status=400)
        return None

    @staticmethod
    def _invalid_direction(row):
        """Validate calibrated direction bounds before storing settings."""
        return (
            any(
                type(v) not in (int, float) or not math.isfinite(v)
                for v in row.values()
            )
            or not 0 <= row["minimum"] <= row["maximum"] <= 1
            or (
                row["speed"] != 0
                and (not row["minimum"] <= row["speed"] <= row["maximum"])
            )
            or (not 0 < row["step"] <= max(row["maximum"] - row["minimum"], 1))
            or (not 0.01 <= row["duration"] <= 1)
        )

    def _advance_simulation(self):
        """Advance fixture simulation before reading the safety clock."""
        if self.simulation:
            self.simulation.update(self.deadline)

    def _draw_face(self, draw, spec):
        """Render a fixture face without changing display resources."""
        initial = (spec or {}).get("initial") or {}
        dx = float(initial.get("eyes.dx", 0)) * 10
        dy = float(initial.get("eyes.dy", 0)) * 10
        skin = (spec or {}).get("skin", "none")
        if skin != "none":
            draw.ellipse((22, 12, 218, 229), fill="#b4c6d5")
        blink = float(initial.get("eyes.blink", 0))
        for x in (79, 161):
            draw.ellipse((x - 22, 72, x + 22, 122), fill="#e1f9ff")
            draw.ellipse((x - 9 + dx, 85 + dy, x + 9 + dx, 111 + dy), fill="#30b9d1")
            if blink > 0.5:
                draw.line((x - 22, 98, x + 22, 98), fill="#0d1c2e", width=9)
        curve = float(initial.get("mouth.curve", 0.3))
        if curve < 0:
            draw.arc((78, 165, 162, 210), 190, 350, fill="#7edce5", width=5)
        else:
            draw.arc((78, 145, 162, 190), 10, 170, fill="#7edce5", width=5)

    def _stop_control(self, body):
        """Stop the operator lane and rotate the simulated generation."""
        if self.simulation:
            self.simulation.stop()
        if (
            "expected_generation" in body
            and body["expected_generation"] != self.generation
        ):
            return envelope({"error": "stale_stop_generation"}, status=409)
        if self.navigation:
            if self.navigation.operator_mode:
                self.navigation.pause_operator("operator_stop")
            else:
                self.navigation.halt("operator_stop")
        self.state = "DISARMED"
        self.owner = None
        self.panel_id = None
        self.arming_deadline = None
        self.deadline = 0.0
        self.generation = uuid.uuid4().hex
        self.seq = -1
        return None

    def _validate_control_envelope(self, body):
        """Reject stale sequence and timestamps before simulated takeover."""
        supersedes = bool(
            self.navigation and self.navigation.supersedes_operation(body)
        )
        last_seq = self.navigation.operation_origin_sequence if supersedes else self.seq
        if (
            body.get("generation") != self.generation
            and not supersedes
            and not (self.simulation and self.simulation.release_origin(self, body))
            or type(body.get("seq")) is not int
            or body["seq"] <= last_seq
        ):
            return envelope({"error": "stale_generation_or_sequence"}, status=409)
        if (
            not isinstance(body.get("ts"), (int, float))
            or time.time() - body["ts"] > body.get("ttl_ms", 0) / 1000
            or body["ts"] > time.time() + 0.1
        ):
            return envelope({"error": "expired_command"}, status=409)
        return None

    def _apply_control(self, body, action):
        """Apply one validated non-STOP command before recording its ACK."""
        error = self._validate_control_envelope(body)
        if error is not None:
            return error
        if "analog" in body and (
            not self.simulation
            or self.stale
            or self.arming_mode != "operator"
            or self.owner != "manual"
            or not self.panel_id
            or self.panel_id != body.get("panel_id")
            or body.get("intervene") is not None
            or body.get("operator_intervention_version") is not None
        ):
            return envelope({"error": "analog_hold_requires_panel_arm"}, status=409)
        transferred, error = self._operator_takeover(body, action)
        if error is not None:
            return error
        if action in {"navigation_pause", "navigation_resume"} or (
            self.simulation and transferred and body.get("mode") == "release"
        ):
            pass  # The takeover handler already applied this action.
        elif action == "clear_estop":
            self.state = "DISARMED"
            self.generation = uuid.uuid4().hex
            self.deadline = 0.0
        elif action == "arm":
            error = self._arm_control(body)
            if error is not None:
                return error
        elif action in {"move", "height", "balance"}:
            error = self._manual_control(body, action)
            if error is not None:
                return error
        self.seq = body["seq"]
        return None

    def _arm_control(self, body):
        """Validate consent and establish the requested arming lease."""
        if self.state == "ARMED":
            return envelope({"error": "already_armed_disarm_first"}, status=409)
        if self.state == "ESTOP":
            return envelope({"error": "estop_active"}, status=409)
        if body.get("operator_consent") is not True or not body.get("operator_plan"):
            return envelope({"error": "operator_consent_required"}, status=400)
        opt_in = "operator_control_version" in body
        if opt_in and not (
            self.navigation is not None
            and type(body["operator_control_version"]) is int
            and body["operator_control_version"] == 1
            and body.get("owner") == "navigation"
            and body.get("execution_context") == "panel"
            and body.get("arming_mode") == "timed"
            and isinstance(body.get("panel_id"), str)
            and bool(body["panel_id"].strip())
            and type(body.get("lease_s")) in (int, float)
            and math.isfinite(body["lease_s"])
            and 0 < body["lease_s"] <= 10
        ):
            return envelope({"error": "operator_control_invalid"}, status=409)
        if self.navigation:
            self.navigation.halt("operator_takeover")
            self.navigation.operator_mode = opt_in
            self.generation = uuid.uuid4().hex
            self.deadline = 0.0
        self.owner = body.get("owner", "manual")
        self.panel_id = (
            body.get("panel_id")
            if (
                self.owner == "manual"
                or self.navigation
                and self.navigation.operator_mode
            )
            else None
        )
        self.arming_mode = body.get(
            "arming_mode", "timed" if self.owner == "navigation" else "operator"
        )
        self.arming_deadline = (
            time.monotonic() + min(float(body.get("lease_s", 10)), 10)
            if self.arming_mode == "timed"
            else None
        )
        self.state = "ARMED"
        if opt_in and self.navigation:
            self.navigation.operation_id = body["request_id"]
            self.navigation.operation_origin_generation = self.generation
            self.navigation.operation_origin_sequence = body["seq"]
            self.navigation.operator_state = "qualifying"
        return None

    def _manual_control(self, body, action):
        """Require manual authority and current calibration."""
        if self.panel_id is not None and body.get("panel_id") != self.panel_id:
            return envelope({"error": "panel_owner_mismatch"}, status=409)
        if self.state != "ARMED" or self.owner not in {None, "manual"}:
            return envelope({"error": "motion_not_armed"}, status=409)
        if body.get("settings_revision") != self.controls["revision"]:
            return envelope({"error": "manual_settings_stale"}, status=409)
        if action == "move":
            try:
                self._move_control(body)
            except ValueError as exc:
                return envelope({"error": str(exc)}, status=409)
        elif action == "height":
            return self._height_control(body)
        else:
            return self._balance_control(body)
        return None

    def _move_control(self, body):
        """Set the simulated movement deadline and drive output."""
        if body.get("mode") == "release":
            deadline = 0.0
        else:
            duration = (
                self.controls["control_modes"]["hold_timeout_ms"] / 1000
                if body.get("mode") == "hold"
                else self.controls["directions"][body["direction"]]["duration"]
            )
            deadline = time.monotonic() + duration
        if self.simulation:
            self.simulation.drive(self, body)
        self.deadline = deadline

    def _height_control(self, body):
        """Validate calibrated height before changing fixture state."""
        descriptor = self.controls["parameter_schema"]["actuator_fields"]["height"]
        value = body.get("height")
        if (
            type(value) is not int
            or not descriptor["minimum"] <= value <= descriptor["maximum"]
        ):
            return envelope({"error": "invalid_height"}, status=400)
        self.height = {"value": value, "ts": time.time()}
        return None

    def _balance_control(self, body):
        """Accept a boolean balance toggle without coercion."""
        if type(body.get("enabled")) is not bool:
            return envelope({"error": "invalid_balance"}, status=400)
        self.balance = {"enabled": body["enabled"], "ts": time.time()}
        return None

    def _operator_takeover(self, body, action):
        """Apply simulation takeover and operator navigation command validation."""
        transferred = False
        if self.simulation:
            try:
                transferred = self.simulation.takeover(self, body)
            except ValueError as exc:
                return False, envelope({"error": str(exc)}, status=409)
        if action in {"navigation_pause", "navigation_resume"} or (
            action == "move" and body.get("intervene") is True and not transferred
        ):
            if self.navigation is None:
                return False, envelope(
                    {"error": "operator_control_not_available"}, status=409
                )
            try:
                self.navigation.operator_command(body)
            except ValueError as exc:
                return False, envelope({"error": str(exc)}, status=409)
        return transferred, None


def _fixture_control_state(state, path, _body):
    """Handle the control state fixture route in dispatch order."""
    if path == "/api/control/state":
        return envelope(
            {
                "server_time": time.time(),
                "safety": state.safety(),
                "ack": state.ack,
            }
        )
    return None


def _fixture_control_command(state, path, body):
    """Handle the control command fixture route in dispatch order."""
    if path in {"/api/control", "/api/safety"}:
        result = state.control(body)
        if result.status_code < 400:
            from .demo_conversation import manual

            manual(state)
        return result
    return None


def _fixture_calibration(state, path, body):
    """Handle the calibration fixture route in dispatch order."""
    if path == "/api/calibration/controls":
        return (
            state.settings(body)
            if body
            else envelope(copy.deepcopy(state.controls), "rider.calibration")
        )
    return None


def _fixture_telemetry(state, path, _body):
    """Handle the telemetry fixture route in dispatch order."""
    if path == "/state":
        sensors = {
            name: {
                "value": value,
                "unit": unit,
                "ready": True,
                "stale": state.stale,
                "observed_at": time.time(),
                "quality": "fixture",
            }
            for name, value, unit in (
                ("battery", 0.89, "ratio"),
                ("roll", -0.8, "sdk_raw"),
                ("pitch", -3.2, "sdk_raw"),
                ("yaw", 8.4, "sdk_raw"),
            )
        }
        return envelope(
            {
                "devices": {
                    "xgo": {
                        "source": "demo",
                        "instance_id": state.instance,
                        "sensor_quality": {"sensors": sensors, "ready": True},
                        "fw": "DEMO",
                        "observed_at": time.time(),
                    }
                },
                "camera": state.resource("camera"),
            },
            "rider.telemetry",
        )
    return None


def _fixture_health(state, path, _body):
    """Handle the health fixture route in dispatch order."""
    if path == "/healthz":
        return envelope(
            {
                "ok": True,
                "uptime_s": 120,
                "bus": {"last_msg_age_s": 0.1, "last_heartbeat_age_s": 0.2},
                "camera": state.resource("camera"),
                "lcd": state.resource("lcd"),
            },
            "rider.health",
        )
    return None


def _fixture_system(_state, path, _body):
    """Handle the system fixture route in dispatch order."""
    if path == "/sysinfo":
        stamps = [time.time() - (29 - i) * 2 for i in range(30)]
        cpu = [round(14 + 2 * math.sin(i), 1) for i in range(30)]
        return envelope(
            {
                "cpu_pct": cpu[-1],
                "cpu_peak_pct": 19,
                "mem_pct": 24,
                "mem_used_mb": 240,
                "mem_total_mb": 1000,
                "disk_used_gb": 8,
                "disk_total_gb": 32,
                "disk_pct": 25,
                "temp_c": 42,
                "load1": 0.3,
                "load5": 0.2,
                "load15": 0.2,
                "hist_ts": stamps,
                "hist_cpu": cpu,
                "hist_cpu_peak": [19] * 30,
                "hist_mem": [24] * 30,
                "sampling": {"period_s": 2},
                "os_release": "Demo Linux",
                "ts": time.time(),
            },
            "rider.system",
        )
    return None


def _fixture_frame_service(_state, path, body):
    """Handle the frame service fixture route in dispatch order."""
    if path == "/svc/frame-distributor.service" and body.get("action") == "stop":
        return envelope(
            {"ok": True, "unit": "frame-distributor.service", "action": "stop"},
            "rider.services",
            2,
        )
    return None


def _fixture_resource(state, path, body):
    """Handle the resource fixture route in dispatch order."""
    if path.startswith("/api/resource/"):
        name = path.split("/")[-1]
        if body:
            on = body.get("action") == "on"
            if name == "camera":
                state.camera_on = on
            if name == "lcd":
                state.lcd_on = on
        return envelope(state.resource(name), "rider.resources")
    return None


def _fixture_navigation_image(state, path, _body):
    """Handle the navigation image fixture route in dispatch order."""
    if path.startswith("/camera/") and state.camera_on and state.navigation:
        return state.navigation.image()
    return None


def _fixture_camera_image(state, path, _body):
    """Handle the camera image fixture route in dispatch order."""
    if path.startswith("/camera/"):
        return (
            state.image(camera=True)
            if state.camera_on
            else envelope(
                {"error": "camera_off"},
                status=404,
            )
        )
    return None


def _fixture_catalog(state, path, _body):
    """Handle the catalog fixture route in dispatch order."""
    if path == "/api/logic/catalog":
        return envelope(
            {
                "contract_version": 2,
                "units": CONTRACTS["catalog"]["units"],
                "features": [
                    copy.deepcopy(row)
                    for row in CONTRACTS["catalog"]["features"]
                    if row["name"] in state.goals
                ]
                + goal_rows()
                + (state.navigation.rows() if state.navigation else []),
            },
            "rider.catalog",
            2,
        )
    return None


async def _fixture_navigation_trial(state, path, body):
    """Handle the navigation trial fixture route in dispatch order."""
    if path == "/api/navigation/trial":
        if state.navigation is None:
            return envelope({"error": "navigation_api_unavailable"}, status=503)
        try:
            result = await state.navigation.start_trial(body)
            return envelope(result, NAVIGATION_CONTRACT)
        except ValueError as exc:
            return envelope({"error": str(exc)}, NAVIGATION_CONTRACT, status=409)
    return None


def _fixture_navigation_config(state, path, body):
    """Handle the navigation config fixture route in dispatch order."""
    if state.navigation and path in {
        "/api/navigation/config",
        "/api/navigation/status",
    }:
        nav = state.navigation
        if path.endswith("status"):
            return envelope(nav.status, NAVIGATION_CONTRACT)
        if body:
            try:
                return envelope(
                    {"ok": True, "persisted": False, "config": nav.configure(body)},
                    NAVIGATION_CONTRACT,
                )
            except ValueError as exc:
                return envelope({"error": str(exc)}, NAVIGATION_CONTRACT, status=409)
        return envelope(nav.policy, NAVIGATION_CONTRACT)
    return None


async def _fixture_navigation_goal(state, path, body):
    """Handle the navigation goal fixture route in dispatch order."""
    if (
        state.navigation
        and path.startswith("/api/logic/feature/")
        and path.split("/")[-1] in state.navigation.state.goals
        and path.split("/")[-1] in {"s14_venom_navigation", "s15_venom_perception"}
    ):
        name = path.split("/")[-1]
        try:
            if body.get("enabled") is True:
                await state.navigation.start(name)
            else:
                state.navigation.halt("operator_loop_stop")
            return envelope(
                {
                    "name": name,
                    "enabled": body.get("enabled"),
                    "confirmed": True,
                    "actuation": False,
                },
                TASKS_CONTRACT,
                2,
            )
        except ValueError as exc:
            return envelope({"error": str(exc)}, TASKS_CONTRACT, 2, status=409)
    return None


def _fixture_logic_state(state, path, _body):
    """Handle the logic state fixture route in dispatch order."""
    if path == "/api/logic/state":
        return envelope(
            {
                "contract_version": 2,
                "features": {
                    name: {
                        "enabled": enabled,
                        "state": "running" if enabled else "stopped",
                    }
                    for name, enabled in state.goals.items()
                },
            },
            TASKS_CONTRACT,
            2,
        )
    return None


def _fixture_goal(state, path, body):
    """Handle the goal fixture route in dispatch order."""
    if path.startswith("/api/logic/feature/"):
        name = path.split("/")[-1]
        if name not in state.goals:
            return envelope({"error": "unknown_goal"}, status=404)
        if name in GOALS and body["enabled"] and state.compute_executor is None:
            return envelope({"error": "compute_executor_unavailable"}, status=503)
        state.goals[name] = body["enabled"]
        if name in {"s2_camera_preview", "s12_venom_vision"}:
            state.camera_on = (
                state.goals["s2_camera_preview"]
                or state.goals["s12_venom_vision"]
                or bool(state.navigation and state.navigation.status["running"])
            )
        return envelope({"name": name, "enabled": body["enabled"]}, TASKS_CONTRACT, 2)
    return None


def _fixture_history(state, path, _body):
    """Handle the history fixture route in dispatch order."""
    if path == "/api/motion/queue":
        return envelope(
            {"kind": "request_history", "items": state.history, "ack": state.ack}
        )
    return None


def _fixture_service_graph(_state, path, _body):
    """Handle the service graph fixture route in dispatch order."""
    if path == "/api/services/graph":
        return envelope(
            {
                "nodes": [
                    {**row, "state": {"active": "active", "source": "demo"}}
                    for row in CONTRACTS["catalog"]["units"]
                ],
                "edges": [],
                "contract_version": 2,
            },
            "rider.service_graph",
            2,
        )
    return None


def _fixture_service_logs(_state, path, _body):
    """Handle the service logs fixture route in dispatch order."""
    if path.startswith("/api/services/") and path.endswith("/logs"):
        return envelope(
            {"lines": ["DEMO: no hardware service"], "source": "demo"},
            "rider.services",
            2,
        )
    return None


def _fixture_gestures(state, path, body):
    """Handle the gestures fixture route in dispatch order."""
    if path == "/api/face-studio/gestures":
        if body:
            key = body.get("id") or uuid.uuid4().hex
            gesture = {**body, "id": key, "builtin": False}
            state.library["gestures"] = [
                row for row in state.library["gestures"] if row["id"] != key
            ] + [gesture]
            state.library["revision"] += 1
            return envelope(
                {"id": key, "gesture": gesture, "actuation": False},
                FACE_STUDIO_CONTRACT,
            )
        return envelope(state.library, FACE_STUDIO_CONTRACT)
    return None


def _fixture_delete_gesture(state, path, _body):
    """Handle the delete gesture fixture route in dispatch order."""
    if path.startswith("/api/face-studio/gestures/"):
        key = path.split("/")[-1]
        state.library["gestures"] = [
            row for row in state.library["gestures"] if row["id"] != key
        ]
        return envelope({"actuation": False}, FACE_STUDIO_CONTRACT)
    return None


def _fixture_face_frame(state, path, body):
    """Handle the face frame fixture route in dispatch order."""
    if path == "/api/face-studio/frame":
        return state.image(body)
    return None


def _fixture_face_runtime(state, path, body):
    """Handle the face runtime fixture route in dispatch order."""
    if path == "/api/face-studio/runtime":
        if body:
            expected = body.pop("if_revision", None)
            if expected != state.library["settings_revision"]:
                return envelope({"error": "face_settings_conflict"}, status=409)
            state.library["settings"].update(body)
            state.library["settings_revision"] = hashlib.sha256(
                json.dumps(state.library["settings"], sort_keys=True).encode()
            ).hexdigest()
        return envelope(
            {
                "state": {
                    "running": state.runtime["running"],
                    "playing": state.runtime["running"],
                    "sink": "lcd" if state.lcd_on else "file",
                },
                "actuation": False,
                "settings": state.library["settings"],
                "settings_revision": state.library["settings_revision"],
                "descriptors": state.library["descriptors"],
            },
            FACE_CONTRACT,
        )
    return None


def _fixture_face_play(state, path, body):
    """Handle the face play fixture route in dispatch order."""
    if path == "/api/face-studio/runtime/play":
        state.runtime["running"] = True
        state.lcd_on = body.get("sink") == "lcd"
        return envelope({"running": True, "actuation": False}, FACE_CONTRACT)
    return None


def _fixture_face_stop(state, path, _body):
    """Handle the face stop fixture route in dispatch order."""
    if path == "/api/face-studio/runtime/stop":
        state.runtime["running"] = False
        state.lcd_on = False
        return envelope({"running": False, "actuation": False}, FACE_CONTRACT)
    return None


def _fixture_face_event(_state, path, _body):
    """Handle the face event fixture route in dispatch order."""
    if path == "/api/face-studio/runtime/event":
        return envelope({"accepted": True, "actuation": False}, FACE_CONTRACT)
    return None


def _fixture_runtime_frame(state, path, _body):
    """Handle the runtime frame fixture route in dispatch order."""
    if path == "/api/face-studio/runtime/frame":
        return (
            state.image()
            if state.runtime["running"]
            else envelope(
                {"error": "face_not_running"},
                status=404,
            )
        )
    return None


_FIXTURE_HANDLERS = (
    (_fixture_control_state, False),
    (_fixture_control_command, False),
    (_fixture_calibration, False),
    (_fixture_telemetry, False),
    (_fixture_health, False),
    (_fixture_system, False),
    (_fixture_frame_service, False),
    (_fixture_resource, False),
    (_fixture_navigation_image, False),
    (_fixture_camera_image, False),
    (_fixture_catalog, False),
    (_fixture_navigation_trial, True),
    (_fixture_navigation_config, False),
    (_fixture_navigation_goal, True),
    (_fixture_logic_state, False),
    (_fixture_goal, False),
    (_fixture_history, False),
    (_fixture_service_graph, False),
    (_fixture_service_logs, False),
    (_fixture_gestures, False),
    (_fixture_delete_gesture, False),
    (_fixture_face_frame, False),
    (_fixture_face_runtime, False),
    (_fixture_face_play, False),
    (_fixture_face_stop, False),
    (_fixture_face_event, False),
    (_fixture_runtime_frame, False),
)


async def _dispatch_fixture(state, path, request):
    """Dispatch parsed fixture requests in the established protocol order."""
    path = "/" + path
    body = (
        await request.json()
        if request.method == "POST"
        and request.headers.get("content-type", "").startswith("application/json")
        else {}
    )
    state.trace.append({"path": path, "method": request.method, "body": body})
    state.trace = state.trace[-2000:]
    if path == "/__demo__/trace":
        return {
            "items": state.trace,
            "state": state.state,
            "camera_on": state.camera_on,
        }
    if path == "/__demo__/fault":
        state.offline = body.get("offline", False)
        state.stale = body.get("stale", False)
        return {"ok": True}
    if state.offline:
        return envelope({"error": "demo_offline"}, status=503)
    from .demo_conversation import response as conversation_response

    conversation_result = await conversation_response(
        state, path, body, request, envelope
    )
    if conversation_result is not None:
        return conversation_result
    response = compute_response(state, path, body, envelope)
    if response is not None:
        return response
    for handler, asynchronous in _FIXTURE_HANDLERS:
        result = handler(state, path, body)
        if asynchronous:
            result = await result
        if result is not None:
            return result
    return envelope({"error": "unknown_fixture_route"}, status=404)


def create_app(pi: DemoPi | None = None):
    """Build an in-process protocol fixture with no hardware drivers."""
    from contextlib import asynccontextmanager

    state = pi or DemoPi()

    @asynccontextmanager
    async def lifespan(_app):
        """Release the optional fixture navigation loop on application shutdown."""
        yield
        if state.navigation:
            await state.navigation.close()

    app = FastAPI(title="Rider Pi fixture — no hardware", lifespan=lifespan)
    app.state.pi = state

    @app.api_route("/{path:path}", methods=["GET", "HEAD", "POST", "DELETE"])
    async def dispatch(path: str, request: Request):
        """Route requests to the fixture state captured by this application."""
        return await _dispatch_fixture(state, path, request)

    return app
