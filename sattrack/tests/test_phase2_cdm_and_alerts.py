"""Phase 2 unit tests: CCSDS CDM KVN/XML parsing, alert evaluation & SSRF webhook guard."""
from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from api.routes_phase2 import (
    evaluate_conjunction_alert,
    parse_cdm_payload,
    validate_webhook_url,
)

SAMPLE_KVN = """
CCSDS_CDM_VERS = 1.0
MESSAGE_ID = CDM-TEST-001
TCA = 2026-12-22T14:32:18.400Z
MISS_DISTANCE = 1420.5 [m]
RELATIVE_SPEED = 42.8 [m/s]
COLLISION_PROBABILITY = 1.85E-04
RELATIVE_POSITION_R = 210.4 [m]
RELATIVE_POSITION_T = -1385.2 [m]
RELATIVE_POSITION_N = 231.0 [m]
OBJECT = OBJECT1
OBJECT_DESIGNATOR = 39233
OBJECT_NAME = ES'HAIL-1
OBJECT = OBJECT2
OBJECT_DESIGNATOR = 40885
OBJECT_NAME = DEBRIS_GEO
"""


def test_parse_cdm_kvn() -> None:
    parsed = parse_cdm_payload(SAMPLE_KVN)
    assert parsed["raw_format"] == "kvn"
    assert parsed["object1_norad"] == 39233
    assert parsed["object2_norad"] == 40885
    assert parsed["miss_distance_km"] == pytest.approx(1.4205)
    assert parsed["relative_speed_km_s"] == pytest.approx(0.0428)
    assert parsed["severity"] == "critical"


def test_parse_cdm_xml() -> None:
    xml = """
    <cdm id="CCSDS_CDM_VERS">
      <header><MESSAGE_ID>CDM-XML-42</MESSAGE_ID></header>
      <body>
        <relativeMetadataData>
          <TCA>2026-12-26T09:00:00Z</TCA>
          <MISS_DISTANCE units="m">3100</MISS_DISTANCE>
          <RELATIVE_SPEED units="m/s">20</RELATIVE_SPEED>
          <COLLISION_PROBABILITY>2.5e-5</COLLISION_PROBABILITY>
        </relativeMetadataData>
        <segment><metadata><OBJECT_DESIGNATOR>43700</OBJECT_DESIGNATOR><OBJECT_NAME>ES'HAIL-2</OBJECT_NAME></metadata></segment>
        <segment><metadata><OBJECT_DESIGNATOR>55555</OBJECT_DESIGNATOR><OBJECT_NAME>SEC-OBJ</OBJECT_NAME></metadata></segment>
      </body>
    </cdm>
    """
    parsed = parse_cdm_payload(xml)
    assert parsed["raw_format"] == "xml"
    assert parsed["object1_norad"] == 43700
    assert parsed["miss_distance_km"] == pytest.approx(3.1)
    assert parsed["severity"] == "warning"


def test_evaluate_conjunction_alert() -> None:
    assert evaluate_conjunction_alert(0.8, 1e-6, {"max_miss_km": 1.0}) is True
    assert evaluate_conjunction_alert(8.0, 5e-4, {"max_miss_km": 1.0, "min_pc": 1e-4}) is True
    assert evaluate_conjunction_alert(12.0, 1e-7, {"max_miss_km": 5.0, "min_pc": 1e-4}) is False


def test_validate_webhook_url_ssrf_guard() -> None:
    assert validate_webhook_url("https://hooks.slack.com/services/T00/B00/XYZ") == "https://hooks.slack.com/services/T00/B00/XYZ"

    for bad in (
        "http://hooks.slack.com/test",
        "https://localhost/hook",
        "https://127.0.0.1/hook",
        "https://10.0.0.1/hook",
        "https://172.16.5.4/hook",
        "https://192.168.1.10/hook",
        "https://169.254.169.254/latest/meta-data/",
        "https://[::1]/hook",
    ):
        with pytest.raises(ValueError):
            validate_webhook_url(bad)
