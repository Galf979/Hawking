"""Non-destructive visual grounding rulers and control badges for Planner frames.

The raw frame remains untouched for pixel-stability checks; only the outbound model
copy receives 0..1000 edge rulers and non-overlapping Set-of-Mark control numbers.
"""

import cv2
import numpy as np

_INTERACTIVE_ROLES = frozenset(
    {
        "button",
        "edit",
        "combobox",
        "document",
        "textbox",
        "hyperlink",
        "tabitem",
        "menuitem",
        "checkbox",
        "radiobutton",
        "listitem",
        "treeitem",
        "splitbutton",
    }
)
_FONT = cv2.FONT_HERSHEY_SIMPLEX


def _size(text):
    (tw, th), _ = cv2.getTextSize(text, _FONT, 0.36, 1)
    return tw + 6, th + 4


def _draw_tag(img, text, x, y, *, fg=(255, 255, 255), bg=(18, 22, 28), border=(115, 240, 210)):
    h, w = img.shape[:2]
    scale = 0.36
    thickness = 1
    pad_x, pad_y = 3, 2
    bw, bh = _size(text)
    x0 = max(1, min(w - bw - 1, x))
    y0 = max(1, min(h - bh - 1, y))
    cv2.rectangle(img, (x0, y0), (x0 + bw, y0 + bh), bg, -1)
    if border is not None:
        cv2.rectangle(img, (x0, y0), (x0 + bw, y0 + bh), border, 1)
    cv2.putText(img, text, (x0 + pad_x, y0 + bh - pad_y - 1), _FONT, scale, fg, thickness, cv2.LINE_AA)


def _anchors(controls, width, height):
    """Use the same inclusive 0..1000 endpoints as desktop_screen.point()."""
    result = []
    seen = set()
    for item in controls:
        if not isinstance(item, dict):
            continue
        cid, xy, role = item.get("id"), item.get("xy"), item.get("role")
        if (
            type(cid) is not int
            or not 1 <= cid <= 1000
            or cid in seen
            or not isinstance(role, str)
            or role.lower() not in _INTERACTIVE_ROLES
            or not isinstance(xy, (list, tuple))
            or len(xy) != 2
            or not all(type(v) in (int, float) and 0 <= v <= 1000 for v in xy)
        ):
            continue
        seen.add(cid)
        x = round(xy[0] * (width - 1) / 1000)
        y = round(xy[1] * (height - 1) / 1000)
        result.append((cid, role.lower(), x, y))
        if len(result) == 128:
            break
    return result


def _badges(img, controls):
    """Reserve real control centers first, then fit labels into quiet nearby space."""
    h, w = img.shape[:2]
    anchors = _anchors(controls, w, h)
    boxes = []
    marked = []
    for cid, role, px, py in anchors:
        if len(boxes) >= 36:
            break
        if any((px - x) ** 2 + (py - y) ** 2 < 10**2 for x, y in marked):
            continue
        bw, bh = _size(str(cid))
        candidates = []
        for x, y in (
            (px - bw - 5, py - bh - 4),
            (px + 5, py - bh - 4),
            (px - bw - 5, py + 4),
            (px + 5, py + 4),
            (px - bw // 2, py - bh - 7),
            (px - bw // 2, py + 7),
            (px - bw - 7, py - bh // 2),
            (px + 7, py - bh // 2),
        ):
            right, bottom = x + bw, y + bh
            if x < 28 or y < 16 or right >= w - 1 or bottom >= h - 1:
                continue
            if any(x - 3 <= u <= right + 3 and y - 3 <= v <= bottom + 3 for _, _, u, v in anchors):
                continue
            if any(
                x <= x1 + 2 and right + 2 >= x0 and y <= y1 + 2 and bottom + 2 >= y0
                for x0, y0, x1, y1 in boxes
            ):
                continue
            # A low local standard deviation tends to preserve button text and icons.
            cost = cv2.meanStdDev(img[y:bottom, x:right])[1].sum()
            candidates.append((float(cost), (x, y, right, bottom)))
        if candidates:
            box = min(candidates, key=lambda c: c[0])[1]
            boxes.append(box)
            marked.append((px, py))
            yield cid, role, px, py, box


def annotate(jpeg: bytes | None, snapshot: dict | None, scope: str = "window") -> bytes | None:
    """Return an annotated JPEG copy for model grounding, or the original bytes on fallback."""
    if not jpeg or not isinstance(jpeg, (bytes, bytearray)) or scope != "window":
        return jpeg
    view = snapshot if isinstance(snapshot, dict) else {}
    if view.get("canvas"):
        return jpeg
    buf = np.frombuffer(jpeg, dtype=np.uint8)
    if not buf.size:
        return jpeg
    try:
        img = cv2.imdecode(buf, cv2.IMREAD_COLOR)
    except cv2.error:
        return jpeg
    if img is None:
        return jpeg
    h, w = img.shape[:2]
    if w < 180 or h < 130:
        return jpeg

    # 1. Subtle 200-step interior grid crosshairs + 100-step 0..1000 edge rulers.
    for tick in range(200, 1000, 200):
        gx = round(tick * (w - 1) / 1000)
        for gy_pt in range(200, 1000, 200):
            py = round(gy_pt * (h - 1) / 1000)
            cv2.line(img, (max(0, gx - 3), py), (min(w - 1, gx + 3), py), (120, 140, 135), 1)
            cv2.line(img, (gx, max(0, py - 3)), (gx, min(h - 1, py + 3)), (120, 140, 135), 1)

    for tick in range(50, 1000, 50):
        px = round(tick * (w - 1) / 1000)
        py = round(tick * (h - 1) / 1000)
        major = tick % 100 == 0
        length = 6 if major else 3
        color = (115, 240, 210) if major else (150, 160, 165)
        cv2.line(img, (px, 0), (px, min(h - 1, length)), color, 1)
        cv2.line(img, (px, max(0, h - 1 - length)), (px, h - 1), color, 1)
        cv2.line(img, (0, py), (min(w - 1, length), py), color, 1)
        cv2.line(img, (max(0, w - 1 - length), py), (w - 1, py), color, 1)
        if major:
            label = str(tick)
            if w >= 310 or tick % 200 == 0:
                _draw_tag(img, label, px - 11, 2, fg=(215, 245, 238), border=None)
            if h >= 180 or tick % 200 == 0:
                _draw_tag(img, label, 2, py - 6, fg=(215, 245, 238), border=None)

    # 2. Set-of-Mark control ID badges for top interactive UIA elements.
    controls = view.get("controls")
    if isinstance(controls, (list, tuple)):
        for cid, role, px, py, (x, y, right, bottom) in _badges(img, controls):
            is_input = role in ("edit", "combobox", "document", "textbox")
            accent = (90, 210, 255) if is_input else (125, 255, 218)
            corner = max(x, min(px, right)), max(y, min(py, bottom))
            cv2.line(img, corner, (px, py), accent, 1, cv2.LINE_AA)
            cv2.circle(img, (px, py), 3, (18, 22, 28), 2, cv2.LINE_AA)
            cv2.circle(img, (px, py), 2, accent, 1, cv2.LINE_AA)
            _draw_tag(img, str(cid), x, y, border=accent)

    ok, encoded = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), 86])
    return encoded.tobytes() if ok else jpeg
