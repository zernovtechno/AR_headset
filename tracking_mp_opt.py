import os
import threading
import time
import urllib.request

import cv2
import numpy as np
from cvzone.HandTrackingModule import HandDetector

# MediaPipe 1.x dropped the legacy "mp.solutions" API, so tracking uses the
# MediaPipe Tasks (Hand Landmarker) API through cvzone's HandDetector.
# The Tasks API needs an explicit ".task" model file instead of a bundled one.
MODEL_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "applications", "resources", "models")
HAND_MODEL_PATH = os.path.join(MODEL_DIR, "hand_landmarker.task")


def ensure_hand_model():
    """Download the Hand Landmarker model once if it is not shipped yet."""
    if os.path.exists(HAND_MODEL_PATH):
        return HAND_MODEL_PATH
    os.makedirs(MODEL_DIR, exist_ok=True)
    print("Downloading MediaPipe Hand Landmarker model (only on the first run)...")
    urllib.request.urlretrieve(HandDetector.MODEL_URL, HAND_MODEL_PATH)
    print("Hand Landmarker model saved to " + HAND_MODEL_PATH)
    return HAND_MODEL_PATH


class _HandDetector(HandDetector):
    """cvzone detector that keeps/looks for its model next to the app resources."""
    MODEL_NAME = HAND_MODEL_PATH


class _OneEuroVec:
    """One-Euro filter for an (N, 2) array of landmark coordinates.

    Low jitter when the hand is still (min_cutoff), low lag when it moves fast
    (beta * speed term). The internal derivative estimate is reused as the
    velocity for linear extrapolation between inference frames.
    """

    __slots__ = ("min_cutoff", "beta", "d_cutoff", "x", "dx", "_raw", "_t")

    def __init__(self, min_cutoff=1.0, beta=0.007, d_cutoff=1.0):
        self.min_cutoff = float(min_cutoff)
        self.beta = float(beta)
        self.d_cutoff = float(d_cutoff)
        self.x = None
        self.dx = None
        self._raw = None
        self._t = 0.0

    @staticmethod
    def _alpha(cutoff, dt):
        tau = 1.0 / (2.0 * np.pi * cutoff)
        return 1.0 / (1.0 + tau / dt)

    def reset(self):
        self.x = None
        self.dx = None
        self._raw = None

    def update(self, points, now):
        if self.x is None:
            self.x = points.copy()
            self.dx = np.zeros_like(points)
            self._raw = points.copy()
            self._t = now
            return self.x

        dt = now - self._t
        if dt < 1e-3:
            dt = 1e-3
        self._t = now

        raw_derivative = (points - self._raw) / dt
        self._raw = points.copy()

        a_d = self._alpha(self.d_cutoff, dt)
        self.dx += a_d * (raw_derivative - self.dx)

        speed = float(np.mean(np.hypot(self.dx[:, 0], self.dx[:, 1])))
        a = self._alpha(self.min_cutoff + self.beta * speed, dt)
        self.x += a * (points - self.x)
        return self.x


class controller:

    def __init__(self,
                 inference_size=640,
                 max_hands=1,
                 min_cutoff=1.0,
                 beta=0.007,
                 prediction_horizon=0.05,
                 lost_timeout=0.5):
        ensure_hand_model()
        self.hands = _HandDetector(staticMode=False,
                                   maxHands=max_hands,
                                   modelComplexity=1,
                                   detectionCon=0.5,
                                   minTrackCon=0.5)

        self.inference_size = int(inference_size)
        self.max_hands = int(max_hands)
        self.prediction_horizon = float(prediction_horizon)
        self.lost_timeout = float(lost_timeout)

        # inference input buffer, reused for every frame (zero allocations)
        self._buf = np.empty((self.inference_size, self.inference_size, 3), np.uint8)

        self._filter = _OneEuroVec(min_cutoff, beta)
        self._lm = None          # filtered landmarks, full-frame pixels (21, 2)
        self._t = 0.0            # time of the last successful inference
        self._distance = 0       # activation metric (hand close enough to camera)

        self._in_lock = threading.Lock()
        self._in_frame = None
        self._in_seq = 0

        self._out_lock = threading.Lock()
        self._out_lm = []
        self._out_distance = 0

        self._stop = threading.Event()
        self._thread = None

    # ------------------------------------------------------------------ input
    def submit(self, frame):
        """Hand the newest full resolution frame to the inference thread."""
        with self._in_lock:
            self._in_frame = frame
            self._in_seq += 1

    # -------------------------------------------------------------- inference
    def _infer(self, frame):
        """Run the detector on a downscaled copy, return full-frame landmarks."""
        h, w = frame.shape[:2]
        n = self.inference_size
        cv2.resize(frame, (n, n), dst=self._buf, interpolation=cv2.INTER_LINEAR)

        detected_hands, _ = self.hands.findHands(self._buf, draw=False, flipType=False)
        if not detected_hands:
            return None

        sx = w / n
        sy = h / n
        lm = np.asarray(detected_hands[0]["lmList"], dtype=np.float32)
        return lm[:, 0:2] * (sx, sy)

    @staticmethod
    def _distance_of(points):
        """Activation metric, identical to the original full-res formula."""
        x_min = max(float(points[:, 0].min()) - 30.0, 1.0)
        y_min = max(float(points[:, 1].min()) - 30.0, 1.0)
        x_max = max(float(points[:, 0].max()) + 30.0, 1.0)
        y_max = max(float(points[:, 1].max()) + 30.0, 1.0)
        return int((1500.0 - float(np.hypot(x_max - x_min, y_max - y_min))) // 10)

    def _publish(self, landmarks, distance):
        with self._out_lock:
            self._out_lm = landmarks
            self._out_distance = distance

    def _run(self):
        last_seq = -1
        while not self._stop.is_set():
            with self._in_lock:
                frame = self._in_frame
                seq = self._in_seq
            if frame is None or seq == last_seq:
                time.sleep(0.002)
                continue
            last_seq = seq

            now = time.perf_counter()
            try:
                points = self._infer(frame)
            except Exception:
                points = None

            if points is None:
                if now - self._t > self.lost_timeout:
                    self._lm = None
                    self._filter.reset()
                    self._distance = 0
                    self._publish([], 0)
                continue

            self._t = now
            self._lm = self._filter.update(points, now)
            self._distance = self._distance_of(self._lm)
            if 0 < self._distance < 115:
                self._publish(self._predict(now), self._distance)
            else:
                self._publish([], 0)

    def _predict(self, now):
        """Constant velocity extrapolation of the filtered landmarks."""
        dt = now - self._t
        if dt < 0.0:
            dt = 0.0
        elif dt > self.prediction_horizon:
            dt = self.prediction_horizon
        predicted = self._lm + self._filter.dx * dt
        return [[i, float(p[0]), float(p[1])] for i, p in enumerate(predicted)]

    def start(self):
        if self._thread is None or not self._thread.is_alive():
            self._stop.clear()
            self._thread = threading.Thread(name="tracking", target=self._run, daemon=True)
            self._thread.start()

    def stop(self):
        self._stop.set()

    # ----------------------------------------------------------------- output
    def get_hands(self):
        """Landmarks predicted for *now*: [[id, x, y], ...] plus the distance."""
        now = time.perf_counter()
        if self._lm is None or (now - self._t) > self.lost_timeout:
            return [], 0
        with self._out_lock:
            return self._out_lm, self._out_distance

    def find_and_get_hands(self, image):
        """Synchronous one-shot API kept for backwards compatibility."""
        points = self._infer(image)
        now = time.perf_counter()
        if points is None:
            self._lm = None
            self._filter.reset()
            return [], 0, 0, 0, 0, 0
        self._t = now
        self._lm = self._filter.update(points, now)
        self._distance = self._distance_of(self._lm)
        if not (0 < self._distance < 115):
            return [], 0, 0, 0, 0, 0
        self._publish(self._predict(now), self._distance)
        return self._out_lm, 0, 0, 0, 0, self._distance

    def remove_background(self, img, minx, miny, maxx, maxy):
        try:
            img = img[miny:maxy, minx:maxx]
            gray = cv2.cvtColor(img, cv2.COLOR_RGB2GRAY)

            _, mask = cv2.threshold(gray, 150, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
            mask = cv2.bitwise_not(mask)
            mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((9, 9), np.uint8))

            result = cv2.cvtColor(img, cv2.COLOR_BGR2BGRA)
            result[:, :, 3] = mask

            return result
        except Exception:
            return img
