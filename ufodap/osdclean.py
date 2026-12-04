"""Remove text a camera burns into its own video and will not turn off.

Some cameras keep a status message on screen that no setting removes (the Dahua 5A825 can show
"PTZ initializing..." permanently). For each area listed in the camera's "hide_text" setting, the bright
white letter pixels are found and filled in from the sky around them. Darker things in the area (a bird, a
dark sky) are left alone, but anything bright white inside it is filled in too, so keep the areas tight.
Areas are fractions of the picture, [left, top, right, bottom].
"""
import cv2
import numpy as np


def clean(img, rects, min_level=170, contrast=35, inplace=False):
    """Return img with white text in the given areas painted out (a copy when anything changed, unless
    inplace: then img itself is painted, which saves copying a whole 4K frame)."""
    if img is None or not rects:
        return img
    h, w = img.shape[:2]
    out = img
    s = max(1, int(round(w / 640)))          # work at about 640 px wide, whatever the video size
    for x0, y0, x1, y1 in rects:
        X0, Y0 = max(0, int(x0 * w)), max(0, int(y0 * h))
        X1, Y1 = min(w, int(round(x1 * w))), min(h, int(round(y1 * h)))
        if X1 - X0 < 4 * s or Y1 - Y0 < 4 * s:
            continue
        roi = out[Y0:Y1, X0:X1]
        sw, sh = (X1 - X0) // s, (Y1 - Y0) // s
        small = cv2.resize(roi, (sw, sh), interpolation=cv2.INTER_AREA) if s > 1 else roi
        lo = small.min(axis=2) if small.ndim == 3 else small          # white: every colour channel bright
        border = np.concatenate([lo[0], lo[-1], lo[:, 0], lo[:, -1]])
        mask = (lo >= max(min_level, float(np.median(border)) + contrast)).astype(np.uint8)
        if not mask.any():
            continue
        mask = cv2.dilate(mask, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (7, 7)))   # soft edges and outline
        # Fill from the sky round each letter: a blur of the unmasked pixels, normalised by how many there were.
        keep = (1 - mask).astype(np.float32)
        f = small.astype(np.float32)
        num = cv2.GaussianBlur(f * (keep[..., None] if f.ndim == 3 else keep), (0, 0), 3.0)
        den = cv2.GaussianBlur(keep, (0, 0), 3.0)
        fill = num / np.maximum(den[..., None] if f.ndim == 3 else den, 1e-3)
        if s > 1:
            fill = cv2.resize(fill, (X1 - X0, Y1 - Y0), interpolation=cv2.INTER_LINEAR)
            mask = cv2.resize(mask, (X1 - X0, Y1 - Y0), interpolation=cv2.INTER_NEAREST)
        m = mask.astype(bool)
        if out is img and not inplace:
            out = img.copy()
        part = out[Y0:Y1, X0:X1]
        part[m] = np.clip(fill[m], 0, 255).astype(img.dtype)
    return out
