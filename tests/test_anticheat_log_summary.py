"""DEBUG payload formatting for the service bus message log.

Periodic anticheat samples are replaced by a compact summary, other payloads keep their full
JSON until they exceed ``DEBUG_JSON_LIMIT`` and are then truncated with a length marker.
"""
from __future__ import annotations

import json
from pathlib import Path

from services.servicebus import service as service_module
from services.servicebus.service import DEBUG_JSON_LIMIT, debug_payload

SERVICE_SOURCE = Path(service_module.__file__).read_text(encoding="utf-8")


def _ammo_item(name: str, uid: int, entries: int = 20) -> dict:
    return {
        "name": name,
        "uid": uid,
        "in_air": 1,
        "list": [
            {"typeName": f"weapons.missiles.WEAPON_{index:02d}", "category": 4, "count": index}
            for index in range(entries)
        ],
    }


def _big_samples() -> dict:
    return {
        "command": "acSamples",
        "t": 12.5,
        "hz": 5,
        "rows": [["Pilot1", "FA-18C_hornet", 0.8, 1.0, 1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 11, 1, 0]] * 10,
        "ammo": [_ammo_item("Pilot1", 11), _ammo_item("Pilot2", 12)],
        "limits": {"FA-18C_hornet": {"speedMax": 600.0}},
        "life0": {"FA-18C_hornet": 100.0, "Su-27": 120.0},
    }


def test_ammo_sample_payload_is_bigger_than_the_debug_limit():
    assert len(json.dumps(_big_samples())) > DEBUG_JSON_LIMIT


def test_long_ac_samples_is_logged_as_a_compact_summary():
    text = debug_payload(_big_samples())
    assert len(text) <= DEBUG_JSON_LIMIT
    assert text.startswith("acSamples ")
    assert "t=12.5" in text
    assert "rows=10" in text
    assert "ammo=2" in text
    assert "ammo_entries=40" in text
    assert "limits=1" in text
    assert "life0=2" in text
    assert "WEAPON_" not in text
    assert "FA-18C_hornet" not in text


def test_small_ac_samples_is_summarised_without_the_optional_keys():
    data = {"command": "acSamples", "t": 3.0, "rows": [[1], [2]]}
    text = debug_payload(data)
    assert text == "acSamples t=3.0 rows=2"


def test_short_message_keeps_its_full_json():
    data = {"command": "registerDCSServer", "server_name": "Open Conflict Server 1", "status": "RUNNING"}
    assert debug_payload(data) == json.dumps(data)


def test_long_message_that_is_not_ac_samples_is_truncated_with_its_length():
    data = {"command": "acExemptions", "immortal_units": [f"unit-{index:03d}" for index in range(200)]}
    full = json.dumps(data)
    assert len(full) > DEBUG_JSON_LIMIT
    text = debug_payload(data)
    assert text == f"{full[:DEBUG_JSON_LIMIT]} (… {len(full)} chars)"
    assert len(text) > DEBUG_JSON_LIMIT


def test_message_at_the_limit_is_not_marked_as_truncated():
    base = {"command": "sample", "value": ""}
    overhead = len(json.dumps(base))
    data = {"command": "sample", "value": "x" * (DEBUG_JSON_LIMIT - overhead)}
    full = json.dumps(data)
    assert len(full) == DEBUG_JSON_LIMIT
    assert debug_payload(data) == full


def test_host_log_lines_format_through_the_debug_payload_helper():
    host_lines = [line for line in SERVICE_SOURCE.splitlines() if "->HOST: " in line]
    assert len(host_lines) == 2
    assert all("debug_payload(" in line for line in host_lines)
    assert all("json.dumps" not in line for line in host_lines)
