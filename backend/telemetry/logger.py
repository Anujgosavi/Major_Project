"""
Telemetry Logger Module.
Accumulates per-frame ergonomic measurements in memory, computes exact session averages
for compact DB persistence on session end, and writes a single lightweight local JSON file
(`last_session.json`) from the most recent session without bloating disk or MongoDB.
"""

import json
import math
import time
from pathlib import Path
from typing import Dict, Any, Optional, List

from backend.paths import LOGS_DIR

DEFAULT_LOGS_DIR = LOGS_DIR

_AVG_FIELDS = (
    "estimated_distance_cm",
    "head_pitch_deg",
    "head_yaw_deg",
    "head_roll_deg",
    "shoulder_tilt_deg",
    "mean_eye_open_ratio",
    "blink_rate_per_min",
)


class TelemetryLogger:
    """
    Lightweight session telemetry accumulator.

    - Stores exact running averages across all processed frames (zero loss of accuracy).
    - Keeps a bounded timeline (`max_records`) in memory for PDF plots and `last_session.json`.
    - Writes ONLY one local JSON file (`last_session.json`) on session close and cleans up
      any legacy timestamped telemetry files so local storage stays tiny.
    - Performs zero per-frame or per-second MongoDB inserts; session averages are written once
      to the session document after the session ends.
    """

    def __init__(
        self,
        logs_dir: Optional[Path] = None,
        filename: Optional[str] = None,
        session_id: Optional[str] = None,
        user_id: Optional[str] = None,
        max_records: int = 600,
    ):
        self.logs_dir = Path(logs_dir) if logs_dir else DEFAULT_LOGS_DIR
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self.session_id = session_id
        self.user_id = user_id
        self.max_records = max(100, int(max_records))

        self.log_file = self.logs_dir / (filename or "last_session.json")
        self.frame_count = 0
        self._records: List[Dict[str, Any]] = []
        self._sample_stride = 1

        # Exact running aggregates across ALL frames in the session
        self._sums: Dict[str, float] = {}
        self._counts: Dict[str, int] = {}
        self._status_counts: Dict[str, int] = {"SAFE": 0, "WARNING": 0, "NON-SAFE": 0, "UNKNOWN": 0}
        self._reason_counts: Dict[str, int] = {}
        self._wellness_counts: Dict[str, int] = {}
        self._total_blinks: int = 0
        self._closed = False

    @staticmethod
    def _finite_number(value: Any, ndigits: int = 3) -> Optional[float]:
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(number):
            return None
        return round(number, ndigits)

    def log_frame(self, result: Dict[str, Any], decision: Dict[str, Any]) -> None:
        """
        Accumulate a frame's vision metrics and safety decision in memory.
        """
        self.frame_count += 1
        final_status = decision.get("final_status", "UNKNOWN")
        reasons = list(decision.get("reasons", []))

        # Exact status & violation counts
        self._status_counts[final_status] = self._status_counts.get(final_status, 0) + 1
        for reason in reasons:
            self._reason_counts[reason] = self._reason_counts.get(reason, 0) + 1

        b_strain = result.get("brightness_strain", "ok")
        if b_strain and b_strain != "ok":
            key = f"brightness_{b_strain}"
            self._wellness_counts[key] = self._wellness_counts.get(key, 0) + 1
        if result.get("squint_warning"):
            self._wellness_counts["squint"] = self._wellness_counts.get("squint", 0) + 1
        if result.get("gaze_fixation_warning"):
            self._wellness_counts["gaze_fixation"] = self._wellness_counts.get("gaze_fixation", 0) + 1
        if result.get("forward_lean_warning"):
            self._wellness_counts["forward_lean"] = self._wellness_counts.get("forward_lean", 0) + 1

        blink_count_val = result.get("blink_count", 0) or 0
        try:
            self._total_blinks = max(self._total_blinks, int(blink_count_val))
        except (TypeError, ValueError):
            pass

        blink_rate_val = self._finite_number(result.get("blink_rate_per_min"), 2)
        if blink_rate_val is not None and 0 < blink_rate_val < 12.0:
            self._wellness_counts["low_blink_rate"] = self._wellness_counts.get("low_blink_rate", 0) + 1

        for field in _AVG_FIELDS:
            num = self._finite_number(result.get(field), 4)
            if num is not None:
                self._sums[field] = self._sums.get(field, 0.0) + num
                self._counts[field] = self._counts.get(field, 0) + 1

        # Store evenly downsampled timeline sample for charts / single local JSON
        if (self.frame_count - 1) % self._sample_stride == 0:
            record = {
                "frame_index":           self.frame_count,
                "timestamp":             self._finite_number(result.get("timestamp", time.time()), 3) or round(time.time(), 3),
                "face_detected":         bool(result.get("face_detected", False)),
                "pose_detected":         bool(result.get("pose_detected", False)),
                "estimated_distance_cm": self._finite_number(result.get("estimated_distance_cm"), 2),
                "head_pitch_deg":        self._finite_number(result.get("head_pitch_deg"), 2),
                "head_yaw_deg":          self._finite_number(result.get("head_yaw_deg"), 2),
                "head_roll_deg":         self._finite_number(result.get("head_roll_deg"), 2),
                "shoulder_tilt_deg":     self._finite_number(result.get("shoulder_tilt_deg"), 2),
                "mean_eye_open_ratio":   self._finite_number(result.get("mean_eye_open_ratio"), 3),
                "blink_count":           self._total_blinks,
                "blink_rate_per_min":    self._finite_number(result.get("blink_rate_per_min"), 1) or 0.0,
                "squint_warning":        bool(result.get("squint_warning", False)),
                "gaze_fixation_warning": bool(result.get("gaze_fixation_warning", False)),
                "forward_lean_warning":  bool(result.get("forward_lean_warning", False)),
                "brightness_strain":     b_strain or "ok",
                "frame_status":          decision.get("frame_status", "UNKNOWN"),
                "final_status":          final_status,
                "persisted_duration":    self._finite_number(decision.get("persisted_duration"), 2) or 0.0,
                "reasons":               reasons,
            }
            self._records.append(record)
            if len(self._records) > self.max_records:
                self._records = self._records[::2]
                self._sample_stride *= 2

    def get_records(self) -> List[Dict[str, Any]]:
        """Return a snapshot copy of the bounded timeline records."""
        return list(self._records)

    def get_session_summary(self) -> Dict[str, Any]:
        """Compute exact session-level averages across all processed frames."""
        def _avg(field: str, ndigits: int = 1) -> Optional[float]:
            cnt = self._counts.get(field, 0)
            if cnt <= 0:
                return None
            return round(self._sums[field] / cnt, ndigits)

        total = self.frame_count
        safe_cnt = self._status_counts.get("SAFE", 0)
        warn_cnt = self._status_counts.get("WARNING", 0)
        ns_cnt = self._status_counts.get("NON-SAFE", 0)

        posture_score = round(((safe_cnt + 0.5 * warn_cnt) / total) * 100.0, 1) if total > 0 else 100.0
        dominant_status = (
            max(self._status_counts, key=self._status_counts.get)
            if total > 0 else "UNKNOWN"
        )

        return {
            "sample_count":          total,
            "dominant_status":       dominant_status,
            "posture_score":         posture_score,
            "safe_pct":              round((safe_cnt / total) * 100.0, 1) if total > 0 else 100.0,
            "warning_pct":           round((warn_cnt / total) * 100.0, 1) if total > 0 else 0.0,
            "non_safe_pct":          round((ns_cnt / total) * 100.0, 1) if total > 0 else 0.0,
            "status_counts":         dict(self._status_counts),
            "reason_counts":         dict(self._reason_counts),
            "wellness_counts":       dict(self._wellness_counts),
            "avg_distance_cm":       _avg("estimated_distance_cm", 1),
            "avg_pitch_deg":         _avg("head_pitch_deg", 1),
            "avg_yaw_deg":           _avg("head_yaw_deg", 1),
            "avg_roll_deg":          _avg("head_roll_deg", 1),
            "avg_shoulder_tilt_deg": _avg("shoulder_tilt_deg", 1),
            "avg_eye_open_ratio":    _avg("mean_eye_open_ratio", 3),
            "avg_blink_rate":        _avg("blink_rate_per_min", 1),
            "total_blinks":          self._total_blinks,
        }

    def _cleanup_old_logs(self) -> None:
        """Remove old per-session telemetry JSONL files so only one local JSON file remains."""
        try:
            for pattern in ("telemetry_*.jsonl", "latest_telemetry.jsonl"):
                for old_file in self.logs_dir.glob(pattern):
                    if old_file != self.log_file:
                        try:
                            old_file.unlink()
                        except Exception:
                            pass
        except Exception:
            pass

    def close(self) -> Dict[str, Any]:
        """
        Write a single compact JSON file for the last session (`last_session.json`),
        clean up older telemetry logs, and return the averaged session summary.
        """
        summary = self.get_session_summary()
        if self._closed:
            return summary
        self._closed = True

        self._cleanup_old_logs()

        payload = {
            "session_id": self.session_id,
            "user_id": self.user_id,
            "ended_at": round(time.time(), 3),
            "frame_count": self.frame_count,
            "summary": summary,
            "records": self._records,
        }

        tmp_file = self.logs_dir / f".tmp_{self.log_file.name}"
        try:
            with open(tmp_file, "w", encoding="utf-8") as f:
                json.dump(payload, f, separators=(",", ":"), allow_nan=False)
            tmp_file.replace(self.log_file)
        except Exception as e:
            print(f"[!] Warning: Could not save local session JSON: {e}")
            try:
                if tmp_file.exists():
                    tmp_file.unlink()
            except Exception:
                pass

        return summary
