"""Low-level helpers for the per-frame hot path.

Everything in this module is allocation free after warm-up: buffers are
pre-allocated, OpenCV operations write in place (``dst=``/``dst`` argument) and
no PIL <-> NumPy round trips are performed inside the frame loop.
"""

import threading
import time

import cv2
import numpy as np


class FrameSlot:
    """Single-slot mailbox used to hand a frame between two threads.

    A plain reference swap under a very short lock. The producer publishes a
    frame, the consumer grabs the newest one and the ``seq`` counter lets it
    skip work when nothing new arrived (no polling of stale data).
    """

    __slots__ = ("_lock", "frame", "seq")

    def __init__(self, frame=None):
        self._lock = threading.Lock()
        self.frame = frame
        self.seq = 0

    def publish(self, frame):
        with self._lock:
            self.frame = frame
            self.seq += 1

    def snapshot(self):
        with self._lock:
            return self.frame, self.seq


class Undistorter:
    """Barrel distortion with the remap tables computed exactly once.

    ``cv2.undistort`` rebuilds both maps on every call (measured 33 ms at
    1440x1440); a cached ``cv2.remap`` costs ~3.9 ms for the same result.
    """

    __slots__ = ("m1", "m2", "interp", "_buf")

    def __init__(self, camera_matrix, dist_coeffs, size, interpolation=cv2.INTER_LINEAR):
        self.m1, self.m2 = cv2.initUndistortRectifyMap(
            camera_matrix, dist_coeffs, None, camera_matrix, size, cv2.CV_16SC2
        )
        self.interp = interpolation
        self._buf = np.empty((size[1], size[0], 3), np.uint8)

    def apply(self, src, dst=None):
        out = self._buf if dst is None else dst
        return cv2.remap(src, self.m1, self.m2, self.interp, dst=out)


def premultiply_rgba(image):
    """Split a PIL RGBA sprite into (premultiplied BGR, 3-channel inverse alpha).

    Both arrays are position independent, so a sprite can be cached once and
    stamped at any destination with :func:`blit` without touching PIL again.
    """
    arr = np.asarray(image)  # zero-copy RGBA view
    alpha3 = cv2.cvtColor(arr[:, :, 3], cv2.COLOR_GRAY2BGR)
    inv3 = cv2.bitwise_not(alpha3)  # 255 - alpha
    bgr = cv2.cvtColor(arr, cv2.COLOR_RGBA2BGR)
    premul = cv2.multiply(bgr, alpha3, scale=1.0 / 255.0)
    return premul, inv3


def blit(dst, premul, inv3, x, y):
    """Alpha-composite a premultiplied sprite onto a BGR frame at (x, y).

    Clipped to the frame, in place, no temporary allocations:
        dst_roi = dst_roi * (1 - a) + sprite_premultiplied
    """
    x = int(x)
    y = int(y)
    h, w = premul.shape[:2]
    dh, dw = dst.shape[:2]

    x0 = x if x > 0 else 0
    y0 = y if y > 0 else 0
    x1 = x + w
    y1 = y + h
    if x1 > dw:
        x1 = dw
    if y1 > dh:
        y1 = dh
    if x1 <= x0 or y1 <= y0:
        return

    sx = x0 - x
    sy = y0 - y
    roi = dst[y0:y1, x0:x1]
    p = premul[sy:sy + (y1 - y0), sx:sx + (x1 - x0)]
    ia = inv3[sy:sy + (y1 - y0), sx:sx + (x1 - x0)]
    cv2.multiply(roi, ia, roi, scale=1.0 / 255.0)
    cv2.add(roi, p, roi)


class RateCounter:
    """Cheap exponential moving average FPS counter (logging/diagnostics only)."""

    __slots__ = ("_t", "_fps")

    def __init__(self):
        self._t = None
        self._fps = 0.0

    def tick(self):
        now = time.perf_counter()
        if self._t is not None:
            dt = now - self._t
            if dt > 0:
                fps = 1.0 / dt
                self._fps = fps if self._fps == 0.0 else self._fps * 0.9 + fps * 0.1
        self._t = now
        return self._fps
