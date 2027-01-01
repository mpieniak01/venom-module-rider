"""M13 replays archived evidence and never creates spatial pose or control output."""

import hashlib
import json

import pytest

from venom_module_rider.errors import RiderError
from venom_module_rider.mobile_evidence import (
    read_camera_reference,
    read_frame_timeline,
    read_pair_window,
    read_session_evidence,
)
from venom_module_rider.samples_archive import canonical


def archive(tmp_path, value, name="manifest.json"):
    path = tmp_path / name
    path.write_text(json.dumps(value))
    return path


def image(tmp_path, name="image.jpg"):
    path = tmp_path / name
    path.parent.mkdir(exist_ok=True, parents=True)
    payload = b"\xff\xd8fixture-original-image-bytes\xff\xd9"
    path.write_bytes(payload)
    return {
        "file": name,
        "bytes": len(payload),
        "sha256": hashlib.sha256(payload).hexdigest(),
    }


def timeline_row(info, index=0, sequence=1, source_s=0.1, receipt_s=0.2):
    return {
        "index": index,
        "source_sequence": sequence,
        "source_s": source_s,
        "received_s": receipt_s,
        "sha256": info["sha256"],
        # Ignore an exported absolute path, even when it points elsewhere.
        "file": "/remote/original/" + info["file"],
    }


def test_timeline_archive_clock_and_hash_are_distinct(tmp_path):
    info = image(tmp_path)
    rows = [timeline_row(info), timeline_row(info, 1, 3, 0.3, 0.1)]
    path = archive(tmp_path, rows)
    expected_bytes = path.read_bytes()
    report = read_frame_timeline(path, frames_root=tmp_path)
    first, second = report["observations"]
    assert first["evidence_sha256"] == hashlib.sha256(expected_bytes).hexdigest()
    assert first["image_sha256"] == info["sha256"]
    assert first["timestamp_basis"] == "presentation"
    assert first["captured_ms"] == 100
    assert first["received_ms"] == 200
    assert first["capture_clock_id"] == second["capture_clock_id"]
    assert first["capture_clock_id"] != first["receipt_clock_id"]
    assert first["receipt_clock_id"] != second["receipt_clock_id"]
    assert first["local_pose"] is None and not first["odometry_available"]
    assert report["verified_image_count"] == 2
    assert report["issues"]["sequence_gap"] == 1
    assert report["issues"]["receipt_clock_regression"] == 1
    assert read_frame_timeline(path, frames_root=tmp_path) == report
    assert path.read_bytes() == expected_bytes
    metadata_only = read_frame_timeline(path)
    assert metadata_only["verified_image_count"] == 0
    assert "image_sha256" not in metadata_only["observations"][0]
    assert metadata_only["issues"]["image_bytes_unverified"] == 2


@pytest.mark.parametrize(
    "field,value,error",
    [
        ("index", 3, "mobile_timeline_order"),
        ("source_sequence", 1, "mobile_timeline_clock_restart"),
        ("source_s", 0.1, "mobile_timeline_clock_restart"),
        ("received_s", float("nan"), "mobile_evidence_time"),
        ("source_s", True, "mobile_evidence_time"),
        ("source_s", 10**400, "mobile_evidence_time"),
        ("sha256", "bad", "mobile_evidence_hash"),
    ],
)
def test_invalid_timeline_rejected(tmp_path, field, value, error):
    info = image(tmp_path)
    rows = [timeline_row(info), timeline_row(info, 1, 2, 0.2, 0.3)]
    rows[1][field] = value
    with pytest.raises(ValueError, match=error):
        read_frame_timeline(archive(tmp_path, rows), frames_root=tmp_path)


def test_frame_hash_verification_and_unsafe_input(tmp_path):
    info = image(tmp_path)
    rows = [timeline_row(info)]
    path = archive(tmp_path, rows)
    (tmp_path / info["file"]).write_bytes(b"not-original")
    with pytest.raises(ValueError, match="mobile_image_hash_mismatch"):
        read_frame_timeline(path, frames_root=tmp_path)
    link = tmp_path / "link.json"
    link.symlink_to(path)
    with pytest.raises(ValueError, match="mobile_archive_unreadable"):
        read_frame_timeline(link)
    rows[0]["file"] = None
    with pytest.raises(ValueError, match="mobile_image_filename"):
        read_frame_timeline(archive(tmp_path, rows), frames_root=tmp_path)
    with pytest.raises(ValueError, match="mobile_archive_rows"):
        read_frame_timeline(archive(tmp_path, {"invalid": []}))


def native_sample(info):
    return {
        **info,
        "source": "rider/rgb",
        "received_utc": "2026-12-31T10:12:06.356+00:00",
        "frame_metadata": {
            "camera_session": "session-a",
            "sequence": 12,
            "transport_epoch": 1,
            "pipeline_revision": 38,
            "frame_id": "session-a-12",
            "sha256": info["sha256"],
            "contract_version": 1,
            "frame_age_ms": 26.5,
            "captured_monotonic_ns": 331591617000,
            "encoded_width": 320,
            "encoded_height": 240,
            "image_transform": {"rotation": 0, "flip_h": False, "flip_v": False},
        },
    }


def test_reference_native_time_and_receipt_only_fallback(tmp_path):
    info = image(tmp_path)
    row = native_sample(info)
    fallback = {k: v for k, v in row.items() if k != "frame_metadata"}
    path = archive(tmp_path, {"samples": [{"source": "xiaomi/rgb"}, row, fallback]})
    report = read_camera_reference(path)
    first, second = report["observations"]
    assert first["timestamp_basis"] == "capture"
    assert first["captured_ms"] == pytest.approx(331591.617)
    assert first["received_ms"] == 1798711926356
    assert first["capture_clock_id"] != first["receipt_clock_id"]
    assert first["uncertainty_ms"] is None
    assert second["captured_ms"] is None
    assert second["capture_clock_id"] is None
    assert second["timestamp_basis"] == "unknown"
    assert report["issues"]["capture_metadata_missing"] == 1


def test_native_identity_and_utc_validation(tmp_path):
    row = native_sample(image(tmp_path))
    path = archive(tmp_path, {"samples": [row, row]})
    with pytest.raises(ValueError, match="mobile_native_identity"):
        read_camera_reference(path)
    row["frame_metadata"]["sha256"] = "0" * 64
    with pytest.raises(ValueError, match="mobile_native_identity"):
        read_camera_reference(archive(tmp_path, {"samples": [row]}))
    row.pop("frame_metadata")
    row["received_utc"] = "2026-12-31T10:12:06"
    with pytest.raises(ValueError, match="mobile_evidence_time"):
        read_camera_reference(archive(tmp_path, {"samples": [row]}))


def pair_row(info, receipt=101):
    return {
        **info,
        "file": "window_01/" + info["file"],
        "host_receipt_monotonic_ms": receipt,
    }


def test_pair_window_keeps_original_row_file_and_host_receipt(tmp_path):
    root = tmp_path / "window_01"
    info = image(root, "rider/0001.jpg")
    row = pair_row(info)
    stale = {**row, "source_headers": {"x-rider-stale": "true"}}
    report = read_pair_window(archive(root, {"frames": {"rider": [row, stale]}}))
    assert report["issues"]["stale_or_placeholder"] == 1
    assert report["records"][0]["file"] == "window_01/rider/0001.jpg"
    obs = report["observations"][0]
    assert obs["received_ms"] == 101 and obs["image_sha256"] == info["sha256"]
    assert obs["capture_clock_id"] is None and obs["captured_ms"] is None
    assert obs["timestamp_basis"] == "unknown"


def test_pair_window_wrong_file_and_receipt(tmp_path):
    root = tmp_path / "window_01"
    info = image(root)
    row = pair_row(info)
    with pytest.raises(ValueError, match="mobile_receipt_clock_regression"):
        read_pair_window(
            archive(
                root,
                {"frames": {"rider": [row, {**row, "host_receipt_monotonic_ms": 10}]}},
            )
        )
    with pytest.raises(ValueError, match="mobile_image_filename"):
        read_pair_window(
            archive(root, {"frames": {"rider": [{**row, "file": "../other/file"}]}})
        )
    with pytest.raises(RiderError):
        read_pair_window(
            archive(root, {"frames": {"rider": [{**row, "file": "window_01/../file"}]}})
        )
    row["bytes"] += 1
    with pytest.raises(ValueError, match="mobile_image_hash_mismatch"):
        read_pair_window(archive(root, {"frames": {"rider": [row]}}))


def evidence(index, source=1.0, **overrides):
    return {
        "schema_version": 1,
        "record_id": hashlib.sha256(str(index).encode()).hexdigest(),
        "device_id": "rider-fixture",
        "kind": "imu",
        "source_session": "session",
        "source_instance_id": "instance",
        "source_observed_at": source,
        "received_at": 10.0 + index,
        "received_mono": 5.0 + index,
        "quality": {"ready": True},
        **overrides,
    }


def manifest(records=None):
    value = {
        "schema_version": 1,
        "kind": "rider-sample-session",
        "session": {"policy": {}},
        "samples": [],
    }
    if records is not None:
        value["evidence"] = {"schema_version": 1, "records": records, "status": {}}
    return {**value, "dataset_revision": hashlib.sha256(canonical(value)).hexdigest()}


def test_telemetry_archive_never_represents_camera_exposure(tmp_path):
    rows = [
        evidence(0),
        evidence(1, 3.0),
        evidence(2, 0.1, received_mono=1.0),
        evidence(3, None, kind="executor", quality={"ready": False}),
    ]
    report = read_session_evidence(archive(tmp_path, manifest(rows)))
    assert report["verified_image_count"] == 0
    assert report["issues"] == {
        "receipt_clock_regression": 1,
        "telemetry_not_ready": 1,
        "telemetry_source_clock_regression": 1,
        "telemetry_source_gap": 1,
        "telemetry_source_time_missing": 1,
    }
    first, second, third, fourth = report["observations"]
    assert first["evidence_kind"] == "imu" and first["telemetry_available"]
    assert third["source_observed_clock_id"] != second["source_observed_clock_id"]
    assert third["receipt_clock_id"] != second["receipt_clock_id"]
    assert fourth["evidence_kind"] == "executor" and not fourth["telemetry_available"]
    assert fourth.get("source_observed_ms") is None
    assert all(
        row["captured_ms"] is None and row["local_pose"] is None
        for row in report["observations"]
    )


def test_telemetry_manifest_missing_or_tampered(tmp_path):
    path = archive(tmp_path, manifest())
    result = read_session_evidence(path)
    assert result["status"] == "unavailable"
    assert result["issues"]["telemetry_missing"] == 1
    value = manifest([evidence(0)])
    value["dataset_revision"] = "0" * 64
    with pytest.raises(RiderError):
        read_session_evidence(archive(tmp_path, value))


def test_matching_digest_does_not_make_non_image_evidence(tmp_path):
    payload = b"not a JPEG"
    (tmp_path / "frame.jpg").write_bytes(payload)
    row = timeline_row(
        {
            "file": "frame.jpg",
            "sha256": hashlib.sha256(payload).hexdigest(),
        }
    )
    path = archive(tmp_path, [row])
    with pytest.raises(ValueError, match="mobile_image_not_jpeg"):
        read_frame_timeline(path, frames_root=tmp_path)


@pytest.mark.parametrize("kind", ["timeline", "reference", "pair"])
@pytest.mark.parametrize("size", [None, 33])
def test_declared_image_size_must_match(tmp_path, kind, size):
    root = tmp_path / "window_01"
    info = image(root)
    row = {**info, "bytes": size}
    with pytest.raises(
        ValueError, match="mobile_(evidence_sequence|image_hash_mismatch)"
    ):
        if kind == "timeline":
            path = archive(root, [{**timeline_row(info), "bytes": size}])
            read_frame_timeline(path, frames_root=root)
        elif kind == "reference":
            read_camera_reference(archive(root, {"samples": [native_sample(row)]}))
        else:
            read_pair_window(archive(root, {"frames": {"rider": [pair_row(row)]}}))


def test_timeline_accepts_matching_declared_size(tmp_path):
    info = image(tmp_path)
    row = {**timeline_row(info), "bytes": info["bytes"]}
    report = read_frame_timeline(archive(tmp_path, [row]), frames_root=tmp_path)
    assert report["verified_image_count"] == 1
