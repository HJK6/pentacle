"""The lane symbol table, the matcher and the typed refusal."""
import re

import pytest

from _shared.lane_icons import (LANE_ICON_KEYS, TABLE, LaneIconRefused, backfill_icon, match_icons, require_icon,
                                suggest_icons, validate_icon)

FIRST_KEYS = ["phone", "flask", "bug", "cube", "bot", "truck", "columns", "rocket", "hammer", "eye", "camera", "cursor",
              "home", "book", "chart", "shield", "key", "leaf", "wrench", "pentacle", "briefcase", "headset", "film",
              "server"]
ARGUMENTS = {"m": 2, "l": 2, "h": 1, "v": 1, "c": 6, "s": 4, "a": 7, "z": 0}
NUMBER = r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?"


def path_points(d):
    """Absolute end point of every command. Any character outside the grammar fails; none is skipped."""
    tokens, at = [], 0
    for found in re.finditer(rf"[A-Za-z]|{NUMBER}|[\s,]+", d):
        assert found.start() == at, f"unreadable path at {at}: {d}"
        at = found.end()
        if not re.fullmatch(r"[\s,]+", found.group()):
            tokens.append(found.group())
    assert at == len(d), f"unreadable path at {at}: {d}"
    assert tokens and tokens[0] in ("M", "m"), d
    points, x, y, start, i, command = [], 0.0, 0.0, (0.0, 0.0), 0, None
    while i < len(tokens):
        if tokens[i].isalpha():
            command = tokens[i]
            i += 1
            assert command.lower() in ARGUMENTS, f"path command {command}: {d}"
            if command in "Zz":
                x, y = start
                continue
        count = ARGUMENTS[command.lower()]
        assert count, f"number after a closed path: {d}"
        assert len(tokens) >= i + count and not any(t.isalpha() for t in tokens[i:i + count]), f"{command}: {d}"
        numbers = [float(token) for token in tokens[i:i + count]]
        i += count
        kind, relative = command.lower(), command.islower()
        if kind == "h":
            x = x + numbers[0] if relative else numbers[0]
        elif kind == "v":
            y = y + numbers[0] if relative else numbers[0]
        else:
            x, y = (x + numbers[-2], y + numbers[-1]) if relative else (numbers[-2], numbers[-1])
        if kind == "m":
            start = (x, y)
            command = "l" if relative else "L"  # further pairs after a move are lines
        points.append((x, y))
    return points


def shape_points(kind, attributes):
    if kind == "path":
        return path_points(attributes)
    if kind == "circle":
        assert set(attributes) == {"cx", "cy", "r"} and attributes["r"] > 0
        cx, cy, r = attributes["cx"], attributes["cy"], attributes["r"]
        return [(cx - r, cy - r), (cx + r, cy + r)]
    assert kind == "rect", kind
    assert {"x", "y", "width", "height"} <= set(attributes) <= {"x", "y", "width", "height", "rx"}
    assert attributes["width"] > 0 and attributes["height"] > 0
    return [(attributes["x"], attributes["y"]),
            (attributes["x"] + attributes["width"], attributes["y"] + attributes["height"])]


def check_glyph(name, glyph):
    assert glyph, name
    for kind, attributes in glyph:
        for point in shape_points(kind, attributes):
            assert all(-1e-9 <= value <= 24 + 1e-9 for value in point), (name, kind, point)


def test_table_rows_are_complete_and_drawn_inside_the_grid():
    rows = TABLE["icons"]
    keys = [row["key"] for row in rows]
    assert TABLE["version"] == 2 and len(rows) == len(set(keys)) == 104
    # The wire frame budgets are measured with nine-letter keys.
    assert all(re.fullmatch(r"[a-z]{1,9}", key) for key in keys)
    assert keys[:24] == FIRST_KEYS
    assert len(TABLE["groups"]) == len(set(TABLE["groups"]))
    for row in rows:
        assert isinstance(row["label"], str) and row["label"].strip(), row["key"]
        assert row["group"] in TABLE["groups"], row["key"]
        assert row["keywords"] and all(re.fullmatch(r"[a-z0-9]+", word) for word in row["keywords"]), row["key"]
        check_glyph(row["key"], row["glyph"])
    fallback = TABLE["fallback"]
    assert fallback["key"] == "unknown" and fallback["key"] not in keys
    check_glyph("fallback", fallback["glyph"])


@pytest.mark.parametrize("d", ["M2 2q4 4 8 8", "M2 2T8 8", "M2 2l4", "M2 2 L 4 4 #", "L4 4", "M2 2z4 4"])
def test_table_check_fails_on_any_path_it_cannot_read(d):
    with pytest.raises(AssertionError):
        path_points(d)


def test_table_check_resolves_relative_ends_and_shape_extents():
    assert path_points("M2 2h4v3l-1-1a2 2 0 0 1 3 3zm1 1 2 2") == [
        (2, 2), (6, 2), (6, 5), (5, 4), (8, 7), (3, 3), (5, 5)]
    with pytest.raises(AssertionError):
        check_glyph("over", [["path", "M20 20h5"]])
    with pytest.raises(AssertionError):
        check_glyph("over", [["circle", {"cx": 23, "cy": 12, "r": 2}]])
    with pytest.raises(AssertionError):
        check_glyph("over", [["rect", {"x": 4, "y": 4, "width": 21, "height": 4}]])


@pytest.mark.parametrize("text,keys", [
    ("Disposable start proof", ["flask"]),  # `dispo` is a truck word, not a part of "disposable"
    ("Government contracts", ["columns"]),
    ("Express Dispo", ["truck"]),
    ("3D printing", ["cube"]),
    ("Job search", ["briefcase", "search"]),
    ("Kids soccer league", ["medal", "people"]),
    ("", []),
    (None, []),
])
def test_match_uses_whole_words(text, keys):
    assert match_icons(text) == keys


@pytest.mark.parametrize("requested,title,first", [
    ("money", "Household budget", ["coins"]),
    ("calender", "Trips", ["calendar", "plane"]),
    (None, "Dentist and doctor visits", ["medical"]),
    ("xyzzy", "Quarterly review", ["glasses"]),
])
def test_suggestions_put_the_request_before_the_title(requested, title, first):
    found = suggest_icons(requested, title)
    assert found[:len(first)] == first and len(found) <= 5 and len(set(found)) == len(found)


def test_suggestions_are_empty_without_words_and_never_more_than_five():
    assert suggest_icons("", "") == []
    assert len(suggest_icons("money", "Trip photos music books garden kitchen school")) == 5


def test_backfill_takes_the_best_title_match_or_the_plain_default():
    assert backfill_icon("Zzz") == backfill_icon(None) == "flag"
    assert backfill_icon("Job search") == "briefcase"


@pytest.mark.parametrize("value,title,code,sentence,suggestions", [
    (None, "Household budget", "work_lane_icon_required",
     'Choose a symbol for "Household budget". Close matches: home, coins. '
     'See all with: agent-orch work-lane icons', ["home", "coins"]),
    ("  ", "Zzz", "work_lane_icon_required",
     'Choose a symbol for "Zzz". No close match. See all with: agent-orch work-lane icons', []),
    ("calender", "Trips", "work_lane_icon_invalid",
     '"calender" is not a lane symbol. Choose one for "Trips". Close matches: calendar, plane. '
     'See all with: agent-orch work-lane icons', ["calendar", "plane"]),
    (7, "Dentist and doctor visits", "work_lane_icon_invalid",
     '7 is not a lane symbol. Choose one for "Dentist and doctor visits". Close matches: medical. '
     'See all with: agent-orch work-lane icons', ["medical"]),
])
def test_refusal_sentences(value, title, code, sentence, suggestions):
    with pytest.raises(LaneIconRefused) as refused:
        require_icon(value, title)
    assert (refused.value.code, str(refused.value), refused.value.suggestions) == (code, sentence, suggestions)
    with pytest.raises(LaneIconRefused) as project:
        require_icon(value, title, code="work_project_icon_invalid")
    assert (project.value.code, str(project.value)) == ("work_project_icon_invalid", sentence)


@pytest.mark.parametrize("value,code", [
    ("", "work_lane_icon_required"), ("\t", "work_lane_icon_required"),
    *[(value, "work_lane_icon_invalid") for value in
      (0, False, 1.5, {}, {"key": "home"}, ["phone"], {1, 2}, object(), "unknown", "Phone", " phone", "x" * 500)],
])
def test_blank_and_odd_values_give_only_the_typed_refusal(value, code):
    with pytest.raises(LaneIconRefused) as refused:
        require_icon(value, "Trips")
    assert refused.value.code == code and '"Trips"' in str(refused.value) and len(str(refused.value)) < 240


def test_every_key_is_accepted_and_a_goal_may_have_none():
    assert all(require_icon(key, "Trips") == key == validate_icon(key) for key in LANE_ICON_KEYS)
    assert validate_icon(None) is None
    for value in ("unknown", "", 7):
        with pytest.raises(ValueError, match="^work_lane_icon_invalid$"):
            validate_icon(value)
