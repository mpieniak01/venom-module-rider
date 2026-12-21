"""Only manual commands and explicitly enumerated Pi operations."""

from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictFloat,
    StrictInt,
    field_validator,
    model_validator,
)

from ..motion_contract import AnalogHold


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class ConnectionRefresh(StrictModel):
    pass


class Selection(StrictModel):
    device_id: str | None


class Command(StrictModel):
    action: Literal[
        "arm",
        "disarm",
        "stop",
        "clear_estop",
        "move",
        "height",
        "balance",
        "navigation_pause",
        "navigation_resume",
    ]
    panel_id: (
        Annotated[str, Field(strict=True, min_length=1, max_length=128)] | None
    ) = None
    session: str | None = None
    request_id: str | None = None
    source: Literal["manual"] = "manual"
    execution_context: Literal["panel"] = "panel"
    generation: str | None = None
    seq: StrictInt | None = None
    ts: float | None = None
    ttl_ms: StrictInt | None = None
    settings_revision: StrictInt | None = None
    operator_consent: StrictBool | None = None
    operator_plan: str | None = None
    owner: Literal["manual", "navigation"] | None = None
    arming_mode: Literal["operator", "timed"] | None = None
    lease_s: float | None = None
    direction: Literal["forward", "backward", "left", "right"] | None = None
    analog: AnalogHold | None = None
    turn_mode: Literal["in_place"] | None = None
    mode: Literal["pulse", "hold", "release"] | None = None
    device_settings: StrictBool | None = None
    intervene: StrictBool | None = None
    operator_intervention_version: Annotated[StrictInt, Field(ge=1, le=1)] | None = None
    supersedes_operation_id: (
        Annotated[str, Field(strict=True, min_length=1, max_length=128)] | None
    ) = None
    supersedes_navigation_operation_id: (
        Annotated[str, Field(strict=True, min_length=1, max_length=128)] | None
    ) = None
    height: StrictInt | None = None
    enabled: StrictBool | None = None

    @field_validator(
        "panel_id", "supersedes_operation_id", "supersedes_navigation_operation_id"
    )
    @classmethod
    def nonblank_panel(cls, value):
        if value is not None and not value.strip():
            raise ValueError("invalid_panel_id")
        return value

    @model_validator(mode="before")
    @classmethod
    def stop_ignores_turn_metadata(cls, value):
        """Stopping does not depend on inherited motion-only metadata."""
        if isinstance(value, dict) and value.get("action") in {"stop", "disarm"}:
            return {
                key: item
                for key, item in value.items()
                if key not in {"turn_mode", "analog"}
            }
        return value

    def _validate_analog(self):
        if "analog" not in self.model_fields_set:
            return
        if not (
            self.analog is not None
            and self.action == "move"
            and self.mode == "hold"
            and self.device_settings is True
            and self.panel_id
            and self.intervene is None
            and self.operator_intervention_version is None
            and self.operator_consent is None
            and (self.direction, self.turn_mode) == self.analog.maneuver()
        ):
            raise ValueError("invalid_analog_hold")

    def _validate_supersession_fields(self):
        """Reject incompatible turn and supersession metadata before consent checks."""
        if self.turn_mode is not None and not (
            self.action == "move"
            and self.device_settings is True
            and self.direction in {"left", "right"}
        ):
            raise ValueError("invalid_turn_mode")
        if self.supersedes_operation_id is not None and not (
            self.action == "navigation_pause"
            or (
                self.action == "move"
                or self.action in {"height", "balance"}
                and self.operator_intervention_version == 1
            )
            and self.intervene is True
        ):
            raise ValueError("operator_supersession_scope")
        if self.supersedes_navigation_operation_id is not None and not (
            self.operator_intervention_version == 1 and self.mode == "release"
        ):
            raise ValueError("operator_intervention_cancel_scope")

    def _intervention_shape(self):
        """Validate action-specific fields separately from common identity."""
        if self.action == "move":
            return self.direction is not None and self.mode in {
                "pulse",
                "hold",
                "release",
            }
        if self.action == "height":
            return (
                self.height is not None
                and self.direction is None
                and self.mode is None
                and self.turn_mode is None
                and self.enabled is None
            )
        if self.action == "balance":
            return (
                self.enabled is not None
                and self.height is None
                and self.direction is None
                and self.mode is None
                and self.turn_mode is None
            )
        return False

    def _validate_intervention_fields(self):
        """Require panel, request and action fields for versioned takeovers."""
        if not (
            self.action in {"move", "height", "balance"}
            and self.intervene is True
            and self.panel_id is not None
            and self.request_id is not None
            and 1 <= len(self.request_id.strip()) <= 128
            and self.device_settings is True
            and self._intervention_shape()
        ):
            raise ValueError("operator_intervention_scope")

    def _validate_intervention_consent(self):
        """Distinguish cancellation metadata from manual consent."""
        if self.mode == "release":
            if (
                self.supersedes_operation_id is None
                or self.operator_consent is not None
            ):
                raise ValueError("operator_intervention_cancel_scope")
        elif not (
            self.operator_consent is True
            and self.owner == "manual"
            and self.arming_mode == "operator"
            and self.operator_plan is not None
            and 1 <= len(self.operator_plan.strip()) <= 512
            and self.lease_s is None
        ):
            raise ValueError("operator_intervention_consent_required")

    @model_validator(mode="after")
    def supersession_scope(self):
        """Validate maneuver and takeover fields in their original rejection order."""
        self._validate_analog()
        self._validate_supersession_fields()
        if self.operator_intervention_version is not None:
            self._validate_intervention_fields()
            self._validate_intervention_consent()
        return self


class SettingsPatch(StrictModel):
    revision: StrictInt
    values: dict
    directions: dict | None = None
    profile: dict | None = None


class ResourceAction(StrictModel):
    action: Literal["on", "off", "blink", "auto", "stop", "release"]
    pids: list[StrictInt] | None = None
    units: list[str] | None = None
    if_generation: StrictInt | None = None


class GoalAction(StrictModel):
    enabled: StrictBool
    options: dict = {}
    request_id: str | None = None
    source: Literal["manual", "follow_me", "navigation"] | None = None
    execution_context: Literal["panel"] | None = None
    generation: str | None = None
    seq: StrictInt | None = None
    ts: float | None = None
    ttl_ms: StrictInt | None = None
    settings_revision: StrictInt | None = None


class NavigationTrialRequest(StrictModel):
    panel_id: (
        Annotated[str, Field(strict=True, min_length=1, max_length=128)] | None
    ) = None
    operator_control_version: Annotated[StrictInt, Field(ge=1, le=1)] | None = None

    @model_validator(mode="after")
    def operator_panel(self):
        if self.operator_control_version is not None and (
            self.panel_id is None or not self.panel_id.strip()
        ):
            raise ValueError("operator_panel_required")
        return self

    request_id: Annotated[str, Field(strict=True, min_length=1, max_length=128)]
    generation: Annotated[str, Field(strict=True, min_length=1, max_length=128)]
    ts: Annotated[StrictFloat, Field(ge=0)]
    ttl_ms: Annotated[StrictInt, Field(ge=1, le=500)]
    config_revision: Annotated[StrictInt, Field(ge=0)]
    settings_revision: Annotated[StrictInt, Field(ge=0)]
    operator_consent: StrictBool
    operator_plan: Annotated[str, Field(strict=True, min_length=1, max_length=512)]
    source: Literal["manual"]
    execution_context: Literal["panel"]

    @field_validator("operator_consent")
    @classmethod
    def explicit_consent(cls, value):
        if value is not True:
            raise ValueError("explicit operator consent required")
        return value

    @field_validator("operator_plan")
    @classmethod
    def specific_plan(cls, value):
        if not value.strip():
            raise ValueError("specific operator plan required")
        return value


class NavigationReconRequest(StrictModel):
    version: Annotated[StrictInt, Field(ge=1, le=1)]
    duration_s: Annotated[StrictInt, Field(ge=15, le=120)]


class NavigationJourneyRequest(NavigationTrialRequest):
    """Separate opt-in; the legacy ten-second trial keeps its contract."""

    journey_version: Annotated[StrictInt, Field(ge=1, le=1)]
    operator_control_version: Annotated[StrictInt, Field(ge=1, le=1)]
    panel_id: Annotated[str, Field(strict=True, min_length=1, max_length=128)]
    recon: NavigationReconRequest | None = None

    @field_validator("recon")
    @classmethod
    def explicit_recon(
        cls, value: NavigationReconRequest | None
    ) -> NavigationReconRequest:
        if value is None:
            raise ValueError("omit recon for a regular journey")
        return value
