###################################################
#            M A I N   S O F T W A R E            #
#  П Р О Г Р А М М Н О Е   О Б Е С П Е Ч Е Н И Е  #
###################################################

# 06.07.2024. Code version 5.
# Developed by Zernov.
#
# Latency oriented pipeline. Every stage runs in its own thread and only ever
# touches the newest frame, so a slow stage can never drag the others down:
#
#   capture --> eye buffers (1440x1440, pre-allocated)
#            \-> tracking thread (MediaPipe on a downscaled copy) --> landmarks
#   render (compose + barrel remap) --> triple buffered output --> JPEG encoder
#
# PIL is no longer used inside the frame loop: interface elements are rendered
# once into cached sprites and stamped with in-place OpenCV blits.

import configparser
import datetime
import os
import threading
import time

import cv2
import numpy as np
from flask import Flask, Response

import gui as gui
import perf
import tracking_mp_opt as tracking

EYE_SIZE = 1440
STREAM_WIDTH = 2960

app = Flask(__name__)
config = configparser.ConfigParser()  # создаём объекта парсера
config.read("config.ini")  # читаем конфиг


def opt_bool(section, key, default=False):
    return config.get(section, key, fallback=str(default)).strip().lower() in ("1", "true", "yes", "on")


def opt_int(section, key, default):
    try:
        return int(float(config.get(section, key, fallback=str(default))))
    except ValueError:
        return default


def opt_float(section, key, default):
    try:
        return float(config.get(section, key, fallback=str(default)))
    except ValueError:
        return default


logfilename = "logs/log_" + datetime.datetime.now().strftime("%d.%m.%Y_%H.%M") + ".txt"


def logger(text, mess_lvl="Undefined"):
    timestamp = datetime.datetime.now().strftime("%d-%m-%Y %H:%M")
    try:
        os.makedirs("logs", exist_ok=True)
        with open(logfilename, 'a', encoding="utf-8") as f:
            f.write('\n' + timestamp + " [" + mess_lvl + "] " + text)
    except OSError:
        pass


# Barrel distortion parameters (same optical model as before).
distCoeff = np.zeros((4, 1), np.float64)
distCoeff[0, 0] = 5.0e-5
distCoeff[1, 0] = 0
distCoeff[2, 0] = 0
distCoeff[3, 0] = 0

cam = np.eye(3, dtype=np.float32)
cam[0, 2] = EYE_SIZE / 2.0
cam[1, 2] = EYE_SIZE / 2.0
cam[0, 0] = 10.
cam[1, 1] = 10.


class Pipeline:

    def __init__(self):
        self.stop = threading.Event()

        # ---- tuning ([Performance] in config.ini)
        self.barrel = opt_bool("Options", "barrel_distortion", True)
        self.rotate_image = opt_bool("Camera", "rotate_image", False)
        self.render_fps = opt_float("Performance", "render_fps", 60.0)
        self.stream_fps = opt_float("Performance", "stream_fps", 30.0)
        self.jpeg_quality = opt_int("Performance", "jpeg_quality", 80)
        self.inference_size = opt_int("Performance", "inference_size", 640)
        self.record = opt_bool("Options", "video_recording", False)
        self.xdegrees = 15

        # ---- frame buffers, allocated once and reused until the process ends
        shape = (EYE_SIZE, EYE_SIZE, 3)
        self.left_actual = np.zeros(shape, np.uint8)
        self.right_actual = np.zeros(shape, np.uint8)
        self.left_scratch = np.zeros(shape, np.uint8)
        self.right_scratch = np.zeros(shape, np.uint8)
        # triple buffering: the encoder may still read a frame while the next
        # ones are being rendered, so two more buffers are always in flight
        self.left_out = [np.zeros(shape, np.uint8) for _ in range(3)]
        self.right_out = [np.zeros(shape, np.uint8) for _ in range(3)]
        self._out_idx = 0
        self.stack = np.zeros((EYE_SIZE, STREAM_WIDTH, 3), np.uint8)

        self.undistorter = perf.Undistorter(
            cam, distCoeff, (EYE_SIZE, EYE_SIZE),
            cv2.INTER_NEAREST if opt_bool("Performance", "remap_nearest", False) else cv2.INTER_LINEAR,
        ) if self.barrel else None

        # ---- stages
        self.detector = tracking.controller(
            inference_size=self.inference_size,
            min_cutoff=opt_float("Performance", "smoothing_min_cutoff", 1.0),
            beta=opt_float("Performance", "smoothing_beta", 0.007),
            prediction_horizon=opt_float("Performance", "prediction_horizon", 0.05),
        )
        self.gui = gui.gui_machine()
        self.cam_slot = perf.FrameSlot((self.left_actual, self.right_actual))

        self._frame_lock = threading.Lock()
        self._frames = (self.left_out[0], self.right_out[0], 0)
        self._jpeg_lock = threading.Lock()
        self._jpeg = None

        self.mode = "camera_off"
        self.cap = None
        self.cap_right = None
        self.writer = None

    # ------------------------------------------------------------------ camera
    def open_camera(self):
        self.mode = config["Camera"]["mode"]
        if self.mode == "ps5camera":
            logger("Выбрана PS5 камера.", "Debug")
            self.cap = cv2.VideoCapture(int(config["Camera"]["ps5camera_id"]), cv2.CAP_DSHOW)
            self.cap.set(cv2.CAP_PROP_FRAME_WIDTH, 3840)
            self.cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 1080)
        elif self.mode == "2camera":
            logger("Выбран режим двух камер.", "Debug")
            self.cap = cv2.VideoCapture(int(config["Camera"]["first_camera_id"]), cv2.CAP_DSHOW)
            self.cap.set(cv2.CAP_PROP_FRAME_WIDTH, int(config["Camera"]["resolution_w"]))
            self.cap.set(cv2.CAP_PROP_FRAME_HEIGHT, int(config["Camera"]["resolution_h"]))
            self.cap_right = cv2.VideoCapture(int(config["Camera"]["second_camera_id"]), cv2.CAP_DSHOW)
            self.cap_right.set(cv2.CAP_PROP_FRAME_WIDTH, int(config["Camera"]["resolution_w"]))
            self.cap_right.set(cv2.CAP_PROP_FRAME_HEIGHT, int(config["Camera"]["resolution_h"]))
        elif self.mode == "1camera":
            logger("Выбран режим одной камеры.", "Debug")
            self.cap = cv2.VideoCapture(0, cv2.CAP_DSHOW)
            self.cap.set(cv2.CAP_PROP_FRAME_WIDTH, int(config["Camera"]["resolution_w"]))
            self.cap.set(cv2.CAP_PROP_FRAME_HEIGHT, int(config["Camera"]["resolution_h"]))
        elif self.mode == "ps4camera":
            logger("Выбрана камера PS4.", "Debug")
            self.cap = cv2.VideoCapture(int(config["Camera"]["ps4camera_id"]), cv2.CAP_DSHOW)
            self.cap.set(cv2.CAP_PROP_FRAME_WIDTH, 2560)
            self.cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 800)
            self.cap.set(cv2.CAP_PROP_FPS, 60)
        else:
            logger("Никакая камера не выбрана.", "Debug")
            self.cap = None

        for capture in (self.cap, self.cap_right):
            if capture is not None:
                # keep only one frame in the driver queue -> lower capture latency
                capture.set(cv2.CAP_PROP_BUFFERSIZE, 1)

    def _capture(self):
        """Grab the freshest camera frame and split it into both eye buffers."""
        left, right = self.left_actual, self.right_actual
        idle = 1.0 / 30.0
        failed = False
        while not self.stop.is_set():
            ok = False
            if self.cap is not None:
                if self.mode == "2camera":
                    # grab() first so the stale driver queue is dropped, then decode
                    if self.cap.grab() and self.cap_right.grab():
                        ok_left, frame_left = self.cap.retrieve()
                        ok_right, frame_right = self.cap_right.retrieve()
                        ok = ok_left and ok_right
                        if ok:
                            if self.rotate_image:
                                frame_left = cv2.rotate(frame_left, cv2.ROTATE_180)
                                frame_right = cv2.rotate(frame_right, cv2.ROTATE_180)
                            cv2.resize(frame_left, (EYE_SIZE, EYE_SIZE), dst=left, interpolation=cv2.INTER_LINEAR)
                            cv2.resize(frame_right, (EYE_SIZE, EYE_SIZE), dst=right, interpolation=cv2.INTER_LINEAR)
                elif self.cap.grab():
                    ok, frame = self.cap.retrieve()
                    if ok:
                        if self.rotate_image:
                            frame = cv2.rotate(frame, cv2.ROTATE_180)
                        w = frame.shape[1]
                        if self.mode == "1camera":
                            cv2.resize(frame[:, w // 10 * 2:w // 10 * 8], (EYE_SIZE, EYE_SIZE),
                                       dst=right, interpolation=cv2.INTER_LINEAR)
                            cv2.resize(frame[:, w // 10:w // 10 * 7], (EYE_SIZE, EYE_SIZE),
                                       dst=left, interpolation=cv2.INTER_LINEAR)
                        else:
                            cv2.resize(frame[:, w // 6:w // 2], (EYE_SIZE, EYE_SIZE),
                                       dst=right, interpolation=cv2.INTER_LINEAR)
                            cv2.resize(frame[:, w // 6 * 4 - 100:w - 100], (EYE_SIZE, EYE_SIZE),
                                       dst=left, interpolation=cv2.INTER_LINEAR)

            if ok:
                failed = False
                self.cam_slot.publish((left, right))
                self.detector.submit(left)
                continue

            # no frame: keep the render/stream loops alive at a sane rate
            if not failed:
                if self.cap is not None:
                    cv2.putText(left, "NO IMAGE", (350, 512), cv2.FONT_HERSHEY_SIMPLEX, 4, (255, 255, 255), 3, cv2.LINE_AA)
                    cv2.putText(right, "NO IMAGE", (150, 512), cv2.FONT_HERSHEY_SIMPLEX, 4, (255, 255, 255), 3, cv2.LINE_AA)
                failed = True
            self.cam_slot.publish((left, right))
            time.sleep(idle)

    # ------------------------------------------------------------------ render
    def _compose(self, out, scratch, source, offset):
        """Camera frame + interface sprites + optional barrel remap, in place."""
        target = scratch if self.undistorter is not None else out
        np.copyto(target, source)

        for x, y, premul, inv3 in self.gui.layers:
            perf.blit(target, premul, inv3, x + offset, y)

        outline = self.gui.outline
        if outline is not None:
            cv2.rectangle(target, (int(outline[0][0]) + offset, int(outline[0][1])),
                          (int(outline[1][0]) + offset, int(outline[1][1])), (191, 191, 191), 1)

        if self.undistorter is not None:
            self.undistorter.apply(target, dst=out)

    def _render(self):
        last_seq = -1
        min_dt = 1.0 / self.render_fps if self.render_fps > 0 else 0.0
        while not self.stop.is_set():
            t0 = time.perf_counter()
            frames, seq = self.cam_slot.snapshot()
            if frames is None or seq == last_seq:
                time.sleep(0.001)
                continue
            last_seq = seq
            left, right = frames

            try:
                fingers, distance = self.detector.get_hands()
                if self.interface:
                    self.gui.update(fingers, distance, self.xdegrees, config)
            except SystemExit:  # "Выход" button in the interface
                self.shutdown()

            index = self._out_idx
            self._out_idx = index + 1 if index < 2 else 0
            out_left = self.left_out[index]
            out_right = self.right_out[index]
            self._compose(out_left, self.left_scratch, left, self.gui.offset_left)
            self._compose(out_right, self.right_scratch, right, self.gui.offset_right)

            with self._frame_lock:
                self._frames = (out_left, out_right, seq)

            if self.writer is not None:
                self.writer.write(out_right)

            dt = min_dt - (time.perf_counter() - t0)
            if dt > 0:
                time.sleep(dt)

    # -------------------------------------------------------------- web stream
    def _paste_column(self, dst_x, image):
        x0 = dst_x if dst_x > 0 else 0
        x1 = dst_x + EYE_SIZE
        if x1 > STREAM_WIDTH:
            x1 = STREAM_WIDTH
        if x1 <= x0:
            return
        self.stack[:, x0:x1] = image[:, x0 - dst_x:x1 - dst_x]

    def _assemble(self, left, right):
        """Side-by-side SBS frame for the headset optics."""
        self.stack[:] = 0
        dbe = opt_int("Customize", "distance_between_eyes", 40)
        self._paste_column(abs(dbe - 40), left)
        self._paste_column(EYE_SIZE + dbe, right)

    def _encode(self):
        """Single JPEG encoder shared by every connected client."""
        interval = 1.0 / self.stream_fps if self.stream_fps > 0 else 0.0
        params = [cv2.IMWRITE_JPEG_QUALITY, int(self.jpeg_quality)]
        last_seq = -1
        while not self.stop.is_set():
            t0 = time.perf_counter()
            with self._frame_lock:
                left, right, seq = self._frames
            if seq != last_seq:
                last_seq = seq
                self._assemble(left, right)
                ok, buffer = cv2.imencode('.jpg', self.stack, params)
                if ok:
                    with self._jpeg_lock:
                        self._jpeg = buffer.tobytes()
            dt = interval - (time.perf_counter() - t0)
            if dt > 0:
                time.sleep(dt)

    def mime_stream(self):
        """MJPEG generator; yields the newest encoded frame, never re-encodes."""
        interval = 1.0 / self.stream_fps if self.stream_fps > 0 else 0.0
        while not self.stop.is_set():
            with self._jpeg_lock:
                data = self._jpeg
            if data is not None:
                yield b'--frame\r\nContent-Type: image/jpeg\r\n\r\n' + data + b'\r\n'
            time.sleep(interval)

    # ------------------------------------------------------------------ control
    def start(self):
        self.interface = opt_bool("Options", "active_interface", True)
        logger("Точка входа.", "Debug")
        self.open_camera()

        if self.record:
            os.makedirs("saves/recording", exist_ok=True)
            self.writer = cv2.VideoWriter(
                "saves/recording/recording_" + time.strftime("%d.%m.%Y_%H.%M.%S", time.localtime()) + ".avi",
                cv2.VideoWriter_fourcc(*'DIVX'), 15, (EYE_SIZE, EYE_SIZE))
            logger("Запись видео включена.", "Debug")

        self.detector.start()
        threading.Thread(name='capture', target=self._capture, daemon=True).start()
        threading.Thread(name='render', target=self._render, daemon=True).start()
        threading.Thread(name='encoder', target=self._encode, daemon=True).start()

        if opt_bool("Options", "webserver_active", True):
            logger("Попытка запуска потока ВЕБ-сервера.", "Debug")
            threading.Thread(name='webserver', daemon=True, target=lambda: app.run(
                host="0.0.0.0", port=5000, debug=False, threaded=True, use_reloader=False)).start()

    def shutdown(self):
        self.stop.set()
        self.detector.stop()
        if self.writer is not None:
            self.writer.release()
            self.writer = None
        for capture in (self.cap, self.cap_right):
            if capture is not None:
                capture.release()
        logger("Завершение работы.", "Debug")
        time.sleep(0.2)
        os._exit(0)


pipeline = None


@app.route('/')
def video_feed():
    # Video streaming route. Put this in the src attribute of an img tag
    if pipeline is None:
        return Response(b"no pipeline", mimetype='text/plain')
    return Response(pipeline.mime_stream(), mimetype='multipart/x-mixed-replace; boundary=frame')


if __name__ == '__main__':  # Точка входа
    pipeline = Pipeline()
    pipeline.start()
    try:
        while not pipeline.stop.is_set():
            time.sleep(0.5)
    except KeyboardInterrupt:
        pipeline.shutdown()



