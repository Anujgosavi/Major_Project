"""
Sessions Blueprint — Endpoints for user-specific monitoring sessions, summaries, exports, and PDF reports.
"""
import csv
import io
import json
from datetime import datetime, timedelta, timezone
from bson import ObjectId
from flask import Blueprint, Response, jsonify, request, g, send_file

from backend.db.mongo import sessions_col, telemetry_col, get_fs
from backend.auth.routes import require_auth

sessions_bp = Blueprint("sessions", __name__)


def _serialize_session(s: dict) -> dict:
    return {
        "id": str(s["_id"]),
        "started_at": s.get("started_at").isoformat() if s.get("started_at") else None,
        "ended_at": s.get("ended_at").isoformat() if s.get("ended_at") else None,
        "duration_sec": s.get("duration_sec", 0),
        "frame_count": s.get("frame_count", 0),
        "status": s.get("status", "unknown"),
        "has_pdf": bool(s.get("pdf_gridfs_id")),
        "final_stats": s.get("final_stats", {}),
        "summary": s.get("summary", {}),
    }


def _session_export_row(s: dict) -> dict:
    """Build a flat, normalized summary row from stored session averages."""
    summary = s.get("summary") or {}
    final_stats = s.get("final_stats") or {}
    top_issues = summary.get("top_issues") or []
    issues_str = "; ".join(
        f"{item.get('label', item.get('code', 'Issue'))} ({item.get('pct', 0)}%)"
        for item in top_issues
        if isinstance(item, dict)
    )

    return {
        "session_id": str(s["_id"]),
        "started_at": s.get("started_at").isoformat() if s.get("started_at") else "",
        "ended_at": s.get("ended_at").isoformat() if s.get("ended_at") else "",
        "duration_sec": s.get("duration_sec", 0),
        "frame_count": s.get("frame_count", 0),
        "status": s.get("status", "unknown"),
        "dominant_status": summary.get("dominant_status") or final_stats.get("status", "SAFE"),
        "posture_score": summary.get("posture_score") if summary.get("posture_score") is not None else final_stats.get("posture_score"),
        "avg_distance_cm": summary.get("avg_distance_cm") if summary.get("avg_distance_cm") is not None else final_stats.get("distance_cm"),
        "avg_pitch_deg": summary.get("avg_pitch_deg") if summary.get("avg_pitch_deg") is not None else final_stats.get("pitch_deg"),
        "avg_yaw_deg": summary.get("avg_yaw_deg") if summary.get("avg_yaw_deg") is not None else final_stats.get("yaw_deg"),
        "avg_roll_deg": summary.get("avg_roll_deg"),
        "avg_shoulder_tilt_deg": summary.get("avg_shoulder_tilt_deg") if summary.get("avg_shoulder_tilt_deg") is not None else final_stats.get("shoulder_deg"),
        "avg_eye_open_ratio": summary.get("avg_eye_open_ratio") if summary.get("avg_eye_open_ratio") is not None else final_stats.get("eye_open"),
        "avg_blink_rate": summary.get("avg_blink_rate") if summary.get("avg_blink_rate") is not None else final_stats.get("blink_rate"),
        "total_blinks": summary.get("total_blinks") if summary.get("total_blinks") is not None else final_stats.get("total_blinks"),
        "safe_pct": summary.get("safe_pct"),
        "warning_pct": summary.get("warning_pct"),
        "non_safe_pct": summary.get("non_safe_pct"),
        "top_issues": issues_str,
    }


# ---------------------------------------------------------------------------
# GET /api/sessions — List all sessions for the logged-in user
# ---------------------------------------------------------------------------
@sessions_bp.route("", methods=["GET"])
@require_auth
def list_sessions():
    """Returns recent sessions for logged-in user with pagination."""
    limit = min(int(request.args.get("limit", 20)), 100)
    page = max(int(request.args.get("page", 1)), 1)
    skip = (page - 1) * limit

    col = sessions_col()
    query = {"user_id": g.user_id}

    total = col.count_documents(query)
    cursor = col.find(query).sort("started_at", -1).skip(skip).limit(limit)

    sessions = [_serialize_session(s) for s in cursor]

    return jsonify({
        "sessions": sessions,
        "total": total,
        "page": page,
        "limit": limit
    }), 200


# ---------------------------------------------------------------------------
# GET /api/sessions/<session_id> — Single session details
# ---------------------------------------------------------------------------
@sessions_bp.route("/<session_id>", methods=["GET"])
@require_auth
def get_session(session_id):
    """Retrieve full details for a single session."""
    try:
        oid = ObjectId(session_id)
    except Exception:
        return jsonify({"error": "Invalid session ID format"}), 400

    col = sessions_col()
    session = col.find_one({"_id": oid, "user_id": g.user_id})
    if not session:
        return jsonify({"error": "Session not found"}), 404

    return jsonify(_serialize_session(session)), 200


# ---------------------------------------------------------------------------
# GET /api/sessions/<session_id>/telemetry — Session telemetry or averaged summary
# ---------------------------------------------------------------------------
@sessions_bp.route("/<session_id>/telemetry", methods=["GET"])
@require_auth
def get_session_telemetry(session_id):
    """Fetch telemetry points (legacy) or averaged summary record for a session."""
    try:
        oid = ObjectId(session_id)
    except Exception:
        return jsonify({"error": "Invalid session ID format"}), 400

    col = sessions_col()
    session = col.find_one({"_id": oid, "user_id": g.user_id})
    if not session:
        return jsonify({"error": "Session not found"}), 404

    max_points = min(int(request.args.get("points", 200)), 500)

    t_col = telemetry_col()
    records = list(t_col.find(
        {"session_id": session_id, "user_id": g.user_id},
        {"_id": 0}
    ).sort("frame_index", 1))

    if not records:
        row = _session_export_row(session)
        return jsonify({
            "telemetry": [row],
            "total_frames": session.get("frame_count", 0),
            "sampled_frames": 1,
            "summary_only": True,
        }), 200

    total_frames = sum(r.get("sample_count", 1) for r in records)

    if len(records) > max_points:
        step = len(records) / max_points
        downsampled = [records[int(i * step)] for i in range(max_points)]
    else:
        downsampled = records

    return jsonify({
        "telemetry": downsampled,
        "total_frames": total_frames,
        "sampled_frames": len(downsampled)
    }), 200


# ---------------------------------------------------------------------------
# GET /api/sessions/<session_id>/export?format=csv|json — Export telemetry/averages
# ---------------------------------------------------------------------------
@sessions_bp.route("/<session_id>/export", methods=["GET"])
@require_auth
def export_session_telemetry(session_id):
    """Export session telemetry or stored session averages as downloadable CSV or JSON."""
    try:
        oid = ObjectId(session_id)
    except Exception:
        return jsonify({"error": "Invalid session ID format"}), 400

    fmt = (request.args.get("format") or "csv").strip().lower()
    if fmt not in ("csv", "json"):
        return jsonify({"error": "Unsupported export format. Use format=csv or format=json."}), 400

    col = sessions_col()
    session = col.find_one({"_id": oid, "user_id": g.user_id})
    if not session:
        return jsonify({"error": "Session not found"}), 404

    t_col = telemetry_col()
    records = list(t_col.find(
        {"session_id": session_id, "user_id": g.user_id},
        {"_id": 0}
    ).sort("frame_index", 1))

    if not records:
        records = [_session_export_row(session)]

    if fmt == "json":
        payload = {
            "session": _serialize_session(session),
            "records": records,
        }
        json_bytes = json.dumps(payload, indent=2, default=str)
        return Response(
            json_bytes,
            mimetype="application/json",
            headers={
                "Content-Disposition": f"attachment; filename=Ergonomic_Telemetry_{session_id}.json"
            }
        )

    # CSV serialization
    fieldnames = []
    seen = set()
    for rec in records:
        for key in rec.keys():
            if key not in seen:
                seen.add(key)
                fieldnames.append(key)

    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=fieldnames)
    writer.writeheader()
    for rec in records:
        flat = {}
        for k in fieldnames:
            val = rec.get(k)
            if isinstance(val, (dict, list)):
                flat[k] = json.dumps(val, default=str)
            else:
                flat[k] = val
        writer.writerow(flat)

    csv_data = output.getvalue()
    output.close()

    return Response(
        csv_data,
        mimetype="text/csv",
        headers={
            "Content-Disposition": f"attachment; filename=Ergonomic_Telemetry_{session_id}.csv"
        }
    )


# ---------------------------------------------------------------------------
# GET /api/sessions/<session_id>/pdf — Stream PDF from GridFS
# ---------------------------------------------------------------------------
@sessions_bp.route("/<session_id>/pdf", methods=["GET"])
@require_auth
def download_session_pdf(session_id):
    """Streams stored session PDF from MongoDB GridFS directly to user."""
    try:
        oid = ObjectId(session_id)
    except Exception:
        return jsonify({"error": "Invalid session ID format"}), 400

    col = sessions_col()
    session = col.find_one({"_id": oid, "user_id": g.user_id})
    if not session:
        return jsonify({"error": "Session not found"}), 404

    pdf_id_str = session.get("pdf_gridfs_id")
    if not pdf_id_str:
        return jsonify({"error": "No PDF report generated for this session"}), 404

    try:
        fs = get_fs()
        grid_out = fs.get(ObjectId(pdf_id_str))
        pdf_bytes = grid_out.read()

        return send_file(
            io.BytesIO(pdf_bytes),
            mimetype="application/pdf",
            as_attachment=True,
            download_name=f"Ergonomic_Report_{session_id}.pdf"
        )
    except Exception as e:
        return jsonify({"error": f"Failed to retrieve PDF: {str(e)}"}), 500


# ---------------------------------------------------------------------------
# DELETE /api/sessions/<session_id> — Delete session, telemetry, and GridFS PDF
# ---------------------------------------------------------------------------
@sessions_bp.route("/<session_id>", methods=["DELETE"])
@require_auth
def delete_session(session_id):
    """Deletes a session document, all associated telemetry rows, and GridFS PDF."""
    try:
        oid = ObjectId(session_id)
    except Exception:
        return jsonify({"error": "Invalid session ID format"}), 400

    col = sessions_col()
    session = col.find_one({"_id": oid, "user_id": g.user_id})
    if not session:
        return jsonify({"error": "Session not found"}), 404

    pdf_id_str = session.get("pdf_gridfs_id")
    if pdf_id_str:
        try:
            fs = get_fs()
            fs.delete(ObjectId(pdf_id_str))
        except Exception as e:
            print(f"[!] Warning deleting GridFS PDF: {e}")

    try:
        t_col = telemetry_col()
        t_col.delete_many({"session_id": session_id, "user_id": g.user_id})
    except Exception as e:
        print(f"[!] Warning deleting telemetry: {e}")

    col.delete_one({"_id": oid})
    return jsonify({"status": "deleted", "id": session_id}), 200


# ---------------------------------------------------------------------------
# GET /api/sessions/analytics/summary — Personalized user analytics
# ---------------------------------------------------------------------------
@sessions_bp.route("/analytics/summary", methods=["GET"])
@require_auth
def get_analytics_summary():
    """Computes aggregate analytics from averaged session summaries, filtered by period."""
    period = request.args.get("period", "week").lower()
    col = sessions_col()
    t_col = telemetry_col()

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    if period == "day":
        cutoff = now - timedelta(days=1)
    elif period == "month":
        cutoff = now - timedelta(days=30)
    else:
        cutoff = now - timedelta(days=7)

    query = {"user_id": g.user_id, "started_at": {"$gte": cutoff}}
    sessions = list(col.find(query).sort("started_at", -1))
    total_sessions = len(sessions)

    if total_sessions == 0:
        return jsonify({
            "period": period,
            "total_sessions": 0,
            "total_monitoring_minutes": 0,
            "avg_posture_score": 90,
            "excellent_count": 0,
            "needs_work_count": 0,
            "safety_violations": 0,
            "avg_blink_rate": 15.0,
            "avg_distance_cm": 60.0,
            "distribution": {"safe": 70, "warning": 20, "danger": 10},
            "posture_distribution": {"SAFE": 0, "WARNING": 0, "DANGER": 0},
            "weekly_trend": [88, 92, 85, 90, 95, 89, 90]
        }), 200

    total_duration_sec = sum(s.get("duration_sec", 0) for s in sessions)
    total_monitoring_minutes = round(total_duration_sec / 60, 1)

    scores = []
    excellent_count = 0
    needs_work_count = 0
    violations_count = 0
    posture_counts = {"SAFE": 0, "WARNING": 0, "DANGER": 0}
    dist_values = []
    blink_values = []
    safe_pct_list = []
    warn_pct_list = []
    danger_pct_list = []
    legacy_session_ids = []

    for s in sessions:
        summary = s.get("summary") or {}
        stats = s.get("final_stats") or {}

        # Prefer stored true posture score & averaged percentages
        if summary.get("posture_score") is not None:
            score = round(float(summary["posture_score"]))
        elif stats.get("posture_score") is not None:
            score = round(float(stats["posture_score"]))
        else:
            st = (stats.get("status") or "SAFE").upper()
            score = 94 if st == "SAFE" else (75 if st == "WARNING" else (55 if st in ("DANGER", "NON-SAFE") else 85))

        scores.append(score)

        dom_status = (summary.get("dominant_status") or stats.get("status") or "SAFE").upper()
        if dom_status == "NON-SAFE":
            dom_status = "DANGER"
        if dom_status in posture_counts:
            posture_counts[dom_status] += 1
        else:
            posture_counts["SAFE"] += 1

        if score >= 85:
            excellent_count += 1
        elif score < 75:
            needs_work_count += 1

        if summary.get("reason_counts") or summary.get("wellness_counts"):
            violations_count += sum(summary.get("reason_counts", {}).values())
        elif dom_status == "WARNING":
            violations_count += 1
        elif dom_status == "DANGER":
            violations_count += 2

        if summary.get("safe_pct") is not None:
            safe_pct_list.append(float(summary.get("safe_pct", 0)))
            warn_pct_list.append(float(summary.get("warning_pct", 0)))
            danger_pct_list.append(float(summary.get("non_safe_pct", 0)))

        avg_d = summary.get("avg_distance_cm") if summary.get("avg_distance_cm") is not None else stats.get("distance_cm")
        if avg_d is not None and float(avg_d) > 0:
            dist_values.append(float(avg_d))
        elif not summary:
            legacy_session_ids.append(str(s["_id"]))

        avg_b = summary.get("avg_blink_rate") if summary.get("avg_blink_rate") is not None else stats.get("blink_rate")
        if avg_b is not None and float(avg_b) >= 0:
            blink_values.append(float(avg_b))

    avg_score = round(sum(scores) / len(scores)) if scores else 90

    if safe_pct_list:
        safe_pct = round(sum(safe_pct_list) / len(safe_pct_list))
        warning_pct = round(sum(warn_pct_list) / len(warn_pct_list))
        danger_pct = max(0, 100 - (safe_pct + warning_pct))
    else:
        total_posture_marks = sum(posture_counts.values()) or 1
        safe_pct = round((posture_counts["SAFE"] / total_posture_marks) * 100)
        warning_pct = round((posture_counts["WARNING"] / total_posture_marks) * 100)
        danger_pct = max(0, 100 - (safe_pct + warning_pct))

    # Fallback to legacy telemetry collection ONLY for older sessions without stored averages
    if legacy_session_ids and (not dist_values or not blink_values):
        recent_telemetry = list(t_col.find(
            {"session_id": {"$in": legacy_session_ids}, "user_id": g.user_id},
            {
                "estimated_distance_cm": 1,
                "blink_rate_per_min": 1,
                "sample_count": 1,
            }
        ))
        if recent_telemetry:
            weighted_dists = [
                (r["estimated_distance_cm"], r.get("sample_count", 1))
                for r in recent_telemetry if r.get("estimated_distance_cm") is not None
            ]
            weighted_blinks = [
                (r["blink_rate_per_min"], r.get("sample_count", 1))
                for r in recent_telemetry if r.get("blink_rate_per_min") is not None
            ]
            if weighted_dists and not dist_values:
                dist_values.append(
                    sum(v * c for v, c in weighted_dists) / sum(c for _, c in weighted_dists)
                )
            if weighted_blinks and not blink_values:
                blink_values.append(
                    sum(v * c for v, c in weighted_blinks) / sum(c for _, c in weighted_blinks)
                )

    avg_dist = round(sum(dist_values) / len(dist_values), 1) if dist_values else 60.0
    avg_blink = round(sum(blink_values) / len(blink_values), 1) if blink_values else 15.0

    weekly_trend = scores[:7]
    while len(weekly_trend) < 7:
        weekly_trend.insert(0, avg_score)
    weekly_trend.reverse()

    return jsonify({
        "period": period,
        "total_sessions": total_sessions,
        "total_monitoring_minutes": total_monitoring_minutes,
        "avg_posture_score": avg_score,
        "excellent_count": excellent_count,
        "needs_work_count": needs_work_count,
        "safety_violations": violations_count,
        "avg_blink_rate": avg_blink,
        "avg_distance_cm": avg_dist,
        "distribution": {
            "safe": safe_pct,
            "warning": warning_pct,
            "danger": danger_pct
        },
        "posture_distribution": posture_counts,
        "weekly_trend": weekly_trend
    }), 200
