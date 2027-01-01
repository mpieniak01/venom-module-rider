"""Read archived Rider camera and telemetry evidence for the spatial reader.

No device connection or map placement is performed here. Capture, presentation,
host receipt and telemetry clocks are intentionally distinct.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any

from .evidence_store import validate_extension
from .navigation_archive import _read_regular_file
from .samples_archive import MAX_MANIFEST_BYTES, SampleArchive
from .stream_contract import SourceDescription

MAX_FRAMES = 10_000
MAX_IMAGE_BYTES = 16 * 1024**2
_MISSING_SIZE = object()


def _read_archive(path: Path) -> tuple[Any, str]:
    raw = _read_regular_file(
        Path(path), MAX_MANIFEST_BYTES, "mobile_archive_unreadable"
    )
    return json.loads(raw), hashlib.sha256(raw).hexdigest()


def _rows(value: Any) -> list[dict[str, Any]]:
    if (
        not isinstance(value, list)
        or len(value) > MAX_FRAMES
        or not all(isinstance(row, dict) for row in value)
    ):
        raise ValueError("mobile_archive_rows")
    return value


def _sha(value: Any) -> str:
    if not isinstance(value, str) or re.fullmatch(r"[a-f0-9]{64}", value) is None:
        raise ValueError("mobile_evidence_hash")
    return value


def _number(value: Any, *, scale: float = 1.0) -> float:
    if type(value) not in (int, float):
        raise ValueError("mobile_evidence_time")
    try:
        result = value * scale
    except OverflowError as exc:
        raise ValueError("mobile_evidence_time") from exc
    if not 0 <= result <= 2**53 - 1:
        raise ValueError("mobile_evidence_time")
    return result


def _optional_ms(value: Any, *, scale: float = 1.0) -> float | None:
    return None if value is None else _number(value, scale=scale)


def _utc_ms(value: Any) -> float:
    if not isinstance(value, str):
        raise ValueError("mobile_evidence_time")
    date = datetime.fromisoformat(value)
    if date.tzinfo is None:
        raise ValueError("mobile_evidence_time")
    return _number(date.timestamp(), scale=1000)


def _sequence(value: Any) -> int:
    if type(value) is not int or not 0 <= value <= 2**53 - 1:
        raise ValueError("mobile_evidence_sequence")
    return value


def _clock(scope: str, *parts: Any) -> str:
    identity = hashlib.sha256(
        json.dumps(parts, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()
    return f"rider-{scope}-{identity}"


def _verified_image(
    root: Path, filename: str, sha: str, size: Any = _MISSING_SIZE
) -> str:
    path: Path = SampleArchive.safe_file(root, filename)
    data = _read_regular_file(path, MAX_IMAGE_BYTES, "mobile_image_unreadable")
    if (size is not _MISSING_SIZE and _sequence(size) != len(data)) or hashlib.sha256(
        data
    ).hexdigest() != sha:
        raise ValueError("mobile_image_hash_mismatch")
    if not data.startswith(b"\xff\xd8") or not data.endswith(b"\xff\xd9"):
        raise ValueError("mobile_image_not_jpeg")
    return sha


def _observation(digest: str, reference: str, **fields: Any) -> dict[str, Any]:
    return {
        "source_id": "rider",
        "evidence_sha256": digest,
        "record_ref": reference,
        "evidence_kind": "camera",
        "capture_clock_id": None,
        "captured_ms": None,
        "timestamp_basis": "unknown",
        "uncertainty_ms": None,
        "received_ms": None,
        "receipt_clock_id": None,
        "telemetry_available": False,
        "odometry_available": False,
        "local_pose": None,
        **fields,
    }


def _report(
    kind: str,
    digest: str,
    observations: list[dict[str, Any]],
    records: list[dict[str, Any]],
    issues: Counter[str],
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "source_id": "rider",
        "archive_kind": kind,
        "archive_sha256": digest,
        "status": "partial" if observations else "unavailable",
        "observation_count": len(observations),
        "verified_image_count": sum("image_sha256" in row for row in observations),
        "issues": dict(sorted(issues.items())),
        "observations": observations,
        "records": records,
    }


def read_frame_timeline(
    path: Path, *, frames_root: Path | None = None
) -> dict[str, Any]:
    """Replay original ordered video metadata, optionally verifying local frames.

    ``source_s`` is a relative recording time, without an exposure-clock proof.
    Never follow the absolute file locations carried by an exported timeline.
    """
    value, digest = _read_archive(path)
    observations: list[dict[str, Any]] = []
    records: list[dict[str, Any]] = []
    issues: Counter[str] = Counter()
    source_clock = _clock("timeline-source", digest)
    receipt_clock = _clock("timeline-receipt", digest)
    previous: tuple[int, float, float] | None = None
    for index, row in enumerate(_rows(value)):
        if _sequence(row.get("index")) != index:
            raise ValueError("mobile_timeline_order")
        sequence = _sequence(row.get("source_sequence"))
        source_ms = _number(row.get("source_s"), scale=1000)
        received_ms = _number(row.get("received_s"), scale=1000)
        reference = f"frame-{index}-{sequence}"
        sha = _sha(row.get("sha256"))
        if previous is not None:
            last_sequence, last_source, last_receipt = previous
            if sequence <= last_sequence or source_ms <= last_source:
                # The archive has no trustworthy reset identity. Refuse to
                # represent such a timeline as one monotonic clock domain.
                raise ValueError("mobile_timeline_clock_restart")
            if sequence != last_sequence + 1:
                issues["sequence_gap"] += 1
            if received_ms < last_receipt:
                issues["receipt_clock_regression"] += 1
                receipt_clock = _clock("timeline-receipt", digest, index)
        previous = sequence, source_ms, received_ms
        image = {}
        if frames_root is not None:
            filename = row.get("file")
            if not isinstance(filename, str):
                raise ValueError("mobile_image_filename")
            image["image_sha256"] = _verified_image(
                Path(frames_root),
                PurePosixPath(filename).name,
                sha,
                row.get("bytes", _MISSING_SIZE),
            )
        else:
            issues["image_bytes_unverified"] += 1
        observations.append(
            _observation(
                digest,
                reference,
                capture_clock_id=source_clock,
                captured_ms=source_ms,
                timestamp_basis="presentation",
                received_ms=received_ms,
                receipt_clock_id=receipt_clock,
                **image,
            )
        )
        records.append(
            {
                "record_ref": reference,
                "sequence": sequence,
                "declared_image_sha256": sha,
            }
        )
    issues["telemetry_missing"] = len(observations)
    return _report("frame_timeline", digest, observations, records, issues)


def read_camera_reference(path: Path) -> dict[str, Any]:
    """Verify native camera metadata and bytes from a camera-reference manifest."""
    value, digest = _read_archive(path)
    if not isinstance(value, dict):
        raise ValueError("mobile_archive_rows")
    observations: list[dict[str, Any]] = []
    records: list[dict[str, Any]] = []
    issues: Counter[str] = Counter()
    last_source: dict[str, tuple[int, int]] = {}
    for index, row in enumerate(_rows(value.get("samples"))):
        if row.get("source") != "rider/rgb":
            continue
        sha = _sha(row.get("sha256"))
        image = _verified_image(Path(path).parent, row["file"], sha, row["bytes"])
        reference = f"sample-{index}"
        fields: dict[str, Any] = {}
        metadata = row.get("frame_metadata")
        if metadata is not None:
            # Host-observed age is commentary on the original Pi metadata.
            if not isinstance(metadata, dict):
                raise ValueError("mobile_native_identity")
            source = SourceDescription.model_validate(
                {key: metadata.get(key) for key in SourceDescription.model_fields}
            )
            clock = _clock(
                "pi-monotonic", source.camera_session, source.transport_epoch
            )
            previous = last_source.get(clock)
            if source.sha256 != sha or (
                previous is not None
                and (
                    source.sequence <= previous[0]
                    or source.captured_monotonic_ns <= previous[1]
                )
            ):
                raise ValueError("mobile_native_identity")
            last_source[clock] = (source.sequence, source.captured_monotonic_ns)
            fields = {
                "capture_clock_id": clock,
                "captured_ms": _number(source.captured_monotonic_ns, scale=1e-6),
                "timestamp_basis": "capture",
            }
        else:
            issues["capture_metadata_missing"] += 1
        observations.append(
            _observation(
                digest,
                reference,
                image_sha256=image,
                received_ms=_utc_ms(row["received_utc"]),
                receipt_clock_id=_clock("host-wall", digest),
                **fields,
            )
        )
        records.append({"record_ref": reference, "declared_image_sha256": sha})
    issues["telemetry_missing"] = len(observations)
    return _report("camera_reference", digest, observations, records, issues)


def read_pair_window(path: Path) -> dict[str, Any]:
    """Read Rider frames from a paired capture window using host receipt only."""
    value, digest = _read_archive(path)
    if not isinstance(value, dict) or not isinstance(value.get("frames"), dict):
        raise ValueError("mobile_archive_rows")
    observations: list[dict[str, Any]] = []
    records: list[dict[str, Any]] = []
    issues: Counter[str] = Counter()
    root = Path(path).parent
    last_receipt: float | None = None
    for index, row in enumerate(_rows(value["frames"].get("rider"))):
        filename = row.get("file")
        if not isinstance(filename, str) or not filename.startswith(root.name + "/"):
            raise ValueError("mobile_image_filename")
        local = filename.removeprefix(root.name + "/")
        sha = _sha(row.get("sha256"))
        image = _verified_image(root, local, sha, row["bytes"])
        reference = f"frame-{index}"
        headers = row.get("source_headers") or {}
        if not isinstance(headers, dict):
            raise ValueError("mobile_frame_headers")
        if any(
            headers.get(key, "false") != "false"
            for key in ("x-rider-stale", "x-rider-placeholder")
        ):
            issues["stale_or_placeholder"] += 1
            continue
        receipt = _number(row.get("host_receipt_monotonic_ms"))
        if last_receipt is not None and receipt < last_receipt:
            raise ValueError("mobile_receipt_clock_regression")
        last_receipt = receipt
        observations.append(
            _observation(
                digest,
                reference,
                image_sha256=image,
                received_ms=receipt,
                receipt_clock_id=_clock("window-host-monotonic", digest),
            )
        )
        records.append(
            {"record_ref": reference, "file": filename, "declared_image_sha256": sha}
        )
    issues["capture_exposure_unverified"] = len(observations)
    issues["telemetry_missing"] = len(observations)
    return _report("pair_window", digest, observations, records, issues)


def read_session_evidence(path: Path) -> dict[str, Any]:
    """Replay an existing sample-session manifest's telemetry, never commands.

    Sensor observations retain their source observation time separately. An IMU
    sample cannot attest to a camera's exposure, odometry or physical motion.
    """
    value, digest = _read_archive(path)
    SampleArchive._validate_manifest(value)
    observations: list[dict[str, Any]] = []
    records: list[dict[str, Any]] = []
    issues: Counter[str] = Counter()
    evidence = value.get("evidence")
    if evidence is None:
        issues["telemetry_missing"] += 1
        return _report("sample_session", digest, observations, records, issues)
    receipt_clock = _clock("session-host-monotonic", digest)
    previous_receipt: float | None = None
    source_times: dict[str, tuple[float, str]] = {}
    for row in validate_extension(evidence):
        if row["kind"] not in ("imu", "executor"):
            issues["non_sensor_record_skipped"] += 1
            continue
        reference = f"{row['kind']}-{_sha(row['record_id'])}"
        quality = row["quality"]
        available = quality.get("ready") is True and not any(
            quality.get(flag) is True for flag in ("stale", "offline", "simulated")
        )
        if not available:
            issues["telemetry_not_ready"] += 1
        source_ms = _optional_ms(row["source_observed_at"], scale=1000)
        source_fields: dict[str, Any] = {}
        if source_ms is None:
            issues["telemetry_source_time_missing"] += 1
        else:
            scope = _clock(
                "telemetry-source",
                digest,
                row["device_id"],
                row["kind"],
                row["source_session"],
                row["source_instance_id"],
            )
            previous = source_times.get(scope)
            clock = previous[1] if previous is not None else scope
            if previous is not None and source_ms < previous[0]:
                issues["telemetry_source_clock_regression"] += 1
                clock = _clock("telemetry-source", scope, reference)
            elif previous is not None and source_ms - previous[0] > 1000:
                issues["telemetry_source_gap"] += 1
            source_times[scope] = (source_ms, clock)
            source_fields = {
                "source_observed_ms": source_ms,
                "source_observed_clock_id": clock,
            }
        receipt = _number(row["received_mono"], scale=1000)
        if previous_receipt is not None and receipt < previous_receipt:
            issues["receipt_clock_regression"] += 1
            receipt_clock = _clock("session-host-monotonic", digest, reference)
        previous_receipt = receipt
        observations.append(
            _observation(
                digest,
                reference,
                evidence_kind=row["kind"],
                telemetry_available=available,
                received_ms=receipt,
                receipt_clock_id=receipt_clock,
                **source_fields,
            )
        )
        records.append(
            {
                "record_ref": reference,
                "source_observed_ms": source_ms,
                "source_clock_domain": row["source_clock_domain"],
                "source_clock_id": source_fields.get("source_observed_clock_id"),
                "received_wall_ms": _number(row["received_at"], scale=1000),
            }
        )
    return _report("sample_session", digest, observations, records, issues)
