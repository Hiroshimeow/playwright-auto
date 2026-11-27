"""Unmarked native layout proof; synthetic identities with observed TEST geometry."""
import copy
import json
from pathlib import Path

import pytest

from playwright_auto.chatgpt_history_tail import validate_native_history_tail


FIXTURES = json.loads(
    (Path(__file__).parent / "fixtures/native_history_tail.json").read_text(encoding="utf-8")
)


def scroll_end_witness(evidence):
    """Known local extent; neither a provider-completion nor full-history claim."""
    geometry = evidence["geometry"]
    client_height = geometry["scroller"]["height"]
    return {
        "schema": "chatgpt_scroll_end_geometry_v1",
        "scroller_reading_attribute_absent": True,
        "scoped_reading_marker_count": 0,
        "scroll_top": 3300,
        "scroll_height": 3300 + client_height,
        "client_height": client_height,
        "canvas_inline_height_px": geometry["canvas"]["height"],
    }


def observed_unmarked_tail():
    # Geometry from the immutable TEST109 metadata; account identities/text are not copied.
    current = copy.deepcopy(FIXTURES["bases"]["dev-0"])
    evidence = current["evidence"]
    evidence["reading"] = None
    evidence["counts"]["native_groups"] = 3
    evidence["geometry"] = {
        "canvas": {"top": -3154, "bottom": 753, "height": 3907, "width": 768},
        "list": {"top": -1491, "bottom": 753, "height": 2244, "width": 768},
        "wrapper": {"top": 13, "bottom": 753, "height": 740, "width": 768},
        "scroller": {"top": 0, "bottom": 911, "height": 911, "width": 1868},
        "mounted_margin_top": 1663,
    }
    evidence["loaders"] = [{
        "kind": "older_head", "inside_first_transcript_child": True,
        "dom_before_canvas": True, "exact_older_label": True,
        "exact_head_structure": True, "inside_canvas": False,
        "head_label_sha256": "913a378e70f6ee66434d8358526e077ad4e0d86e386f881f08eefa58f0257210",
        "head_bottom": -3160, "canvas_top": -3154,
    }]
    evidence["scroll_end_layout"] = scroll_end_witness(evidence)
    return current


def validate(current):
    before = copy.deepcopy(current)
    result = validate_native_history_tail(
        current["evidence"], current["snapshot"],
        latest_accepted_user_id=current["expected"],
    )
    # NaN does not compare equal, so compare its stable JSON representation.
    assert json.dumps(current, sort_keys=True) == json.dumps(before, sort_keys=True)
    return result


@pytest.mark.parametrize("older_head", [True, False])
def test_unmarked_native_tail_requires_positive_current_scroll_end(older_head):
    current = observed_unmarked_tail()
    if not older_head:
        current["evidence"]["loaders"] = []
    result = validate(current)
    assert result["verified"] is True, result
    assert result["reason_codes"] == []
    assert len(result["evidence_sha256"]) == 64


@pytest.mark.parametrize("reading", ["pending", "loading", "unknown", "", 0, False])
def test_non_measured_marker_never_uses_the_unmarked_alternative(reading):
    current = observed_unmarked_tail()
    current["evidence"]["reading"] = reading
    result = validate(current)
    assert result["verified"] is False
    assert "layout_not_measured" in result["reason_codes"]


@pytest.mark.parametrize("missing", ["witness", "reading", "legacy_test21"])
def test_legacy_unknown_layout_is_not_upgraded_by_missing_marker(missing):
    current = observed_unmarked_tail()
    if missing == "reading":
        del current["evidence"]["reading"]
    else:
        del current["evidence"]["scroll_end_layout"]
    if missing == "legacy_test21":
        current["evidence"]["geometry"] = {
            "canvas": {"top": -39, "bottom": 753, "height": 792, "width": 768},
            "list": {"top": -39, "bottom": 753, "height": 792, "width": 768},
            "wrapper": {"top": -39, "bottom": 753, "height": 792, "width": 768},
            "scroller": {"top": 0, "bottom": 911, "height": 911, "width": 1868},
            "mounted_margin_top": 0,
        }
        current["evidence"]["loaders"] = []
    result = validate(current)
    assert result["verified"] is False
    assert "layout_not_measured" in result["reason_codes"]


WITNESS_FAILURES = [
    ("unknown_schema", "schema", "chatgpt_scroll_end_geometry_v2"),
    ("empty_attribute_is_present", "scroller_reading_attribute_absent", False),
    ("attribute_presence_unknown", "scroller_reading_attribute_absent", None),
    ("attribute_presence_not_boolean", "scroller_reading_attribute_absent", 1),
    ("marker_on_another_native_node", "scoped_reading_marker_count", 1),
    ("marker_on_active_main", "scoped_reading_marker_count", 2),
    ("marker_count_unknown", "scoped_reading_marker_count", None),
    ("marker_count_not_integer", "scoped_reading_marker_count", 0.0),
    ("marker_count_boolean", "scoped_reading_marker_count", False),
    ("scroll_not_at_end", "scroll_top", 3290),
    ("scroll_beyond_end", "scroll_top", 3310),
    ("negative_scroll", "scroll_top", -1),
    ("scroll_nan", "scroll_top", float("nan")),
    ("scroll_infinite", "scroll_top", float("inf")),
    ("scroll_string", "scroll_top", "3300"),
    ("scroll_boolean", "scroll_top", True),
    ("extent_unknown", "scroll_height", None),
    ("extent_infinite", "scroll_height", float("inf")),
    ("extent_negative", "scroll_height", -1),
    ("client_zero", "client_height", 0),
    ("client_not_rect_height", "client_height", 900),
    ("client_unknown", "client_height", None),
    ("inline_height_missing", "canvas_inline_height_px", None),
    ("inline_height_not_rect", "canvas_inline_height_px", 3900),
    ("inline_height_string", "canvas_inline_height_px", "3907px"),
    ("inline_height_nan", "canvas_inline_height_px", float("nan")),
]


@pytest.mark.parametrize("name,key,value", WITNESS_FAILURES,
                         ids=[item[0] for item in WITNESS_FAILURES])
def test_unmarked_alternative_rejects_unknown_or_inconsistent_native_witness(name, key, value):
    current = observed_unmarked_tail()
    current["evidence"]["scroll_end_layout"][key] = value
    result = validate(current)
    assert result["verified"] is False, name
    assert "layout_not_measured" in result["reason_codes"]
    assert result["evidence_sha256"] is None


@pytest.mark.parametrize("witness", [None, [], {}, {"schema": "chatgpt_scroll_end_geometry_v1"}])
def test_unmarked_layout_requires_complete_structured_witness(witness):
    current = observed_unmarked_tail()
    current["evidence"]["scroll_end_layout"] = witness
    result = validate(current)
    assert result["verified"] is False
    assert "layout_not_measured" in result["reason_codes"]


@pytest.mark.parametrize("case", [case for case in FIXTURES["cases"] if not case["verified"]],
                         ids=lambda case: case["name"])
def test_unmarked_alternative_retains_every_original_safety_rejection(case):
    current = copy.deepcopy(FIXTURES["bases"][case["base"]])
    current["evidence"]["reading"] = None
    current["evidence"]["scroll_end_layout"] = scroll_end_witness(current["evidence"])
    for change in case["changes"]:
        cursor = current
        for part in change["path"][:-1]:
            cursor = cursor[part]
        cursor[change["path"][-1]] = copy.deepcopy(change["value"])
    result = validate(current)
    assert result["verified"] is False, result
    assert case["reason"] in result["reason_codes"], result
    assert result["evidence_sha256"] is None
