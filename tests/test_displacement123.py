"""All frames are synthetic and encoded in memory. Never capture a real screen."""

import cv2
import numpy as np
import pytest

from galfdesk.displacement import vertical_shift


def encode(frame, quality=80):
    ok, raw = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, quality])
    assert ok
    return raw.tobytes()


def page(delta=0, seed=11):
    # The body moves in a viewport below a fixed toolbar and between sidebars.
    rng = np.random.default_rng(seed)
    body = np.full((1700, 800), 244, dtype=np.uint8)
    for y in range(27, 1700, 26):
        text = "  ".join(str(n) for n in rng.integers(100, 99999, 8))
        cv2.putText(body, text, (146, y), cv2.FONT_HERSHEY_SIMPLEX, 0.54, 23, 1, cv2.LINE_AA)
    view = body[520 + delta : 1020 + delta].copy()
    view[:92] = 175
    view[:, :120] = 207
    view[:, 680:] = 217
    cv2.putText(view, "Fixed toolbar", (220, 50), 0, 0.7, 8, 1, cv2.LINE_AA)
    return view


@pytest.mark.parametrize("delta", [4, 43, 82, 156, -8, -33, -148])
def test_measures_in_image_pixels_and_checks_sign(delta):
    before, after = encode(page(), 88), encode(page(delta), 74)
    sign = 1 if delta > 0 else -1
    assert vertical_shift(before, after, sign) == delta
    assert vertical_shift(before, after, sign * 9) == delta
    assert vertical_shift(before, after, -sign) is None


def test_rgb_image_motion_despite_independent_corner_change():
    rng = np.random.default_rng(53)
    content = rng.integers(0, 256, (610, 639, 3), dtype=np.uint8)
    before = content[:421].copy()
    after = content[103:524].copy()
    after[:50, :90] = 20
    cv2.circle(after, (400, 180), 8, (0, 255, 0), -1)
    assert vertical_shift(encode(before), encode(after), 2) == 103


@pytest.mark.parametrize(
    "reason",
    [
        "horizontal",
        "cursor",
        "quality",
        "banner",
        "sidebar",
        "corner",
        "new_page",
        "jump",
        "opposing",
    ],
)
def test_changes_that_do_not_prove_a_scroll(reason):
    before = page()
    after = before.copy()
    moved = page(43)
    if reason == "horizontal":
        after = np.roll(before, 39, axis=1)
    elif reason == "cursor":
        cv2.circle(after, (220, 155), 10, 60, -1)
    elif reason == "banner":
        after[145:220, :] = moved[145:220, :]
    elif reason == "sidebar":
        after[:, 500:635] = moved[:, 500:635]
    elif reason == "corner":
        # A narrow animated panel crossing multiple grid cells.
        after[140:340, 246:434] = moved[140:340, 246:434]
    elif reason == "new_page":
        after = page(seed=74)
        after[130:302, 169:580] = moved[130:302, 169:580]
    elif reason == "jump":
        after = page(475)
    elif reason == "opposing":
        after[:, :400] = moved[:, :400]
        after[:, 400:] = page(-58)[:, 400:]
    for direction in (1, -1):
        assert vertical_shift(encode(before, 92), encode(after, 73), direction) is None


def test_no_evidence_on_bad_frames_resize_or_ambiguous_bands():
    before, after = encode(page()), encode(page(33))
    assert vertical_shift(before, before, 1) is None
    assert vertical_shift(before, after, 0) is None
    assert vertical_shift(b"", after, 1) is None
    assert vertical_shift(before, b"invalid", 1) is None
    assert vertical_shift(before, encode(page(33)[:400]), 1) is None
    stripes = np.tile(np.array([245] * 10 + [43] * 10, dtype=np.uint8)[:, None], (25, 500))
    assert vertical_shift(encode(stripes), encode(np.roll(stripes, -5, axis=0)), 1) is None
