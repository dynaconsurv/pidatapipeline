"""
End-to-end tests for Octave PI Tag List (PITagList) endpoint:
- Header-based detection (Role, Unit, Eventtime) + nested Tag.*_Value / Tag.*_UOM parsing
- Auto-conversion of Endpoint=Octave (Test/Prod) -> j5dev_taglist / j5_taglist
- Single grouped HTTP POST payload matching Octave PITagList schema with UOM
- Preservation of existing Octave (j5/j5dev) single-record behavior when headers/Tag dict are absent
"""
import json
from unittest.mock import patch, MagicMock

from app.main import app
from app.delivery_handler import parse_pi_notification_payload, process_incoming_delivery, dispatch_delivery_to_oracle
from app.j5_client import J5Client, format_octave_event_time
from app.storage import delete_received_delivery
from app.config import load_mappings, save_mappings


def test_format_octave_event_time():
    # UTC timestamp -> UTC+8 (+08:00)
    assert format_octave_event_time("2026-12-06T23:00:00Z") == "2026-12-07T07:00:00+08:00"
    # Already +08:00
    assert format_octave_event_time("2026-12-07T07:00:00+08:00") == "2026-12-07T07:00:00+08:00"
    # Locale AM/PM from PI AF
    assert format_octave_event_time("12/7/2026 7:00:00 AM") == "2026-12-07T07:00:00+08:00"


def test_parse_pi_octave_taglist_payload_test_env():
    raw_payload = {
        "Environment": "Test",
        "Endpoint": "Octave",
        "Tag": {
            "FBP_Value": 85.6,
            "FBP_UOM": "degC",
            "IBP_Value": 12.4,
            "IBP_UOM": "degC",
            "SG @ 15DegC_Value": 0.785,
            "SG @ 15DegC_UOM": "kg/L",
            "HVO Flash Point_Value": 62.5,
            "HVO Flash Point_UOM": "degC",
        }
    }
    headers = {
        "X-API-Key": "pi_sec_a7f92e48c12b45",
        "Role": "APTL",
        "Unit": "800 - Renewable Fuel Production (RFP)",
        "Eventtime": "2026-12-07T07:00:00+08:00",
    }

    notif_name, event_type, target_path, attrs = parse_pi_notification_payload(raw_payload, headers=headers)
    assert "800 - Renewable Fuel Production (RFP)" in notif_name
    assert "APTL" in notif_name
    assert len(attrs) == 4
    assert attrs[0]["name"] == "FBP"
    assert attrs[0]["value"] == 85.6
    assert attrs[0]["uom"] == "degC"
    assert attrs[0]["target_flags"] == ["j5dev_taglist"]
    assert attrs[0]["j5dev_taglist"] is True
    assert attrs[0]["j5dev"] is False
    assert attrs[2]["name"] == "SG @ 15DegC"
    assert attrs[2]["uom"] == "kg/L"


def test_parse_pi_octave_taglist_payload_prod_env():
    raw_payload = {
        "Environment": "Prod",
        "Endpoint": "Octave",
        "Tag": {
            "F7201A.TI001_Value": 85.6,
            "F7201A.TI001_UOM": "degC",
            "F7201A.PI002_Value": 12.4,
            "F7201A.PI002_UOM": "barg",
        }
    }
    headers = {
        "Role": "APTL",
        "Unit": "800 - Renewable Fuel Production (RFP)",
        "Eventtime": "2026-12-06T23:00:00Z",
    }
    _, _, _, attrs = parse_pi_notification_payload(raw_payload, headers=headers)
    assert len(attrs) == 2
    assert attrs[0]["target_flags"] == ["j5_taglist"]
    assert attrs[0]["j5_taglist"] is True


def test_end_to_end_delivery_and_single_grouped_post():
    orig_mappings = load_mappings()
    captured_posts = []

    def fake_post(url, data=None, headers=None, auth=None, timeout=None):
        captured_posts.append({
            "url": url,
            "body": json.loads(data) if isinstance(data, str) else data,
            "headers": headers,
        })
        resp = MagicMock()
        resp.status_code = 200
        resp.headers = {"content-type": "application/json"}
        resp.text = '{"status":"accepted"}'
        resp.json.return_value = {"status": "accepted"}
        return resp

    delivery_id = None
    try:
        with patch("app.j5_client.requests.post", side_effect=fake_post):
            res_json = process_incoming_delivery(
                raw_payload={
                    "Environment": "Test",
                    "Endpoint": "Octave",
                    "Tag": {
                        "F7201A.TI001_Value": 85.6,
                        "F7201A.TI001_UOM": "degC",
                        "F7201A.PI002_Value": 12.4,
                        "F7201A.PI002_UOM": "barg",
                        "F7201A.FI003_Value": 150.8,
                        "F7201A.FI003_UOM": "t/h",
                        "K8303A.LI001_Value": 72.3,
                        "K8303A.LI001_UOM": "%",
                    },
                },
                client_ip="10.60.2.20",
                headers={
                    "Role": "APTL",
                    "Unit": "800 - Renewable Fuel Production (RFP)",
                    "Eventtime": "2026-12-07T07:00:00+08:00",
                },
            )
            delivery_id = res_json["delivery_id"]
            assert res_json["attribute_count"] == 4
            assert res_json["oracle_status"] == "DISPATCHED"

            # Must send EXACTLY ONE grouped POST to Octave Dev TagList!
            assert len(captured_posts) == 1, f"Expected 1 grouped POST, got {len(captured_posts)}"
            sent = captured_posts[0]["body"]
            assert sent == {
                "EventTime": "2026-12-07T07:00:00+08:00",
                "Category": "PITagList",
                "Area": "800 - Renewable Fuel Production (RFP)",
                "Role": "APTL",
                "TagList": [
                    {"TagName": "F7201A.TI001", "Value": 85.6, "UOM": "degC"},
                    {"TagName": "F7201A.PI002", "Value": 12.4, "UOM": "barg"},
                    {"TagName": "F7201A.FI003", "Value": 150.8, "UOM": "t/h"},
                    {"TagName": "K8303A.LI001", "Value": 72.3, "UOM": "%"},
                ],
            }
            # Verify Basic Auth and X-Tenant-Id headers are preserved
            assert "Authorization" in captured_posts[0]["headers"]
            assert captured_posts[0]["headers"]["Authorization"].startswith("Basic ")
            assert "X-Tenant-Id" in captured_posts[0]["headers"]

            # Verify manual retry / re-dispatch also preserves Role, Area, EventTime!
            captured_posts.clear()
            retry_res = dispatch_delivery_to_oracle(delivery_id, is_retry=True, retry_count=1)
            assert retry_res["status"] == "DISPATCHED"
            assert len(captured_posts) == 1
            assert captured_posts[0]["body"]["Area"] == "800 - Renewable Fuel Production (RFP)"
            assert captured_posts[0]["body"]["Role"] == "APTL"
            assert captured_posts[0]["body"]["EventTime"] == "2026-12-07T07:00:00+08:00"
            assert len(captured_posts[0]["body"]["TagList"]) == 4
    finally:
        if delivery_id:
            delete_received_delivery(delivery_id)
        save_mappings(orig_mappings)


def test_existing_octave_single_record_unchanged():
    raw_payload = {
        "Environment": "Test",
        "Endpoint": "Octave",
        "Tagname": "TEST_TAG_SINGLE",
        "Value": 42.5,
        "UOM": "bar"
    }
    _, _, _, attrs = parse_pi_notification_payload(raw_payload, headers={})
    assert len(attrs) == 1
    assert attrs[0]["target_flags"] == ["j5dev"]
    assert attrs[0]["j5dev"] is True
    assert "j5dev_taglist" not in attrs[0]["target_flags"]


def test_real_pi_taglist_dict_and_enviroment_typo():
    """Verify exact payload from client PI AF run: nested dict under 'TagList' + 'Enviroment' typo."""
    orig_mappings = load_mappings()
    captured_posts = []

    def fake_post(url, data=None, headers=None, auth=None, timeout=None):
        captured_posts.append(json.loads(data) if isinstance(data, str) else data)
        resp = MagicMock()
        resp.status_code = 200
        resp.headers = {"content-type": "application/json"}
        resp.text = '{"status":"SUCCESS"}'
        resp.json.return_value = {"status": "SUCCESS"}
        return resp

    delivery_id = None
    try:
        with patch("app.j5_client.requests.post", side_effect=fake_post):
            res_json = process_incoming_delivery(
                raw_payload={
                    "Enviroment": "Test",
                    "Endpoint": "Octave",
                    "TagList": {
                        "FBP_Value": 0.0,
                        "FBP_UOM": "°C",
                        "IBP_Value": 0.0,
                        "IBP_UOM": "°C",
                        "SG @ 15DegC_Value": 0.0,
                        "SG @ 15DegC_UOM": "°C",
                        "HPU Flaring MV Opening_Value": 0.0,
                        "HPU Flaring MV Opening_UOM": "%",
                        "RFP LP Flare_Value": 0.0,
                        "RFP LP Flare_UOM": "MPa",
                        "RFP Normal Flare_Value": 0.0,
                        "RFP Normal Flare_UOM": "MPa",
                    },
                },
                client_ip="10.60.2.20",
                headers={
                    "Role": "PTL",
                    "Unit": "Unit 800",
                    "Eventtime": "1/1/1970 12:00:00 am",
                },
            )
            delivery_id = res_json["delivery_id"]
            assert res_json["attribute_count"] == 6
            assert res_json["oracle_status"] == "DISPATCHED"
            assert len(captured_posts) == 1
            sent = captured_posts[0]
            assert sent == {
                "EventTime": "1970-01-01T00:00:00+08:00",
                "Category": "PITagList",
                "Area": "Unit 800",
                "Role": "PTL",
                "TagList": [
                    {"TagName": "FBP", "Value": 0.0, "UOM": "°C"},
                    {"TagName": "IBP", "Value": 0.0, "UOM": "°C"},
                    {"TagName": "SG @ 15DegC", "Value": 0.0, "UOM": "°C"},
                    {"TagName": "HPU Flaring MV Opening", "Value": 0.0, "UOM": "%"},
                    {"TagName": "RFP LP Flare", "Value": 0.0, "UOM": "MPa"},
                    {"TagName": "RFP Normal Flare", "Value": 0.0, "UOM": "MPa"},
                ],
            }
    finally:
        if delivery_id:
            delete_received_delivery(delivery_id)
        save_mappings(orig_mappings)
