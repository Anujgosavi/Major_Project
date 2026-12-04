"""
Flask API Server for AI Ergonomics Monitor.
Provides REST & SSE endpoints to control the vision pipeline from the React frontend.
"""

import atexit
import argparse
import asyncio
import datetime
import json
import math
import os
import signal
import sys
import threading
import time
import uuid
from pathlib import Path

import cv2
import numpy as np
from aiortc import RTCPeerConnection, RTCSessionDescription, VideoStreamTrack
from av import VideoFrame
from flask import Flask, Response, jsonify, request, send_file, send_from_directory, g, stream_with_context
from flask_cors import CORS


def _safe_float(val, default=0.0, ndigits=1):
    try:
        if val is None:
            return default
        f = float(val)
        if math.isnan(f) or math.isinf(f):
            return default
        return round(f, ndigits)
    except (TypeError, ValueError):
        return default


def sanitize_for_json(obj):
    if isinstance(obj, float):
        if math.isnan(obj) or math.isinf(obj):
            return 0.0
        return obj
    elif isinstance(obj, dict):
        return {k: sanitize_for_json(v) for k, v in obj.items()}
    elif isinstance(obj, list):
        return [sanitize_for_json(item) for item in obj]
    return obj


# Ensure Major_Project root is in sys.path before package imports
_THIS_FILE = Path(__file__).resolve()
_PROJECT_ROOT = _THIS_FILE.parent.parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from backend.paths import PROJECT_ROOT, REPORTS_DIR, LOGS_DIR, FRONTEND_BUILD_DIR

from dotenv import load_dotenv
load_dotenv(PROJECT_ROOT / ".env")
load_dotenv()

from backend.vision.pipeline import (
    FrontCameraPipeline,
    get_shared_landmarkers,
    close_shared_landmarkers,
)
from backend.safety.engine import SafetyEngine
from backend.app.annotator import annotate_frame, VIOLATION_LABELS, WELLNESS_LABELS
from backend.app.notifier import PostureNotifier
from backend.app.reporter import SessionReporter
from backend.telemetry.logger import TelemetryLogger
from backend.auth.routes import auth_bp, require_auth
from backend.auth.auth_utils import verify_token
from backend.db.mongo import sessions_col, get_fs
from backend.api.sessions_routes import sessions_bp

app = Flask(
    __name__,
    static_folder=str(FRONTEND_BUILD_DIR / "static"),
    static_url_path="/static"
)
CORS(app, supports_credentials=True)

# Register Blueprints
app.register_blueprint(auth_bp, url_prefix='/api/auth')
app.register_blueprint(sessions_bp, url_prefix='/api/sessions')


# ---------------------------------------------------------------------------
# Shared State
# ---------------------------------------------------------------------------
class MonitorState:
    def __init__(self):
        self.running = False
        self.paused = False
        self.stopping = False
        self.lock = threading.Lock()
        self.thread = None
        self.latest_frame = None
        self.frame_lock = threading.Lock()
        self.stop_event = threading.Event()
        self.status_cond = threading.Condition()
        self.stats_seq = 0

        # Streaming & UI preferences
        self.camera_index = 0
        self.annotate_stream = False
        self.show_measurements = False

        # Pause tracking
        self.pause_started_at = None
        self.total_paused_sec = 0.0

        # Session stats & summary exposed to the frontend
        self.session_stats = {}
        self.last_session_summary = None
        self.pdf_path = None
        self.pdf_generating = False
        self.active_pdf_jobs = set()
        self.latest_pdf_session_id = None

        # Alerts
        self.rule_20_active = False
        self.water_active = False
        self.last_break_time = 0.0
        self.last_water_time = 0.0

        # Current session identity
        self.user_id = None
        self.session_id = None
        self.latest_frame_time = 0.0

    def notify_update(self):
        with self.status_cond:
            self.stats_seq += 1
            self.status_cond.notify_all()

    def build_status_payload(self):
        return sanitize_for_json({
            "running": self.running,
            "paused": self.paused,
            "stopping": self.stopping,
            "pdf_generating": self.pdf_generating,
            "pdf_path": self.pdf_path,
            "session_id": self.session_id,
            "camera_index": self.camera_index,
            "annotate_stream": self.annotate_stream,
            "show_measurements": self.show_measurements,
            "stats": self.session_stats,
            "last_session_summary": self.last_session_summary,
        })


state = MonitorState()


# ---------------------------------------------------------------------------
# WebRTC Loop and Track
# ---------------------------------------------------------------------------
webrtc_loop = asyncio.new_event_loop()


def _run_webrtc_loop(loop):
    asyncio.set_event_loop(loop)
    loop.run_forever()


threading.Thread(target=_run_webrtc_loop, args=(webrtc_loop,), daemon=True).start()

pcs = set()


def _close_all_pcs_async():
    async def _close_pcs():
        coros = [pc.close() for pc in list(pcs)]
        pcs.clear()
        if coros:
            await asyncio.gather(*coros, return_exceptions=True)

    try:
        asyncio.run_coroutine_threadsafe(_close_pcs(), webrtc_loop)
    except Exception as e:
        print(f"[!] Warning: closing WebRTC pcs failed: {e}")


class MonitorVideoTrack(VideoStreamTrack):
    def __init__(self):
        super().__init__()

    async def recv(self):
        pts, time_base = await self.next_timestamp()

        frame = None
        while True:
            if not state.running and state.latest_frame is None:
                frame = np.zeros((480, 640, 3), dtype=np.uint8)
                break
            with state.frame_lock:
                if state.latest_frame is not None:
                    frame = state.latest_frame.copy()
                    break
            await asyncio.sleep(0.005)

        video_frame = VideoFrame.from_ndarray(frame, format="bgr24")
        video_frame.pts = pts
        video_frame.time_base = time_base
        return video_frame


def _open_camera(cam_index: int, allow_fallback: bool = True):
    if sys.platform.startswith('win'):
        cap = cv2.VideoCapture(cam_index, cv2.CAP_DSHOW)
        if allow_fallback and not cap.isOpened():
            cap.release()
            cap = cv2.VideoCapture(cam_index)
    else:
        cap = cv2.VideoCapture(cam_index)
    return cap


def _build_active_reasons(result: dict, decision: dict):
    """Build concise, human-readable feedback items for live frontend pills."""
    reasons = []
    details = []
    seen = set()

    for code in decision.get("reasons", []):
        label = VIOLATION_LABELS.get(code, code.replace("_", " ").title())
        if label not in seen:
            seen.add(label)
            severity = "danger" if "non_safe" in code or "too_" in code else "warning"
            reasons.append(label)
            details.append({"code": code, "label": label, "kind": "posture", "severity": severity})

    b_strain = result.get("brightness_strain", "ok")
    if b_strain and b_strain != "ok":
        label = WELLNESS_LABELS.get(b_strain, b_strain.replace("_", " ").title())
        if label not in seen:
            seen.add(label)
            reasons.append(label)
            details.append({"code": b_strain, "label": label, "kind": "wellness", "severity": "warning"})

    if result.get("squint_warning"):
        label = WELLNESS_LABELS["squint"]
        if label not in seen:
            seen.add(label)
            reasons.append(label)
            details.append({"code": "squint", "label": label, "kind": "wellness", "severity": "warning"})

    if result.get("gaze_fixation_warning"):
        label = WELLNESS_LABELS["gaze_fixation"]
        if label not in seen:
            seen.add(label)
            reasons.append(label)
            details.append({"code": "gaze_fixation", "label": label, "kind": "wellness", "severity": "info"})

    if result.get("forward_lean_warning"):
        label = WELLNESS_LABELS["forward_lean"]
        if label not in seen:
            seen.add(label)
            reasons.append(label)
            details.append({"code": "forward_lean", "label": label, "kind": "posture", "severity": "warning"})

    blink_rate = _safe_float(result.get("blink_rate_per_min"), 0.0, 1)
    if 0 < blink_rate < 12.0:
        label = WELLNESS_LABELS["low_blink_rate"]
        if label not in seen:
            seen.add(label)
            reasons.append(label)
            details.append({"code": "low_blink_rate", "label": label, "kind": "wellness", "severity": "info"})

    return reasons, details


def _finalize_session_async(run_session_id, run_user_id, records_snapshot):
    """
    Background worker that generates the Gemini AI PDF report and uploads to GridFS
    without blocking camera release or New Session restarts.
    """
    print(f"\n[..] [Async PDF] Generating Gemini AI & PDF Report for session {run_session_id}...")
    pdf_gridfs_id = None
    local_pdf_path = None
    try:
        from backend.generate_ai_pdf_report import generate_pdf_report
        pdf_path_obj = generate_pdf_report(
            telemetry_path=LOGS_DIR / "last_session.json",
            output_pdf="Ergonomic_Report.pdf",
            output_dir=REPORTS_DIR,
            records=records_snapshot if records_snapshot else None,
        )
        if pdf_path_obj and pdf_path_obj.exists():
            local_pdf_path = str(pdf_path_obj)
            print(f"[+] [Async PDF] Saved to: {local_pdf_path}")
            try:
                fs = get_fs()
                with open(pdf_path_obj, "rb") as pdf_file:
                    pdf_gridfs_id = fs.put(
                        pdf_file.read(),
                        filename=f"report_{run_session_id or 'session'}.pdf",
                        content_type="application/pdf",
                        session_id=run_session_id,
                        user_id=run_user_id,
                        created_at=datetime.datetime.utcnow(),
                    )
                print(f"[+] [Async PDF] Stored in GridFS id: {pdf_gridfs_id}")
            except Exception as gfs_err:
                print(f"[!] Warning: GridFS upload failed: {gfs_err}")
    except Exception as e:
        print(f"[!] [Async PDF] Generation error: {e}")

    if run_session_id and pdf_gridfs_id:
        try:
            from bson import ObjectId
            sessions_col().update_one(
                {"_id": ObjectId(run_session_id)},
                {"$set": {"pdf_gridfs_id": str(pdf_gridfs_id)}}
            )
            print(f"[+] [Async PDF] Attached GridFS PDF to session {run_session_id}.")
        except Exception as s_err:
            print(f"[!] Warning: Failed to attach PDF to MongoDB session: {s_err}")

    job_key = run_session_id or "__local__"
    with state.lock:
        state.active_pdf_jobs.discard(job_key)
        state.pdf_generating = len(state.active_pdf_jobs) > 0
        if local_pdf_path and (state.latest_pdf_session_id == run_session_id or not state.running):
            state.pdf_path = local_pdf_path
    state.notify_update()
    print(f"[+] [Async PDF] Worker complete for session {run_session_id}.")


def _monitor_loop(run_session_id, run_user_id, cam_index):
    """Background thread that runs the vision pipeline using pre-loaded MediaPipe models."""
    print("=" * 65)
    print(f"  AI Ergonomics — Vision Pipeline Starting (cam={cam_index}, session={run_session_id})")
    print("=" * 65)

    pipeline = FrontCameraPipeline(use_shared_models=True)
    safety_engine = SafetyEngine(reference_profile=pipeline.reference)
    notifier = PostureNotifier(enabled=True)
    reporter = SessionReporter()
    telemetry_logger = TelemetryLogger(
        session_id=run_session_id,
        user_id=run_user_id,
    )

    cap = _open_camera(cam_index)
    if not cap.isOpened():
        print(f"[!] Error: Unable to open webcam index {cam_index}.")
        pipeline.close()
        with state.lock:
            if state.session_id == run_session_id:
                state.running = False
                state.paused = False
                state.stopping = False
        state.notify_update()
        return

    cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
    cap.set(cv2.CAP_PROP_FRAME_WIDTH, 640)
    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 480)
    cap.set(cv2.CAP_PROP_FPS, 30)

    start_time = time.time()
    frame_count = 0
    last_sse_emit = 0.0

    with state.lock:
        state.last_break_time = start_time
        state.last_water_time = start_time
        state.rule_20_active = False
        state.water_active = False
        state.paused = False
        state.pause_started_at = None
        state.total_paused_sec = 0.0

    print("[+] Vision pipeline running with pre-loaded models & SSE streaming...")
    state.notify_update()

    try:
        while not state.stop_event.is_set() and cap.isOpened():
            # Pause handling: keep camera buffer clear but skip inference & timers
            if state.paused:
                if cap.isOpened():
                    cap.grab()
                time.sleep(0.1)
                continue

            grabbed = False
            for _ in range(2):
                if not cap.grab():
                    break
                grabbed = True
            if not grabbed:
                break
            ret, frame = cap.retrieve()
            if not ret or frame is None:
                ret, frame = cap.read()

            if not ret or frame is None:
                break

            frame_count += 1
            current_time = time.time()
            frame = cv2.flip(frame, 1)

            # Process vision pipeline
            t0 = time.perf_counter()
            result = pipeline.process_frame(frame, timestamp=current_time)
            inference_ms = (time.perf_counter() - t0) * 1000.0

            decision = safety_engine.evaluate(result)
            reporter.update(result, decision)
            telemetry_logger.log_frame(result, decision)

            # Audio / Desktop notifications
            if decision.get("final_status") == "NON-SAFE" and decision.get("persisted_duration", 0) >= 10.0:
                notifier.notify_non_safe(
                    duration_sec=decision.get("persisted_duration", 10.0),
                    reasons=decision.get("reasons", []),
                    timestamp=current_time
                )

            b_strain = result.get("brightness_strain", "ok")
            if b_strain != "ok":
                notifier.notify_brightness(b_strain, timestamp=current_time)

            # 20-20-20 Rule (Demo: 2 min interval, 1 min break)
            time_since_break = current_time - state.last_break_time
            if time_since_break >= 120.0:
                if not state.rule_20_active:
                    with state.lock:
                        state.rule_20_active = True
                    notifier.notify_20_20_20(timestamp=current_time)
            if state.rule_20_active and (time_since_break >= 180.0):
                with state.lock:
                    state.rule_20_active = False
                    state.last_break_time = current_time

            rem_sec = max(0, int(120.0 - time_since_break))
            countdown_str = f"{rem_sec // 60:02d}:{rem_sec % 60:02d}"

            # Water Reminder (45 mins interval, 1 min active)
            time_since_water = current_time - state.last_water_time
            if time_since_water >= 2700.0:
                if not state.water_active:
                    with state.lock:
                        state.water_active = True
                    notifier.notify_water()
            if state.water_active and (time_since_water >= 2760.0):
                with state.lock:
                    state.water_active = False
                    state.last_water_time = current_time

            # Optional OpenCV frame annotation (disabled by default for React UI performance)
            if state.annotate_stream or state.show_measurements:
                out_frame = annotate_frame(
                    frame,
                    result,
                    decision,
                    inference_ms=inference_ms,
                    rule_20_20_20_active=state.rule_20_active,
                    countdown_str=countdown_str,
                    show_measurements=state.show_measurements,
                )
            else:
                out_frame = frame

            # UI alerts & human-readable violation reasons
            ui_alerts = []
            if state.rule_20_active:
                ui_alerts.append("BREAK")
            if state.water_active:
                ui_alerts.append("WATER")

            active_reasons, active_reason_details = _build_active_reasons(result, decision)

            with state.frame_lock:
                state.latest_frame = out_frame.copy()
                state.latest_frame_time = current_time

            elapsed = max(0.0, (current_time - start_time) - state.total_paused_sec)
            prev_status = state.session_stats.get("status")
            prev_alerts = state.session_stats.get("active_alerts")
            prev_reasons = state.session_stats.get("active_reasons")

            blink_raw = result.get("blink_count") or 0
            total_blinks = 0 if (isinstance(blink_raw, float) and math.isnan(blink_raw)) else int(blink_raw)

            new_stats = {
                "frame_count": frame_count,
                "elapsed_sec": _safe_float(elapsed, 0.0, 1),
                "paused": state.paused,
                "status": decision.get("final_status", "UNKNOWN"),
                "distance_cm": _safe_float(result.get("estimated_distance_cm"), 0.0, 1),
                "pitch_deg": _safe_float(result.get("head_pitch_deg"), 0.0, 1),
                "yaw_deg": _safe_float(result.get("head_yaw_deg"), 0.0, 1),
                "shoulder_deg": _safe_float(result.get("shoulder_tilt_deg"), 0.0, 1),
                "eye_open": _safe_float(result.get("mean_eye_open_ratio"), 0.0, 3),
                "total_blinks": total_blinks,
                "blink_rate": _safe_float(result.get("blink_rate_per_min"), 0.0, 1),
                "slouch_ratio": _safe_float(result.get("slouch_ratio"), 0.0, 2),
                "countdown": countdown_str,
                "inference_ms": _safe_float(inference_ms, 0.0, 1),
                "stream_age_ms": _safe_float((time.time() - state.latest_frame_time) * 1000.0, 0.0, 1),
                "active_alerts": ui_alerts,
                "active_reasons": active_reasons,
                "active_reason_details": active_reason_details,
            }
            state.session_stats = new_stats

            # Emit SSE immediately on status/alert/reason changes, or at ~5 Hz for smooth live metrics
            changed = (
                new_stats["status"] != prev_status
                or new_stats["active_alerts"] != prev_alerts
                or new_stats["active_reasons"] != prev_reasons
            )
            if changed or (current_time - last_sse_emit) >= 0.2:
                last_sse_emit = current_time
                state.notify_update()

            if frame_count % 30 == 0:
                dist_str = f"{result.get('estimated_distance_cm', 0):.1f}cm" if result.get('face_detected') else "N/A"
                print(f"Frame {frame_count:4d} | Status: {decision['final_status']:<8} | Dist: {dist_str}")

    finally:
        # Step 1: Release hardware camera and reset pipeline state immediately
        cap.release()
        pipeline.close()
        telemetry_summary = telemetry_logger.close()
        records_snapshot = telemetry_logger.get_records()

        with state.frame_lock:
            state.latest_frame = None

        now_ts = time.time()
        with state.lock:
            paused_extra = 0.0
            if state.paused and state.pause_started_at is not None:
                paused_extra = max(0.0, now_ts - state.pause_started_at)
            final_paused = state.total_paused_sec + paused_extra
            elapsed = max(0.0, (now_ts - start_time) - final_paused)

        summary = reporter.get_summary(elapsed_sec=elapsed)
        summary["session_id"] = run_session_id
        summary["dominant_status"] = telemetry_summary.get("dominant_status", "SAFE")
        summary["avg_eye_open_ratio"] = telemetry_summary.get("avg_eye_open_ratio")
        summary["avg_roll_deg"] = telemetry_summary.get("avg_roll_deg")
        summary["total_blinks"] = telemetry_summary.get("total_blinks", 0)
        for k in ("avg_distance_cm", "avg_pitch_deg", "avg_yaw_deg", "avg_shoulder_tilt_deg", "avg_blink_rate"):
            if summary.get(k) is None and telemetry_summary.get(k) is not None:
                summary[k] = telemetry_summary[k]

        # Build compact averaged final_stats to persist once to MongoDB after session ends
        avg_final_stats = sanitize_for_json({
            "status": summary.get("dominant_status", "SAFE"),
            "posture_score": summary.get("posture_score", 100.0),
            "distance_cm": summary.get("avg_distance_cm") or 0.0,
            "pitch_deg": summary.get("avg_pitch_deg") or 0.0,
            "yaw_deg": summary.get("avg_yaw_deg") or 0.0,
            "shoulder_deg": summary.get("avg_shoulder_tilt_deg") or 0.0,
            "eye_open": summary.get("avg_eye_open_ratio") or 0.0,
            "blink_rate": summary.get("avg_blink_rate") or 0.0,
            "total_blinks": summary.get("total_blinks", 0),
        })

        print(f"\n[+] Monitor loop ended cleanly. {frame_count} frames in {elapsed:.1f}s (Score: {summary.get('posture_score')}%).")

        # Step 2: Persist ONLY averaged session summary to MongoDB session document
        if run_session_id:
            try:
                from bson import ObjectId
                ended_at = datetime.datetime.utcnow()
                sessions_col().update_one(
                    {"_id": ObjectId(run_session_id)},
                    {
                        "$set": sanitize_for_json({
                            "ended_at": ended_at,
                            "duration_sec": round(elapsed, 1),
                            "frame_count": frame_count,
                            "status": "completed",
                            "final_stats": avg_final_stats,
                            "summary": summary,
                        })
                    },
                )
                print(f"[+] Session {run_session_id} averaged summary saved to MongoDB.")
            except Exception as s_err:
                print(f"[!] Warning: Failed to update session averages in MongoDB: {s_err}")

        # Step 3: Publish summary immediately & clear running state so UI / New Session is unblocked
        job_key = run_session_id or "__local__"
        should_gen_pdf = frame_count > 0
        with state.lock:
            state.last_session_summary = sanitize_for_json(summary)
            if state.session_id == run_session_id:
                state.running = False
                state.paused = False
                state.stopping = False
                state.pause_started_at = None
                state.total_paused_sec = 0.0
            if should_gen_pdf:
                state.active_pdf_jobs.add(job_key)
                state.pdf_generating = True
                state.latest_pdf_session_id = run_session_id

        state.notify_update()

        # Step 4: Spawn non-blocking background PDF generation + GridFS upload
        if should_gen_pdf:
            threading.Thread(
                target=_finalize_session_async,
                args=(run_session_id, run_user_id, records_snapshot),
                daemon=True,
            ).start()


def _create_and_start_session(user_id: str, cam_index: int, annotate_stream=None, show_measurements=None):
    """Shared helper to create MongoDB session document and spawn _monitor_loop."""
    session_id = None
    try:
        col = sessions_col()
        now = datetime.datetime.utcnow()
        res = col.insert_one({
            "user_id": user_id,
            "started_at": now,
            "ended_at": None,
            "duration_sec": 0.0,
            "frame_count": 0,
            "status": "running",
        })
        session_id = str(res.inserted_id)
    except Exception as e:
        print(f"[!] Warning: Failed to create session in MongoDB: {e}")

    with state.lock:
        state.camera_index = int(cam_index)
        if annotate_stream is not None:
            state.annotate_stream = bool(annotate_stream)
        if show_measurements is not None:
            state.show_measurements = bool(show_measurements)
        state.running = True
        state.paused = False
        state.stopping = False
        state.pause_started_at = None
        state.total_paused_sec = 0.0
        state.user_id = user_id
        state.session_id = session_id
        state.pdf_path = None
        state.session_stats = {}
        state.stop_event.clear()

        t = threading.Thread(
            target=_monitor_loop,
            args=(session_id, user_id, state.camera_index),
            daemon=True,
        )
        state.thread = t
        t.start()

    state.notify_update()
    return session_id


def _signal_stop():
    """Signal active monitoring loop to stop and close WebRTC peer connections."""
    thread_to_wait = None
    with state.lock:
        if not state.running and not state.stopping:
            return False, None
        state.running = False
        state.paused = False
        state.stopping = True
        thread_to_wait = state.thread
    state.stop_event.set()
    with state.frame_lock:
        state.latest_frame = None
    _close_all_pcs_async()
    state.notify_update()
    return True, thread_to_wait


# ---------------------------------------------------------------------------
# HTTP API Routes
# ---------------------------------------------------------------------------

@app.route('/api/cameras', methods=['GET'])
@require_auth
def list_cameras():
    """List available webcam indices without interrupting an active stream."""
    with state.lock:
        if state.running:
            return jsonify({
                "cameras": [{"index": state.camera_index, "label": f"Camera {state.camera_index} (Active)"}],
                "current_index": state.camera_index,
            }), 200

    cameras = []
    for idx in range(4):
        cap = None
        try:
            # Use CAP_DSHOW only on Windows while probing so missing indices never stall on MSMF
            cap = _open_camera(idx, allow_fallback=False)
            if cap is not None and cap.isOpened():
                label = f"Camera {idx}" + (" (Default)" if idx == 0 else "")
                cameras.append({"index": idx, "label": label})
        except Exception:
            pass
        finally:
            if cap is not None:
                try:
                    cap.release()
                except Exception:
                    pass

    if not cameras:
        cameras = [{"index": 0, "label": "Camera 0 (Default)"}]

    return jsonify({
        "cameras": cameras,
        "current_index": state.camera_index,
    }), 200


@app.route('/api/start', methods=['POST'])
@require_auth
def start_monitor():
    user_id = g.user_id
    data = request.get_json(silent=True) or {}

    with state.lock:
        if state.running:
            return jsonify({"status": "already_running", "session_id": state.session_id}), 200
        cam_index = data.get("camera_index", state.camera_index)
        annotate_stream = data.get("annotate_stream", None)
        show_measurements = data.get("show_measurements", None)

    try:
        cam_index = int(cam_index)
    except (TypeError, ValueError):
        cam_index = 0

    session_id = _create_and_start_session(
        user_id=user_id,
        cam_index=cam_index,
        annotate_stream=annotate_stream,
        show_measurements=show_measurements,
    )
    return jsonify({"status": "started", "session_id": session_id, "camera_index": cam_index}), 200


@app.route('/api/new_session', methods=['POST'])
@require_auth
def new_session():
    """Immediately stop the active session (releasing camera) and start a fresh one without waiting for PDF."""
    user_id = g.user_id
    data = request.get_json(silent=True) or {}

    _, old_thread = _signal_stop()
    if old_thread is not None and old_thread.is_alive():
        old_thread.join(timeout=2.5)

    cam_index = data.get("camera_index", state.camera_index)
    try:
        cam_index = int(cam_index)
    except (TypeError, ValueError):
        cam_index = 0

    session_id = _create_and_start_session(
        user_id=user_id,
        cam_index=cam_index,
        annotate_stream=data.get("annotate_stream", None),
        show_measurements=data.get("show_measurements", None),
    )
    return jsonify({"status": "started", "session_id": session_id, "camera_index": cam_index}), 200


@app.route('/api/pause', methods=['POST'])
@require_auth
def pause_monitor():
    with state.lock:
        if not state.running:
            return jsonify({"status": "not_running"}), 400
        if not state.paused:
            state.paused = True
            state.pause_started_at = time.time()
            if isinstance(state.session_stats, dict):
                state.session_stats["paused"] = True
    state.notify_update()
    return jsonify({"status": "paused"}), 200


@app.route('/api/resume', methods=['POST'])
@require_auth
def resume_monitor():
    with state.lock:
        if not state.running:
            return jsonify({"status": "not_running"}), 400
        if state.paused:
            now = time.time()
            if state.pause_started_at is not None:
                delta = max(0.0, now - state.pause_started_at)
                state.total_paused_sec += delta
                state.last_break_time += delta
                state.last_water_time += delta
            state.paused = False
            state.pause_started_at = None
            if isinstance(state.session_stats, dict):
                state.session_stats["paused"] = False
    state.notify_update()
    return jsonify({"status": "resumed"}), 200


@app.route('/api/settings', methods=['POST'])
@require_auth
def update_settings():
    data = request.get_json(silent=True) or {}
    with state.lock:
        if "annotate_stream" in data:
            state.annotate_stream = bool(data["annotate_stream"])
        if "show_measurements" in data:
            state.show_measurements = bool(data["show_measurements"])
            # Show measurements requires OpenCV frame annotation
            if state.show_measurements:
                state.annotate_stream = True
        if "camera_index" in data and not state.running:
            try:
                state.camera_index = int(data["camera_index"])
            except (TypeError, ValueError):
                pass
    state.notify_update()
    return jsonify({
        "annotate_stream": state.annotate_stream,
        "show_measurements": state.show_measurements,
        "camera_index": state.camera_index,
    }), 200


@app.route('/api/stop', methods=['POST'])
@require_auth
def stop_monitor():
    was_running, _ = _signal_stop()
    if not was_running:
        return jsonify({"status": "not_running"}), 200
    return jsonify({"status": "stopping"}), 200


@app.route('/api/stop_beacon', methods=['POST'])
def stop_beacon():
    """Handles sendBeacon / keepalive unload requests cleanly."""
    token = None
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        token = auth_header[len("Bearer "):]
    elif request.args.get("token"):
        token = request.args.get("token")
    else:
        try:
            body = request.get_json(force=True, silent=True) or {}
            token = body.get("token")
        except Exception:
            pass

    if not token or verify_token(token) is None:
        return jsonify({"error": "Unauthorized"}), 401

    was_running, _ = _signal_stop()
    return jsonify({"status": "stopping" if was_running else "not_running"}), 200


@app.route('/api/dismiss_alert', methods=['POST'])
def dismiss_alert():
    data = request.get_json(silent=True) or {}
    alert_type = data.get("alert_type")
    with state.lock:
        if alert_type == "BREAK":
            state.rule_20_active = False
            state.last_break_time = time.time()
        elif alert_type == "WATER":
            state.water_active = False
            state.last_water_time = time.time()
    state.notify_update()
    return jsonify({"status": "success"}), 200


@app.route('/api/status', methods=['GET'])
@require_auth
def get_status():
    return jsonify(state.build_status_payload()), 200


@app.route('/api/status/stream', methods=['GET'])
@require_auth
def status_stream():
    """Server-Sent Events (SSE) stream pushing live status and metrics updates."""
    def _event_generator():
        last_seq = -1
        try:
            while True:
                with state.status_cond:
                    if state.stats_seq == last_seq:
                        timeout = 0.5 if state.running else 5.0
                        state.status_cond.wait(timeout=timeout)
                    current_seq = state.stats_seq

                if current_seq != last_seq:
                    last_seq = current_seq
                    payload = json.dumps(state.build_status_payload())
                    yield f"data: {payload}\n\n"
                else:
                    # Keepalive SSE comment
                    yield ": keepalive\n\n"
        except GeneratorExit:
            return

    return Response(
        stream_with_context(_event_generator()),
        mimetype='text/event-stream',
        headers={
            'Cache-Control': 'no-cache',
            'X-Accel-Buffering': 'no',
            'Connection': 'keep-alive',
        },
    )


@app.route('/health', methods=['GET'])
def health():
    return jsonify({
        "status": "ok",
        "app": "wellness_backend",
        "running": state.running,
        "paused": state.paused,
        "pdf_generating": state.pdf_generating,
    }), 200


@app.route('/api/shutdown', methods=['POST', 'GET'])
def shutdown_server():
    def _delayed_exit():
        _graceful_shutdown()
        time.sleep(0.2)
        os._exit(0)
    threading.Thread(target=_delayed_exit, daemon=True).start()
    return jsonify({"status": "shutting_down"}), 200


@app.route('/api/download_pdf', methods=['GET'])
@require_auth
def download_pdf():
    candidates = []
    if state.pdf_path:
        candidates.append(Path(state.pdf_path))
    candidates.append(REPORTS_DIR / "Ergonomic_Report.pdf")
    candidates.append(PROJECT_ROOT / "Ergonomic_Report.pdf")

    for pdf_file in candidates:
        if pdf_file and pdf_file.exists():
            return send_file(
                str(pdf_file),
                mimetype="application/pdf",
                as_attachment=True,
                download_name="Ergonomic_Report.pdf"
            )
    return jsonify({"error": "Report PDF not found. Please stop a monitor session first."}), 404


def _generate_mjpeg():
    """Generator that yields MJPEG frames for the /video_feed endpoint."""
    while True:
        with state.frame_lock:
            frame = state.latest_frame

        if frame is None:
            time.sleep(0.1)
            continue

        ret, jpeg = cv2.imencode('.jpg', frame, [int(cv2.IMWRITE_JPEG_QUALITY), 70])
        if not ret:
            continue

        yield (b'--frame\r\n'
               b'Content-Type: image/jpeg\r\n\r\n' + jpeg.tobytes() + b'\r\n')


@app.route('/video_feed')
def video_feed():
    return Response(_generate_mjpeg(),
                    mimetype='multipart/x-mixed-replace; boundary=frame')


@app.route('/api/webrtc/offer', methods=['POST'])
def webrtc_offer():
    try:
        params = request.json
        offer = RTCSessionDescription(sdp=params["sdp"], type=params["type"])

        async def process_offer():
            pc = RTCPeerConnection()
            pc_id = "PeerConnection(%s)" % uuid.uuid4()
            pcs.add(pc)

            @pc.on("connectionstatechange")
            async def on_connectionstatechange():
                print(f"[{pc_id}] Connection state is {pc.connectionState}")
                if pc.connectionState in ("failed", "closed"):
                    pcs.discard(pc)

            video_track = MonitorVideoTrack()
            pc.addTrack(video_track)

            await pc.setRemoteDescription(offer)
            answer = await pc.createAnswer()
            await pc.setLocalDescription(answer)
            return {"sdp": pc.localDescription.sdp, "type": pc.localDescription.type}

        future = asyncio.run_coroutine_threadsafe(process_offer(), webrtc_loop)
        answer = future.result(timeout=10)
        return jsonify(answer)
    except Exception as e:
        import traceback
        return jsonify({"error": str(e), "traceback": traceback.format_exc()}), 500


# ---------------------------------------------------------------------------
# React Production Build Static Server (SPA Catch-all)
# ---------------------------------------------------------------------------
@app.route('/', defaults={'path': ''})
@app.route('/<path:path>')
def serve_frontend(path):
    if path.startswith("api/") or path.startswith("video_feed"):
        return jsonify({"error": "Endpoint not found"}), 404

    target = FRONTEND_BUILD_DIR / path
    if path != "" and target.exists() and not target.is_dir():
        return send_from_directory(str(FRONTEND_BUILD_DIR), path)

    index_file = FRONTEND_BUILD_DIR / "index.html"
    if index_file.exists():
        return send_from_directory(str(FRONTEND_BUILD_DIR), "index.html")

    return jsonify({
        "status": "AI Ergonomics backend is running.",
        "frontend_dir": str(FRONTEND_BUILD_DIR),
        "frontend_exists": FRONTEND_BUILD_DIR.exists()
    }), 200


# ---------------------------------------------------------------------------
# Shutdown & Model Preload Lifecycle
# ---------------------------------------------------------------------------
_shutdown_once = False
_shutdown_lock = threading.Lock()


def _graceful_shutdown(*_args):
    global _shutdown_once
    with _shutdown_once_lock:
        if _shutdown_once:
            return
        _shutdown_once = True

    was_running, active_thread = _signal_stop()
    if was_running and active_thread is not None and active_thread.is_alive():
        active_thread.join(timeout=2.5)
    close_shared_landmarkers()


_shutdown_once_lock = _shutdown_lock
atexit.register(_graceful_shutdown)


# ---------------------------------------------------------------------------
# Entry Point
# ---------------------------------------------------------------------------
if __name__ == '__main__':
    parser = argparse.ArgumentParser(description="AI Ergonomics — Flask API Server")
    parser.add_argument("--host", default="127.0.0.1", help="Host interface to bind (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=5000, help="Port to bind (default: 5000)")
    args = parser.parse_args()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, lambda s, f: (_graceful_shutdown(), sys.exit(0)))
        except Exception:
            pass

    print("[..] Pre-loading MediaPipe Face & Pose Landmarker models...")
    t_load = time.perf_counter()
    try:
        get_shared_landmarkers()
        print(f"[+] MediaPipe models pre-loaded in {time.perf_counter() - t_load:.2f}s.")
    except Exception as model_err:
        print(f"[!] Warning: Model pre-load failed: {model_err}")

    print("=" * 65)
    print("  AI Ergonomics & Digital Wellness — Flask API Server")
    print(f"  Listening on: http://{args.host}:{args.port}")
    print(f"  Frontend UI : {FRONTEND_BUILD_DIR}")
    print(f"  Logs Dir    : {LOGS_DIR}")
    print(f"  Reports Dir : {REPORTS_DIR}")
    print("  Endpoints:")
    print("    GET  /health                       — Health check")
    print("    GET  /api/cameras                  — Available webcams")
    print("    POST /api/start                    — Start live monitor")
    print("    POST /api/new_session              — Restart camera immediately")
    print("    POST /api/pause / /api/resume      — Pause / resume monitor")
    print("    POST /api/settings                 — Toggle annotation settings")
    print("    POST /api/stop / /api/stop_beacon  — Stop monitor & async PDF")
    print("    GET  /api/status/stream            — SSE live metrics stream")
    print("    GET  /api/sessions/<id>/export     — Export CSV/JSON")
    print("=" * 65)
    app.run(host=args.host, port=args.port, debug=False, threaded=True)
