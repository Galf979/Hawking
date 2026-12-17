"""Virtual pointer pacing and label geometry on synthetic canvases only."""

import numpy as np
import pytest

from galfdesk import ghost, visual_marks


def test_virtual_pointer_60hz_clock_without_interval_drift():
    elapsed = 0.0
    for _ in range(60):
        delay = ghost._next_frame(elapsed)
        assert 16 <= delay <= 17
        elapsed += delay / 1000
    assert elapsed == pytest.approx(1.0, abs=0.001)
    assert ghost._next_frame(elapsed + 0.045) <= 25


def test_badges_avoid_all_targets_and_each_other():
    image = np.full((420, 840, 3), 72, np.uint8)
    controls = [
        {"id": i + 1, "role": "button", "xy": (370 + (i % 5) * 49, 350 + (i // 5) * 88)}
        for i in range(15)
    ]
    anchors = visual_marks._anchors(controls, 840, 420)
    labels = list(visual_marks._badges(image, controls))
    assert len(labels) >= 5
    placed = []
    for _, _, _, _, (x, y, right, bottom) in labels:
        assert x >= 28 and y >= 16 and right < 840 and bottom < 420
        assert not any(x <= u <= right and y <= v <= bottom for _, _, u, v in anchors)
        assert all(x > r or right < left or y > b or bottom < top for left, top, r, b in placed)
        placed.append((x, y, right, bottom))


def test_marks_use_inclusive_endpoints_and_skip_malformed_bounding_data():
    controls = [
        {"id": 1, "role": "button", "xy": [0, 0]},
        {"id": 2, "role": "edit", "xy": [1000, 1000]},
        {"id": 2, "role": "edit", "xy": [20, 12]},
        {"id": 3, "role": "button", "xy": [True, 15]},
        {"id": 4, "role": ["button"], "xy": (0, 90)},
        {"id": 5, "role": "edit", "xy": (1001, 500)},
    ]
    assert visual_marks._anchors(controls, 1120, 643) == [(1, "button", 0, 0), (2, "edit", 1119, 642)]
