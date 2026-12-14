# actions/vision_gesture.py
# Kaizumi — Full-body computer vision service (FREE, local, no AI API)
#
# Uses Google MediaPipe Tasks (free, on-device, accurate) + OpenCV:
#   - HolisticLandmarker: full-body pose (33 pts) + hands (21 pts ×2) + face mesh
#   - FaceDetector: count people
#   - cv2.QRCodeDetector: read QR / barcodes
#
# Modes (continuous, background thread):
#   gesture   — count fingers, detect gestures (peace, thumbs up, point, fist, open hand)
#   air_mouse — index finger moves the cursor, thumb+index pinch = click
#   volume    — thumb–index pinch distance controls system volume
#   motion    — security mode: frame-diff motion detection
#   posture   — full-body posture reporting (arms up/down, lean, sitting/standing)
#   focus     — warns when hand/head leaves the frame
#
# One-shot actions (return a value, no continuous loop):
#   face_count — how many faces/people in frame
#   qr         — read QR / barcode from camera
#   snapshot   — capture one frame & summarize what's on camera

import time
import math
import threading

import cv2
import numpy as np
from vision.camera_manager import CameraConfig, CameraManager
from vision.object_detector import DetectorConfig, ObjectDetector
from vision.ocr_engine import CodeReader, OCREngine
from vision.face_privacy import FacePrivacyProcessor
from vision.segmentation import ForegroundSegmenter
from vision.understanding import SceneCaptioner, VisualQuestionAnswering
from vision.anomaly_monitor import AnomalyMonitor
from vision.face_recognition import FaceProfileStore, FaceRecognitionEngine
from vision.multimodal import MultimodalVision
from vision.recording import VisionRecorder
from vision.opencv_face_verifier import OpenCVFaceVerifier
from vision.event_store import VisionEventStore

_MP = None  # None=not checked yet, False=unavailable, tuple=available


def _get_mp():
    """Lazily import mediapipe; returns (mp_python, mp_vision, MPImage, MPImageFormat) or None."""
    global _MP
    if _MP is None:
        try:
            from mediapipe.tasks import python as mp_python
            from mediapipe.tasks.python import vision as mp_vision
            from mediapipe import Image as MPImage
            from mediapipe import ImageFormat as MPImageFormat
            _MP = (mp_python, mp_vision, MPImage, MPImageFormat)
        except ImportError:
            _MP = False
    return _MP or None

_PYAUTOGUI = None  # None=not checked yet, False=unavailable, True=available


def _get_pyautogui():
    """Lazily import pyautogui; returns the module or None."""
    global _PYAUTOGUI
    if _PYAUTOGUI is None:
        try:
            import pyautogui
            _PYAUTOGUI = pyautogui
        except ImportError:
            _PYAUTOGUI = False
    return _PYAUTOGUI or None


BASE_DIR = __import__("pathlib").Path(__file__).resolve().parent.parent
MODELS_DIR = BASE_DIR / "models"

MODES = {"gesture", "air_mouse", "volume", "motion", "posture", "objects"}

# ── Landmark indices ──────────────────────────────────────────────────────────
HAND_INDEX_TIP  = 8
HAND_THUMB_TIP  = 4
HAND_THUMB_IP   = 3
HAND_WRIST      = 0
HAND_PINKY_PIP  = 18

POS_SHOULDER_L = 11
POS_SHOULDER_R = 12
POS_ELBOW_L    = 13
POS_ELBOW_R    = 14
POS_WRIST_L    = 15
POS_WRIST_R    = 16
POS_HIP_L      = 23
POS_HIP_R      = 24
POS_NOSE       = 0


def _dist(a, b):
    return math.hypot(a.x - b.x, a.y - b.y)


# (tip, middle joint) for index, middle, ring and pinky.
_FINGER_JOINTS = ((8, 6), (12, 10), (16, 14), (20, 18))


def _hand_size(hand) -> float:
    """Wrist to middle-finger base. Used as the unit of length, so thresholds do
    not depend on how far the hand is from the camera."""
    return max(_dist(hand[HAND_WRIST], hand[9]), 1e-6)


def _finger_states(hand) -> tuple:
    """(thumb, index, middle, ring, pinky) extended flags.

    Distance based, so it works for left and right hands and any hand rotation:
    a straight finger's tip is farther from the wrist than its middle joint, and an
    extended thumb's tip is farther from the pinky base than its own IP joint."""
    wrist = hand[HAND_WRIST]
    fingers = tuple(_dist(hand[tip], wrist) > _dist(hand[pip], wrist) * 1.1
                    for tip, pip in _FINGER_JOINTS)
    thumb = _dist(hand[HAND_THUMB_TIP], hand[17]) > _dist(hand[HAND_THUMB_IP], hand[17]) * 1.05
    return (thumb,) + fingers


def _finger_count(hand) -> int:
    """Counts extended fingers for a MediaPipe hand landmark list."""
    if not hand:
        return 0
    return sum(_finger_states(hand))


def _is_pinch(hand) -> bool:
    """Thumb tip touching index tip, relative to hand size."""
    return _dist(hand[HAND_THUMB_TIP], hand[HAND_INDEX_TIP]) < 0.35 * _hand_size(hand)


def _classify_hand(hand) -> str:
    return _gesture_name(_finger_states(hand), _is_pinch(hand),
                         hand[HAND_INDEX_TIP].y < hand[HAND_WRIST].y)


def _gesture_name(states: tuple, pinch: bool, index_up: bool) -> str:
    """Name for (thumb, index, middle, ring, pinky) extended flags. The names are
    the ones vision/arcade.py reacts to."""
    thumb, index, middle, ring, pinky = states
    fingers = sum(states)
    others = middle or ring or pinky
    if pinch and not others:
        return "pinch / grab"
    if fingers == 0:
        return "fist"
    if fingers == 5:
        return "open hand"
    if index and not others:
        return "pointing" if index_up else "one finger (index)"
    if thumb and fingers == 1:
        return "thumb up"
    if index and middle and not (ring or pinky):
        return "peace sign"
    if fingers == 2:
        return "two fingers"
    if fingers == 3:
        return "three fingers"
    return "four fingers"


class _Stabilizer:
    """Reports a label only after it is seen in `frames` consecutive frames, so a
    single misread frame never reaches the user or a game."""

    def __init__(self, frames: int = 4):
        self.frames = frames
        self._candidate = None
        self._count = 0
        self.stable = None

    def update(self, label):
        if label == self._candidate:
            self._count += 1
        else:
            self._candidate, self._count = label, 1
        if self._count >= self.frames:
            self.stable = label
        return self.stable

    def reset(self):
        self._candidate, self._count, self.stable = None, 0, None


class _AirMouse:
    """Maps the index fingertip to the screen with smoothing, and turns a pinch
    into exactly one click."""

    MARGIN = 0.15        # the central 70% of the camera frame covers the whole screen
    SMOOTHING = 0.35     # 0..1, higher follows the finger faster
    CLICK_GAP_S = 0.4

    def __init__(self):
        self._x = self._y = None
        self._pinched = False
        self._last_click = float("-inf")

    def position(self, x_norm: float, y_norm: float, width: int, height: int):
        def scale(v):
            return min(1.0, max(0.0, (v - self.MARGIN) / (1 - 2 * self.MARGIN)))
        tx = scale(1.0 - x_norm) * (width - 1)   # the camera is mirrored
        ty = scale(y_norm) * (height - 1)
        if self._x is None:
            self._x, self._y = tx, ty
        else:
            self._x += (tx - self._x) * self.SMOOTHING
            self._y += (ty - self._y) * self.SMOOTHING
        return int(round(self._x)), int(round(self._y))

    def click(self, pinch: bool, now: float) -> bool:
        """True once when a pinch starts (not on every frame it is held)."""
        fire = pinch and not self._pinched and now - self._last_click >= self.CLICK_GAP_S
        self._pinched = pinch
        if fire:
            self._last_click = now
        return fire

    def reset(self):
        self._x = self._y = None
        self._pinched = False


def _volume_percent(hand) -> int:
    """Thumb–index spread relative to hand size, mapped to 0..100."""
    r = _dist(hand[HAND_THUMB_TIP], hand[HAND_INDEX_TIP]) / _hand_size(hand)
    return int(round(max(0.0, min(1.0, (r - 0.25) / (1.2 - 0.25))) * 100))


class VisionService:
    """Background-thread camera service with switchable modes."""

    def __init__(self):
        self._lock      = threading.Lock()
        self._running   = False
        self._mode      = "gesture"
        self._thread    = None
        self._cap       = None
        self._camera    = None
        self._player    = None
        self._speak     = None
        self._ts        = 0
        self._last_tell = 0
        self._holistic  = None
        self._faces     = None
        self._prev_gray = None
        self._ready     = threading.Event()
        self._gesture   = _Stabilizer()
        self._announced = None
        self._mouse     = _AirMouse()
        self._volume    = None
        self._volume_ts = 0.0
        self._object_detector = ObjectDetector(
            DetectorConfig(model_path=MODELS_DIR / "yolo11n.pt")
        )
        self._ocr_engine = OCREngine()
        self._code_reader = CodeReader()
        self._privacy_processor = FacePrivacyProcessor()
        self._segmenter = ForegroundSegmenter()
        self._captioner = SceneCaptioner()
        self._vqa = VisualQuestionAnswering()
        self._anomaly_monitor = AnomalyMonitor()
        self._event_store = VisionEventStore(BASE_DIR / "data" / "vision" / "events.db")
        self._face_profiles = FaceProfileStore(BASE_DIR / "data" / "vision" / "face_profiles.json")
        self._face_recognition = FaceRecognitionEngine(self._face_profiles)
        self._opencv_identity = OpenCVFaceVerifier(
            MODELS_DIR / "face_detection_yunet_2023mar.onnx",
            MODELS_DIR / "face_recognition_sface_2021dec.onnx",
            self._face_profiles,
        )
        self._multimodal = MultimodalVision()
        self._recorder = VisionRecorder()

    # ── Setup / control ───────────────────────────────────────────────────────
    def configure(self, player=None, speak=None):
        self._player = player
        self._speak  = speak

    def start(self, mode: str = "gesture") -> str:
        if _get_mp() is None:
            return "MediaPipe is not installed. Run: pip install mediapipe"
        if mode not in MODES:
            return f"Unknown vision mode: {mode}. Use: gesture, air_mouse, volume, motion, posture, objects"
        with self._lock:
            already = self._running
            self._mode = mode
        if not already:
            self._thread = threading.Thread(target=self._loop, daemon=True, name="VisionGestureThread")
            self._thread.start()
            ok = self._ready.wait(timeout=20)
            if not ok:
                return "Camera failed to open, sir."
        return f"Vision mode active: {mode}. Say 'stop vision' when done."

    def stop(self) -> str:
        # Only flag stop; the loop thread owns the capture object and releases
        # it on exit — releasing here races with the loop's read()/release().
        with self._lock:
            self._running = False
        return "Vision stopped, sir."

    @property
    def is_running(self) -> bool:
        return self._running

    def _build_tools(self):
        mp = _get_mp()
        if mp is None:
            return False
        mp_python, mp_vision, MPImage, MPImageFormat = mp
        self._mp_image_factory = MPImage
        self._mp_image_format = MPImageFormat
        base = mp_python.BaseOptions(model_asset_path=str(MODELS_DIR / "holistic_landmarker.task"))
        self._holistic = mp_vision.HolisticLandmarker.create_from_options(
            mp_vision.HolisticLandmarkerOptions(
                base_options=base,
                running_mode=mp_vision.RunningMode.VIDEO,
                min_pose_detection_confidence=0.5,
                min_hand_landmarks_confidence=0.5,
                min_face_landmarks_confidence=0.5,
            )
        )
        self._faces = mp_vision.FaceDetector.create_from_options(
            mp_vision.FaceDetectorOptions(
                base_options=mp_python.BaseOptions(model_asset_path=str(MODELS_DIR / "face_detector.tflite")),
                running_mode=mp_vision.RunningMode.VIDEO,
            )
        )

    # ── Main loop ─────────────────────────────────────────────────────────────
    def _loop(self):
        self._camera = CameraManager(CameraConfig(index=0, width=640, height=480))
        if not self._camera.start():
            print("[VisionGesture] ❌ Camera failed to open")
            with self._lock:
                self._running = False
            self._ready.set()
            return

        try:
            self._build_tools()
        except Exception as e:
            print(f"[VisionGesture] ❌ Model load failed: {e}")
            self._camera.stop()
            self._camera = None
            with self._lock:
                self._running = False
            self._ready.set()
            return

        with self._lock:
            self._running = True
        self._ready.set()
        print("[VisionGesture] ✅ Camera running")

        while self._running:
            packet = self._camera.latest()
            if packet is None or packet.sequence <= self._ts:
                time.sleep(0.02)
                continue
            self._ts = packet.sequence
            if self._player and getattr(self._player, "vision_preview_open", False):
                safe_frame, _ = self._privacy_processor.blur(packet.frame)
                try:
                    self._player.set_vision_frame(safe_frame)
                except Exception:
                    pass
            if self._player and getattr(self._player, "arcade_open", False):
                try:
                    self._player.set_arcade_frame(packet.frame)
                except Exception:
                    pass
            if self._recorder.is_recording:
                safe_frame, _ = self._privacy_processor.blur(packet.frame)
                self._recorder.write(safe_frame)
            with self._lock:
                mode = self._mode
            try:
                self._process(packet.frame, mode, self._ts)
            except Exception as e:
                print(f"[VisionGesture] ⚠️ {e}")
            time.sleep(0.02)

        if self._camera:
            self._camera.stop()
        self._camera = None
        print("[VisionGesture] 🔴 Camera stopped")

    def _process(self, frame, mode: str, ts: int):
        rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
        mp_image = self._mp_image_factory(image_format=self._mp_image_format.SRGB, data=rgb)

        res = self._holistic.detect_for_video(mp_image, ts * 20)
        pose = res.pose_landmarks if res.pose_landmarks else None
        hands = []
        if res.right_hand_landmarks:
            hands.append(res.right_hand_landmarks)
        if res.left_hand_landmarks:
            hands.append(res.left_hand_landmarks)

        if mode == "gesture":
            self._handle_gesture(hands)
        elif mode == "air_mouse":
            self._handle_air_mouse(hands)
        elif mode == "volume":
            self._handle_volume(hands)
        elif mode == "posture":
            self._handle_posture(pose)
        elif mode == "motion":
            self._handle_motion(frame)
        elif mode == "objects":
            self._handle_objects(frame, ts)

    # ── Mode handlers ─────────────────────────────────────────────────────────
    def _tell(self, text: str, cooldown: float = 1.5):
        now = time.time()
        if now - self._last_tell < cooldown:
            return
        self._last_tell = now
        if self._speak:
            try:
                self._speak(text)
            except Exception:
                pass
        if self._player:
            self._player.write_log(f"Vision: {text}")
            try:
                self._player.set_vision_signal(text)
            except Exception:
                pass
        print(f"[VisionGesture] 💬 {text}")

    def _handle_gesture(self, hands):
        if not hands:
            self._gesture.reset()
            self._announced = None
            return
        hand = hands[0]
        name = self._gesture.update(_classify_hand(hand))
        if name is None:
            return
        if name != self._announced:          # announce changes, not every frame
            self._announced = name
            self._tell(f"Gesture detected: {name}.", cooldown=0.5)
        if self._player and hasattr(self._player, "set_arcade_signal"):
            self._player.set_arcade_signal(name, hand[HAND_INDEX_TIP].x)

    def _handle_air_mouse(self, hands):
        pyautogui = _get_pyautogui()
        if not hands or pyautogui is None:
            self._mouse.reset()
            return
        hand = hands[0]
        pinch = _is_pinch(hand)
        scr_w, scr_h = pyautogui.size()
        try:
            if not pinch:                    # hold the cursor still while clicking
                x, y = self._mouse.position(hand[HAND_INDEX_TIP].x, hand[HAND_INDEX_TIP].y,
                                            scr_w, scr_h)
                pyautogui.moveTo(x, y)
            if self._mouse.click(pinch, time.time()):
                pyautogui.click()
                self._tell("Click.", cooldown=0.3)
        except Exception:
            pass

    def _handle_volume(self, hands):
        if not hands:
            return
        pct = _volume_percent(hands[0])
        now = time.time()
        if self._volume is not None and (abs(pct - self._volume) < 3 or now - self._volume_ts < 0.15):
            return
        self._volume, self._volume_ts = pct, now
        try:
            from actions.computer_settings import volume_set
            volume_set(pct)
        except Exception:
            pass
        self._tell(f"Volume {pct}%.", cooldown=3.0)

    def _handle_posture(self, pose):
        if not pose:
            if self._player and hasattr(self._player, "set_arcade_pose"):
                self._player.set_arcade_pose(False, 0.0)
            self._tell("No body detected in frame.", cooldown=5.0)
            return
        nose = pose[POS_NOSE]
        so   = (pose[POS_SHOULDER_L], pose[POS_SHOULDER_R])
        sh_mid = ((so[0].x + so[1].x) / 2, (so[0].y + so[1].y) / 2)
        wrist_top = min(pose[POS_WRIST_L].y, pose[POS_WRIST_R].y)
        shoulder_y = min(so[0].y, so[1].y)

        if wrist_top < shoulder_y - 0.1:
            if self._player and hasattr(self._player, "set_arcade_pose"):
                self._player.set_arcade_pose(True, 0.0)
            self._tell("Arms are raised.", cooldown=4.0)
        elif abs(nose.x - sh_mid[0]) > 0.12:
            if self._player and hasattr(self._player, "set_arcade_pose"):
                self._player.set_arcade_pose(False, abs(nose.x - sh_mid[0]))
            self._tell("Leaning to the side.", cooldown=4.0)
        else:
            if self._player and hasattr(self._player, "set_arcade_pose"):
                self._player.set_arcade_pose(False, 0.0)
            self._tell("Body detected, neutral posture.", cooldown=8.0)

    def _handle_motion(self, frame):
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        gray = cv2.GaussianBlur(gray, (21, 21), 0)
        if self._prev_gray is None:
            self._prev_gray = gray
            return
        diff = cv2.absdiff(self._prev_gray, gray)
        self._prev_gray = gray
        thresh = cv2.threshold(diff, 25, 255, cv2.THRESH_BINARY)[1]
        motion_pct = (thresh > 0).mean()
        if motion_pct > 0.15:
            self._tell(f"Motion detected, sir. Coverage {motion_pct * 100:.0f}%.", cooldown=3.0)

    def _handle_objects(self, frame, ts):
        events = self._object_detector.detect(frame, timestamp=time.time())
        if events:
            anomalies = self._anomaly_monitor.observe(events)
            self._event_store.add_many(events + anomalies)
            counts = {}
            for event in events:
                counts[event.label] = counts.get(event.label, 0) + 1
            summary = ", ".join(f"{count} {label}" for label, count in counts.items())
            self._tell(f"Objects detected: {summary}.", cooldown=2.0)
            if anomalies:
                self._tell("Anomaly detected: scene changed.", cooldown=4.0)
            if self._player and hasattr(self._player, "set_vision_detections"):
                self._player.set_vision_detections(events)
                self._player.set_vision_signal(self._captioner.caption(events))
        elif self._object_detector.error and self._player and hasattr(self._player, "set_vision_signal"):
            self._player.set_vision_signal("OBJECT DETECTION: " + self._object_detector.error)

    # ── One-shot actions ──────────────────────────────────────────────────────
    def _open_camera(self):
        cap = cv2.VideoCapture(0, cv2.CAP_DSHOW)
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, 640)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 480)
        return cap

    def face_count(self) -> str:
        mp = _get_mp()
        if mp is None:
            return "MediaPipe is not installed, sir."
        mp_python, mp_vision, MPImage, MPImageFormat = mp
        try:
            det = mp_vision.FaceDetector.create_from_options(
                mp_vision.FaceDetectorOptions(
                    base_options=mp_python.BaseOptions(model_asset_path=str(MODELS_DIR / "face_detector.tflite")),
                    running_mode=mp_vision.RunningMode.IMAGE,
                )
            )
            cap = self._open_camera()
            n_faces = 0
            for _ in range(8):
                ok, frame = cap.read()
                if not ok:
                    continue
                rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
                mp_image = MPImage(image_format=MPImageFormat.SRGB, data=rgb)
                res = det.detect(mp_image)
                if res.detections:
                    n_faces = max(n_faces, len(res.detections))
                time.sleep(0.05)
            cap.release()
            return f"I see {n_faces} person(s) in front of the camera, sir."
        except Exception as e:
            return f"Face detection failed: {e}"

    def read_qr(self) -> str:
        try:
            cap = self._open_camera()
            qd = cv2.QRCodeDetector()
            for _ in range(15):
                ok, frame = cap.read()
                if not ok:
                    continue
                data, *_ = qd.detectAndDecode(frame)
                if data:
                    cap.release()
                    return f"QR code read: {data[:150]}"
                time.sleep(0.05)
            cap.release()
            return "I couldn't find a QR code, sir. Make sure it's fully visible."
        except Exception as e:
            return f"QR reading failed: {e}"

    def read_text(self) -> str:
        """Capture one frame and return readable text, if OCR is available."""
        try:
            cap = self._open_camera()
            for _ in range(5):
                cap.read()
            ok, frame = cap.read()
            cap.release()
            if not ok:
                return "Could not capture camera frame, sir."
            events = self._ocr_engine.extract(frame)
            if not events:
                return self._ocr_engine.error or "I couldn't find readable text, sir."
            text = " ".join(event.label for event in events)
            return f"I can read: {text[:1000]}"
        except Exception as e:
            return f"OCR failed: {e}"

    def remove_background_snapshot(self) -> str:
        """Capture a frame, remove its background, and save a PNG artifact."""
        try:
            cap = self._open_camera()
            for _ in range(5):
                cap.read()
            ok, frame = cap.read()
            cap.release()
            if not ok:
                return "Could not capture camera frame, sir."
            output = self._segmenter.remove_background(frame, transparent=True)
            if output is None:
                return self._segmenter.error or "Background removal failed, sir."
            out_dir = BASE_DIR / "data" / "vision"
            out_dir.mkdir(parents=True, exist_ok=True)
            path = out_dir / f"foreground_{int(time.time())}.png"
            cv2.imwrite(str(path), output)
            return f"Background removed. Saved transparent image to {path}."
        except Exception as e:
            return f"Background removal failed: {e}"

    def describe_scene(self, question: str = "") -> str:
        """Capture one frame and answer from local detector/OCR evidence."""
        try:
            cap = self._open_camera()
            for _ in range(5):
                cap.read()
            ok, frame = cap.read()
            cap.release()
            if not ok:
                return "Could not capture camera frame, sir."
            events = self._object_detector.detect(frame, timestamp=time.time())
            events.extend(self._ocr_engine.extract(frame))
            events.extend(self._privacy_processor.detect(frame))
            if question:
                return self._vqa.answer(question, events)
            return self._captioner.caption(events)
        except Exception as e:
            return f"Scene understanding failed: {e}"

    def _capture_frame(self):
        frames = self._capture_frames(1)
        return frames[-1] if frames else None

    def _capture_frames(self, count: int = 5):
        cap = self._open_camera()
        for _ in range(5):
            cap.read()
        frames = []
        for _ in range(max(1, count)):
            ok, frame = cap.read()
            if ok:
                frames.append(frame)
            time.sleep(0.04)
        cap.release()
        return frames

    def register_face(self, name: str) -> str:
        if not str(name).strip():
            return "Please provide a profile name, for example: register my face as Doniyor."
        frame = self._capture_frame()
        if self._opencv_identity.load():
            if self._opencv_identity.enroll(name, frame):
                return f"Face profile registered for {name} using local OpenCV verification."
            return self._opencv_identity.error or "Face registration failed, sir."
        embedding = self._face_recognition.embedding_from_frame(frame)
        if embedding is None:
            return self._face_recognition.error or "Face registration is unavailable, sir."
        self._face_profiles.add(name, embedding)
        return f"Face profile registered for {name}."

    def identify_face(self) -> str:
        if self._opencv_identity.load():
            best = (False, None, None)
            for frame in self._capture_frames(5):
                result = self._opencv_identity.verify(frame)
                if result[2] is not None and (best[2] is None or result[2] > best[2]):
                    best = result
                if result[0]:
                    return f"Identity verified: {result[1]} (match {result[2]:.2f}), sir."
            if best[1] is not None:
                return f"Identity verification failed: best match {best[1]} scored {best[2]:.2f}, sir."
            return "Identity verification failed: face not recognized, sir."
        frame = self._capture_frame()
        embedding = self._face_recognition.embedding_from_frame(frame)
        if embedding is None:
            return self._face_recognition.error or "Face recognition is unavailable, sir."
        name = self._face_recognition.identify(embedding)
        return f"I recognize {name}, sir." if name else "Unknown face, sir."

    def ask_multimodal(self, question: str = "Describe this scene.") -> str:
        frame = self._capture_frame()
        return self._multimodal.ask(frame, question)

    def start_recording(self) -> str:
        if not self._running or not self._camera:
            return "Start a vision camera mode before recording, sir."
        packet = self._camera.latest()
        if packet is None:
            return "Camera has not produced a frame yet, sir."
        height, width = packet.frame.shape[:2]
        path = self._recorder.start(VisionRecorder.default_path(BASE_DIR), (width, height))
        return f"Privacy-safe recording started: {path}"

    def stop_recording(self) -> str:
        path = self._recorder.stop()
        return f"Recording saved: {path}" if path else "No recording is active, sir."

    def snapshot(self, question: str = "") -> str:
        mp = _get_mp()
        if mp is None:
            return "MediaPipe is not installed, sir."
        mp_python, mp_vision, MPImage, MPImageFormat = mp
        try:
            det = mp_vision.HolisticLandmarker.create_from_options(
                mp_vision.HolisticLandmarkerOptions(
                    base_options=mp_python.BaseOptions(model_asset_path=str(MODELS_DIR / "holistic_landmarker.task")),
                    running_mode=mp_vision.RunningMode.IMAGE,
                    min_pose_detection_confidence=0.5,
                )
            )
            cap = self._open_camera()
            for _ in range(5):
                cap.read()
            ok, frame = cap.read()
            cap.release()
            if not ok:
                return "Could not capture camera frame, sir."
            rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
            mp_image = MPImage(image_format=MPImageFormat.SRGB, data=rgb)
            res = det.detect(mp_image)
            pose  = res.pose_landmarks if res.pose_landmarks else None
            hands = []
            if res.right_hand_landmarks:
                hands.append(res.right_hand_landmarks)
            if res.left_hand_landmarks:
                hands.append(res.left_hand_landmarks)
            desc = []
            if pose:
                desc.append("a person is in frame")
            else:
                desc.append("no person detected")
            if hands:
                n_hands = len(hands)
                n_fingers = sum(_finger_count(h) for h in hands)
                desc.append(f"{n_hands} hand(s), {n_fingers} fingers visible")
            return "On camera: " + ", ".join(desc) + "."
        except Exception as e:
            return f"Snapshot failed: {e}"


_service = VisionService()


def vision_gesture(
    parameters: dict,
    response=None,
    player=None,
    session_memory=None,
    speak=None,
) -> str:
    """Control the full-body vision service.
    action: start | stop | record_start | record_stop | face_count | qr | ocr | background_remove | describe | vqa | register_face | identify_face | multimodal | snapshot | status
    mode (for start): gesture | air_mouse | volume | motion | posture | focus"""
    params     = parameters or {}
    action     = str(params.get("action", "status")).lower().strip()
    mode       = str(params.get("mode", "gesture")).lower().strip()

    _service.configure(player=player, speak=speak)

    if action == "start":
        return _service.start(mode)
    if action == "stop":
        return _service.stop()
    if action in ("record_start", "start_recording"):
        return _service.start_recording()
    if action in ("record_stop", "stop_recording"):
        return _service.stop_recording()
    if action == "face_count":
        return _service.face_count()
    if action == "qr":
        return _service.read_qr()
    if action in ("ocr", "read_text", "text"):
        return _service.read_text()
    if action in ("background_remove", "remove_background", "cutout"):
        return _service.remove_background_snapshot()
    if action in ("describe", "caption", "scene"):
        return _service.describe_scene()
    if action in ("vqa", "ask_scene", "visual_question"):
        return _service.describe_scene(str(params.get("text", "")))
    if action in ("register_face", "enroll_face"):
        name = params.get("name") or params.get("text") or params.get("person") or ""
        return _service.register_face(str(name))
    if action in ("identify_face", "recognize_face", "verify_identity"):
        return _service.identify_face()
    if action in ("multimodal", "vision_ai"):
        return _service.ask_multimodal(str(params.get("text", "Describe this scene.")))
    if action == "snapshot":
        return _service.snapshot(params.get("text", ""))
    if action in ("status", "info"):
        running = _service.is_running
        with _service._lock:
            mode = _service._mode
        return f"Vision service is {'active' if running else 'stopped'} (mode: {mode})."
    return f"Unknown vision action: {action}, sir. Use start | stop | face_count | qr | snapshot | status"
