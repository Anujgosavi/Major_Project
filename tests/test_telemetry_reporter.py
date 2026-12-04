"""
Unit tests for TelemetryLogger and SessionReporter.
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from backend.telemetry.logger import TelemetryLogger
from backend.app.reporter import SessionReporter


class TestTelemetryLogger(unittest.TestCase):
    """Tests for lightweight single-file JSON output and exact session averages."""

    def test_log_frame_writes_single_last_session_json(self):
        """Verify that close() writes one compact last_session.json file and removes legacy logs."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            # Simulate an old legacy log file that should be cleaned up
            legacy_file = tmp_path / "telemetry_20260101_000000.jsonl"
            legacy_file.write_text("{}\n", encoding="utf-8")

            logger = TelemetryLogger(logs_dir=tmp_path, session_id="s-1", user_id="u-1")
            result = {
                "face_detected": True,
                "pose_detected": True,
                "estimated_distance_cm": 55.0,
                "head_pitch_deg": -3.0,
                "head_yaw_deg": 2.5,
                "head_roll_deg": 1.0,
                "shoulder_tilt_deg": 5.0,
                "mean_eye_open_ratio": 0.35,
                "blink_count": 10,
                "blink_rate_per_min": 14.0,
            }
            decision = {
                "final_status": "SAFE",
                "frame_status": "SAFE",
                "reasons": [],
            }

            logger.log_frame(result, decision)
            logger.log_frame({**result, "estimated_distance_cm": 65.0}, decision)
            summary = logger.close()

            self.assertFalse(legacy_file.exists())
            self.assertTrue(logger.log_file.exists())
            self.assertEqual(logger.log_file.name, "last_session.json")

            with open(logger.log_file, "r", encoding="utf-8") as f:
                data = json.load(f)

            self.assertEqual(data["frame_count"], 2)
            self.assertEqual(len(data["records"]), 2)
            self.assertEqual(data["records"][0]["frame_index"], 1)
            self.assertEqual(data["records"][0]["final_status"], "SAFE")
            self.assertAlmostEqual(summary["avg_distance_cm"], 60.0, places=1)
            self.assertEqual(summary["total_blinks"], 10)

    def test_log_frame_with_missing_face(self):
        """Verify that frames without face detection still log cleanly."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            logger = TelemetryLogger(logs_dir=Path(tmp_dir))

            result = {
                "face_detected": False,
                "pose_detected": False,
            }
            decision = {
                "final_status": "UNKNOWN",
                "frame_status": "UNKNOWN",
                "reasons": ["face_or_pose_not_detected"],
            }

            logger.log_frame(result, decision)
            logger.close()

            with open(logger.log_file, "r", encoding="utf-8") as f:
                data = json.load(f)

            record = data["records"][0]
            self.assertFalse(record["face_detected"])
            self.assertEqual(record["final_status"], "UNKNOWN")
            self.assertIn("face_or_pose_not_detected", record["reasons"])

    def test_session_summary_averages_only(self):
        """Verify TelemetryLogger computes exact session averages and bounds local timeline size."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            logger = TelemetryLogger(logs_dir=Path(tmp_dir), max_records=100)
            for i in range(150):
                dist = 50.0 if i < 75 else 70.0
                status = "SAFE" if i < 120 else "WARNING"
                logger.log_frame(
                    {"timestamp": 1000.0 + i, "face_detected": True, "estimated_distance_cm": dist},
                    {"final_status": status, "reasons": ["too_close"] if status == "WARNING" else []},
                )
            summary = logger.close()

            self.assertEqual(summary["sample_count"], 150)
            self.assertAlmostEqual(summary["avg_distance_cm"], 60.0, places=1)
            self.assertEqual(summary["dominant_status"], "SAFE")
            self.assertLessEqual(len(logger.get_records()), 100)


class TestSessionReporter(unittest.TestCase):
    """Tests for SessionReporter output and get_summary."""

    def test_reporter_generates_report(self):
        """Verify SessionReporter computes posture score and structured summary."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            reporter = SessionReporter(output_dir=Path(tmp_dir))

            for _ in range(80):
                reporter.update(
                    {"face_detected": True, "estimated_distance_cm": 55.0},
                    {"final_status": "SAFE", "reasons": []},
                )
            for _ in range(10):
                reporter.update(
                    {"face_detected": True, "estimated_distance_cm": 42.0},
                    {"final_status": "WARNING", "reasons": ["screen_distance_low"]},
                )
            for _ in range(10):
                reporter.update(
                    {"face_detected": True, "estimated_distance_cm": 35.0},
                    {"final_status": "NON-SAFE", "reasons": ["screen_too_close"]},
                )

            summary = reporter.get_summary(elapsed_sec=100.0)
            self.assertAlmostEqual(summary["posture_score"], 85.0, places=1)
            self.assertEqual(len(summary["top_issues"]), 2)

            report = reporter.generate_report(filename="test_summary.txt")
            self.assertIn("POSTURE SCORE", report)
            out_file = Path(tmp_dir) / "test_summary.txt"
            self.assertTrue(out_file.exists())

    def test_reporter_empty_session(self):
        """Verify SessionReporter handles empty session gracefully."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            reporter = SessionReporter(output_dir=Path(tmp_dir))
            report = reporter.generate_report()
            self.assertEqual(report, "No frames processed during session.")


if __name__ == "__main__":
    unittest.main()
