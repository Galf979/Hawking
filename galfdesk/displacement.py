"""Conservative visual evidence of scrolling in two frames of the same bound window."""

import cv2
import numpy as np

_WIDTH = 100
_COLUMNS = 5
_ROWS = 10


def _decode(jpeg):
    if not isinstance(jpeg, (bytes, bytearray)) or not jpeg:
        return None
    image = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_GRAYSCALE)
    if image is None or min(image.shape) < 96:
        return None
    return image


def _votes(a, b):
    """Match row-to-row contrast at its original Y resolution in both directions."""
    height = a.shape[0]
    rows = height // _ROWS
    cols = _WIDTH // _COLUMNS
    a = cv2.Sobel(a, cv2.CV_32F, 0, 1, ksize=1)
    b = cv2.Sobel(b, cv2.CV_32F, 0, 1, ksize=1)
    for x in range(0, _WIDTH, cols):
        strip = np.ascontiguousarray(b[:, x : x + cols])
        for y in range(0, height - rows + 1, rows):
            tile = a[y : y + rows, x : x + cols]
            power = cv2.norm(tile, cv2.NORM_L2SQR)
            if (
                power < tile.size * 9
                or cv2.norm(tile, strip[y : y + rows], cv2.NORM_L2SQR) < power * 0.10
            ):
                continue
            scores = cv2.matchTemplate(strip, tile, cv2.TM_CCORR_NORMED)
            _, peak, _, (_, new_y) = cv2.minMaxLoc(scores)
            delta = y - new_y
            if abs(delta) < 3 or peak < 0.78 or peak - scores[y, 0] < 0.10:
                continue
            # Repeated separators or line patterns without a unique match give no evidence.
            scores[max(0, new_y - 2) : new_y + 3] = 0
            if scores.max() > peak - 0.025:
                continue
            yield delta, x, y


def vertical_shift(before: bytes, after: bytes, steps: int, *, horizontal=False) -> int | None:
    """Return image-pixel displacement, positive for content moving up, else None.

    The requested steps never determine the magnitude. They only reject motion
    opposite to the request. No stable overlap means no evidence, even if a
    scroll may have advanced an entire viewport.
    """
    if type(steps) is not int or not steps or before == after:
        return None
    try:
        a, b = _decode(before), _decode(after)
    except cv2.error:
        return None
    if a is None or b is None or a.shape != b.shape:
        return None
    if horizontal:
        a, b = a.T.copy(), b.T.copy()
    height = a.shape[0]
    a, b = (cv2.resize(img, (_WIDTH, height), interpolation=cv2.INTER_AREA) for img in (a, b))
    votes = list(_votes(a, b))
    if len(votes) < 6:
        return None
    shift = int(np.median([v[0] for v in votes]))
    if shift * steps <= 0:
        return None
    agreeing = [(x, y) for d, x, y in votes if abs(d - shift) <= 1]
    if len(agreeing) < max(6, len(votes) * 0.70):
        return None
    if len({x for x, _ in agreeing}) < 2 or len({y for _, y in agreeing}) < 3:
        return None
    # A new page can retain a moving panel. Most changed pixels in the overlap
    # must be explained by this displacement, not only the winning templates.
    src = slice(shift, None) if shift > 0 else slice(None, shift)
    dst = slice(None, -shift) if shift > 0 else slice(-shift, None)
    moved = cv2.absdiff(a, b) >= 12
    matched = cv2.absdiff(a[src], b[dst]) <= 9
    if np.count_nonzero(moved[src] & matched) < np.count_nonzero(moved[src]) * 0.5:
        return None
    # Require spatially distributed changed pixels, not an ad spanning tile corners.
    evidence = np.zeros_like(a)
    aligned = np.zeros_like(moved)
    aligned[src] = moved[src] & matched
    rows, cols = height // _ROWS, _WIDTH // _COLUMNS
    for x, y in agreeing:
        area = np.s_[y : y + rows, x : x + cols]
        evidence[area] = aligned[area]
    ys, xs = np.nonzero(evidence)
    if len(xs) < a.size * 0.01:
        return None
    if (
        np.ptp(np.percentile(xs, (5, 95))) < _WIDTH * 0.28
        or np.ptp(np.percentile(ys, (5, 95))) < height * 0.23
    ):
        return None
    return shift
