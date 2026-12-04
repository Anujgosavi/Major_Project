// src/pages/LiveFeed.js
import React, { useState, useEffect, useRef, useCallback } from 'react';
import {
  Camera,
  Square,
  Play,
  Pause,
  RotateCcw,
  Loader2,
  FileText,
  Download,
  CheckCircle,
  AlertTriangle,
  X,
  Activity,
  Eye,
  Clock,
  Ruler,
  Zap,
  Minimize2,
  Maximize2,
  RefreshCw,
  SlidersHorizontal,
  Award
} from 'lucide-react';
import './LiveFeed.css';
import api, { API_BASE } from '../utils/api';

const ALERT_HISTORY_KEY = 'ergonomics_alert_history';

// Notification config
const ALERT_CONFIG = {
  BREAK: {
    icon: '👁️',
    title: '20-20-20 Rule',
    message: 'Look at something 20 feet away for 20 seconds to rest your eyes.',
    color: '#d47a5b',
    gradient: 'linear-gradient(135deg, #d47a5b, #c6724b)'
  },
  WATER: {
    icon: '💧',
    title: 'Hydration Reminder',
    message: 'Time to drink a glass of water to stay hydrated and focused.',
    color: '#f2b7a9',
    gradient: 'linear-gradient(135deg, #e59074, #d47a5b)'
  },
  POSTURE: {
    icon: '⚠️',
    title: 'Posture Warning',
    message: 'Your posture needs attention. Please sit up straight!',
    color: '#ef4444',
    gradient: 'linear-gradient(135deg, #ef4444, #dc2626)'
  },
};

export default function LiveFeed() {
  const [status, setStatus] = useState('idle');
  const [paused, setPaused] = useState(false);
  const [stats, setStats] = useState({});
  const [pdfPath, setPdfPath] = useState(null);
  const [pdfGenerating, setPdfGenerating] = useState(false);
  const [lastSummary, setLastSummary] = useState(null);
  const [cameras, setCameras] = useState([{ index: 0, label: 'Camera 0 (Default)' }]);
  const [selectedCamera, setSelectedCamera] = useState(0);
  const [showMeasurements, setShowMeasurements] = useState(false);

  const [backendOnline, setBackendOnline] = useState(true);
  const [notifications, setNotifications] = useState([]);
  const [isFullscreen, setIsFullscreen] = useState(false);
  const [sessionTime, setSessionTime] = useState(0);

  const seenAlertsRef = useRef(new Set());
  const videoRef = useRef(null);
  const videoWrapperRef = useRef(null);
  const pcRef = useRef(null);
  const statusRef = useRef(status);

  useEffect(() => {
    statusRef.current = status;
  }, [status]);

  const applyServerPayload = useCallback((data) => {
    if (!data) return;
    setBackendOnline(true);
    setPaused(Boolean(data.paused));
    setPdfGenerating(Boolean(data.pdf_generating));

    if (data.pdf_path) {
      setPdfPath(data.pdf_path);
    }
    if (data.last_session_summary) {
      setLastSummary(data.last_session_summary);
    }
    if (typeof data.show_measurements === 'boolean') {
      setShowMeasurements(data.show_measurements);
    }

    if (data.running) {
      setStatus((prev) => (prev === 'stopping' ? 'stopping' : 'running'));
      const incomingStats = data.stats || {};
      setStats(incomingStats);
      if (typeof incomingStats.elapsed_sec === 'number') {
        setSessionTime(Math.floor(incomingStats.elapsed_sec));
      }
    } else if (data.stopping) {
      setStatus('stopping');
    } else {
      setStatus((prev) => (prev === 'stopping' || prev === 'running' ? 'idle' : prev));
    }
  }, []);

  const closeWebRTC = useCallback(() => {
    if (pcRef.current) {
      try {
        pcRef.current.close();
      } catch {}
      pcRef.current = null;
    }
    if (videoRef.current) {
      if (videoRef.current.srcObject) {
        try {
          const tracks = videoRef.current.srcObject.getTracks?.() || [];
          tracks.forEach((track) => track.stop());
        } catch {}
      }
      videoRef.current.srcObject = null;
    }
  }, []);

  const startWebRTC = useCallback(async () => {
    try {
      closeWebRTC();
      const pc = new RTCPeerConnection({
        iceServers: [],
        bundlePolicy: 'max-bundle',
        iceCandidatePoolSize: 2
      });
      pcRef.current = pc;

      pc.ontrack = (event) => {
        if (videoRef.current && event.track.kind === 'video') {
          if (event.streams && event.streams[0]) {
            videoRef.current.srcObject = event.streams[0];
          } else {
            videoRef.current.srcObject = new MediaStream([event.track]);
          }
        }
      };

      pc.addTransceiver('video', { direction: 'recvonly' });

      const offer = await pc.createOffer();
      await pc.setLocalDescription(offer);

      const response = await fetch(`${API_BASE}/api/webrtc/offer`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          sdp: pc.localDescription.sdp,
          type: pc.localDescription.type
        })
      });

      const answer = await response.json();
      if (pcRef.current === pc && answer?.sdp) {
        await pc.setRemoteDescription(answer);
      }
    } catch (err) {
      console.error('Failed to start WebRTC:', err);
    }
  }, [closeWebRTC]);

  // WebRTC lifecycle
  useEffect(() => {
    if (status !== 'running') {
      closeWebRTC();
    } else if (!pcRef.current) {
      startWebRTC();
    }
  }, [status, closeWebRTC, startWebRTC]);

  // Fetch available webcams on mount
  const fetchCameras = useCallback(async () => {
    try {
      const res = await api.get('/api/cameras');
      if (res.ok) {
        const data = await res.json();
        if (Array.isArray(data.cameras) && data.cameras.length > 0) {
          setCameras(data.cameras);
          if (typeof data.current_index === 'number') {
            setSelectedCamera(data.current_index);
          }
        }
      }
    } catch {}
  }, []);

  useEffect(() => {
    fetchCameras();
  }, [fetchCameras]);

  // Server-Sent Events (SSE) live stream replacing 250ms/500ms polling
  useEffect(() => {
    let active = true;
    let reconnectTimer = null;
    let currentController = null;

    const connectSSE = async () => {
      if (!active) return;
      currentController = new AbortController();

      try {
        // Initial one-off sync
        const initRes = await api.get('/api/status', { signal: currentController.signal });
        if (initRes.ok) {
          const initData = await initRes.json();
          if (active) applyServerPayload(initData);
        } else if (initRes.status !== 401) {
          if (active) setBackendOnline(false);
        }

        const res = await api.stream('/api/status/stream', currentController.signal);
        if (!res.ok || !res.body) {
          if (res.status === 401) {
            setBackendOnline(true);
            return;
          }
          throw new Error(`SSE HTTP ${res.status}`);
        }

        setBackendOnline(true);
        const reader = res.body.getReader();
        const decoder = new TextDecoder('utf-8');
        let buffer = '';

        while (active) {
          const { value, done } = await reader.read();
          if (done) break;
          buffer += decoder.decode(value, { stream: true });

          const events = buffer.split('\n\n');
          buffer = events.pop() || '';

          for (const rawEvent of events) {
            const lines = rawEvent.split('\n');
            for (const line of lines) {
              if (line.startsWith('data:')) {
                const jsonStr = line.slice(5).trim();
                if (jsonStr) {
                  try {
                    const parsed = JSON.parse(jsonStr);
                    if (active) applyServerPayload(parsed);
                  } catch {}
                }
              }
            }
          }
        }
      } catch (err) {
        if (!active || err?.name === 'AbortError') return;
        setBackendOnline(false);
      }

      if (active) {
        reconnectTimer = setTimeout(connectSSE, 1500);
      }
    };

    connectSSE();

    return () => {
      active = false;
      if (reconnectTimer) clearTimeout(reconnectTimer);
      if (currentController) currentController.abort();
    };
  }, [applyServerPayload]);

  // Local 1s visual counter (pauses cleanly when paused === true)
  useEffect(() => {
    if (status !== 'running' || paused) return undefined;
    const timer = setInterval(() => {
      setSessionTime((prev) => prev + 1);
    }, 1000);
    return () => clearInterval(timer);
  }, [status, paused]);

  // Graceful camera cleanup if user closes tab/window while monitoring
  useEffect(() => {
    const handleBeforeUnload = () => {
      if (statusRef.current === 'running') {
        api.stopKeepalive();
      }
    };
    window.addEventListener('beforeunload', handleBeforeUnload);
    return () => window.removeEventListener('beforeunload', handleBeforeUnload);
  }, []);

  const handleStart = async () => {
    try {
      setPdfPath(null);
      setSessionTime(0);
      setPaused(false);
      const res = await api.post('/api/start', {
        camera_index: selectedCamera,
        annotate_stream: showMeasurements,
        show_measurements: showMeasurements,
      });
      if (res.ok) {
        setStatus('running');
      }
    } catch (err) {
      console.error('Failed to start:', err);
    }
  };

  const handleNewSession = async () => {
    try {
      closeWebRTC();
      setSessionTime(0);
      setPaused(false);
      setStats({});
      const res = await api.post('/api/new_session', {
        camera_index: selectedCamera,
        annotate_stream: showMeasurements,
        show_measurements: showMeasurements,
      });
      if (res.ok) {
        setStatus('running');
        startWebRTC();
      }
    } catch (err) {
      console.error('Failed to restart session:', err);
    }
  };

  const handlePauseResume = async () => {
    try {
      if (paused) {
        const res = await api.post('/api/resume');
        if (res.ok) setPaused(false);
      } else {
        const res = await api.post('/api/pause');
        if (res.ok) setPaused(true);
      }
    } catch (err) {
      console.error('Pause/resume failed:', err);
    }
  };

  const handleStop = async () => {
    try {
      setStatus('stopping');
      closeWebRTC();
      await api.post('/api/stop');
    } catch (err) {
      console.error('Failed to stop:', err);
    }
  };

  const handleToggleMeasurements = async () => {
    const next = !showMeasurements;
    setShowMeasurements(next);
    try {
      await api.post('/api/settings', {
        show_measurements: next,
        annotate_stream: next,
      });
    } catch (err) {
      console.error('Failed to update overlay settings:', err);
    }
  };

  const handleToggleFullscreen = () => {
    const el = videoWrapperRef.current;
    if (!el) {
      setIsFullscreen(!isFullscreen);
      return;
    }
    if (!document.fullscreenElement) {
      el.requestFullscreen?.().catch(() => {});
      setIsFullscreen(true);
    } else {
      document.exitFullscreen?.().catch(() => {});
      setIsFullscreen(false);
    }
  };

  const handleDismissAlert = async (alertType) => {
    try {
      await api.post('/api/dismiss_alert', { alert_type: alertType });
      setNotifications((prev) => prev.filter((n) => n.type !== alertType));
      seenAlertsRef.current.delete(alertType);
    } catch (err) {
      console.error('Failed to dismiss alert:', err);
    }
  };

  // Spawn toast notifications & broadcast to Layout header Bell history
  useEffect(() => {
    const activeAlerts = stats?.active_alerts || [];

    const playBeep = () => {
      try {
        const ctx = new (window.AudioContext || window.webkitAudioContext)();
        const osc = ctx.createOscillator();
        const gain = ctx.createGain();
        osc.type = 'sine';
        osc.frequency.setValueAtTime(880, ctx.currentTime);
        gain.gain.setValueAtTime(0.1, ctx.currentTime);
        osc.connect(gain);
        gain.connect(ctx.destination);
        osc.start();
        osc.stop(ctx.currentTime + 0.3);
      } catch {}
    };

    let beeped = false;

    activeAlerts.forEach((alertType) => {
      if (!seenAlertsRef.current.has(alertType)) {
        seenAlertsRef.current.add(alertType);
        const now = Date.now();
        setNotifications((prev) => [...prev, { type: alertType, timestamp: now }]);

        const cfg = ALERT_CONFIG[alertType];
        if (cfg) {
          const eventPayload = {
            type: alertType,
            icon: cfg.icon,
            title: cfg.title,
            message: cfg.message,
            timestamp: now,
          };
          window.dispatchEvent(new CustomEvent('ergonomics-alert', { detail: eventPayload }));
          try {
            const existing = JSON.parse(localStorage.getItem(ALERT_HISTORY_KEY) || '[]');
            localStorage.setItem(
              ALERT_HISTORY_KEY,
              JSON.stringify([{ ...eventPayload, read: false }, ...existing].slice(0, 20))
            );
          } catch {}
        }

        if (!beeped) {
          playBeep();
          beeped = true;
        }
      }
    });

    seenAlertsRef.current.forEach((alertType) => {
      if (!activeAlerts.includes(alertType)) {
        seenAlertsRef.current.delete(alertType);
      }
    });
  }, [stats?.active_alerts]);

  // Auto-dismiss notifications after 60 seconds
  useEffect(() => {
    if (notifications.length === 0) return undefined;
    const timer = setInterval(() => {
      const now = Date.now();
      setNotifications((prev) => {
        const expired = prev.filter((n) => now - n.timestamp >= 60000);
        expired.forEach((n) => {
          seenAlertsRef.current.delete(n.type);
          api.post('/api/dismiss_alert', { alert_type: n.type }).catch(() => {});
        });
        return prev.filter((n) => now - n.timestamp < 60000);
      });
    }, 1000);
    return () => clearInterval(timer);
  }, [notifications.length]);

  const formatTime = (seconds) => {
    const mins = Math.floor((seconds || 0) / 60);
    const secs = Math.floor((seconds || 0) % 60);
    return `${String(mins).padStart(2, '0')}:${String(secs).padStart(2, '0')}`;
  };

  const getStatusColor = (s) => {
    const colors = {
      'SAFE': '#10b981',
      'WARNING': '#f59e0b',
      'DANGER': '#ef4444',
      'NON-SAFE': '#ef4444',
    };
    return colors[s] || '#9e8b82';
  };

  const getStatusBg = (s) => {
    const colors = {
      'SAFE': 'rgba(16, 185, 129, 0.12)',
      'WARNING': 'rgba(245, 158, 11, 0.12)',
      'DANGER': 'rgba(239, 68, 68, 0.12)',
      'NON-SAFE': 'rgba(239, 68, 68, 0.12)',
    };
    return colors[s] || 'rgba(158, 139, 130, 0.12)';
  };

  const getStatusClass = (s) => {
    if (!s) return 'unknown';
    const lower = s.toLowerCase();
    return lower === 'non-safe' ? 'danger' : lower;
  };

  if (!backendOnline) {
    return (
      <div className="live-feed offline">
        <div className="offline-container">
          <div className="offline-content">
            <div className="offline-icon-wrapper">
              <Camera className="offline-icon" />
            </div>
            <h2 className="offline-title">Backend Server Offline</h2>
            <p className="offline-description">
              Start the Flask API server first, then come back here.
            </p>
            <div className="offline-command">
              <code>python backend/api/server.py</code>
            </div>
            <button
              className="offline-refresh-btn"
              onClick={() => window.location.reload()}
            >
              <RefreshCw className="offline-refresh-icon" />
              Refresh
            </button>
          </div>
        </div>
      </div>
    );
  }

  const statusColor = getStatusColor(stats.status);
  const statusBg = getStatusBg(stats.status);
  const reasonDetails = stats.active_reason_details || [];
  const activeReasons = stats.active_reasons || [];

  const statItems = [
    { label: 'DISTANCE', value: `${stats.distance_cm || 0} cm`, icon: Ruler },
    { label: 'PITCH', value: `${stats.pitch_deg || 0}°`, icon: Activity },
    { label: 'YAW', value: `${stats.yaw_deg || 0}°`, icon: Activity },
    { label: 'SHOULDER', value: `${stats.shoulder_deg || 0}°`, icon: Activity },
    { label: 'EYE OPEN', value: stats.eye_open || 0, icon: Eye },
    { label: 'BLINKS', value: stats.total_blinks || 0, icon: Eye },
    { label: 'BLINK RATE', value: `${stats.blink_rate || 0}/min`, icon: Zap },
    { label: 'INFERENCE', value: `${stats.inference_ms || 0} ms`, icon: Zap },
    { label: 'STREAM AGE', value: `${stats.stream_age_ms || 0} ms`, icon: Clock },
    { label: 'NEXT BREAK', value: stats.countdown || '02:00', icon: Clock },
    { label: 'FRAMES', value: stats.frame_count || 0, icon: Activity },
  ];

  return (
    <div className="live-feed">
      {/* Header */}
      <div className="live-header">
        <div className="header-left">
          <div className="header-badge">
            <span className="badge-dot"></span>
            <span>Live Monitor</span>
          </div>
          <h1 className="page-title">Live Posture Monitor</h1>
          <p className="page-subtitle">Real-time AI-powered ergonomic analysis</p>
        </div>
        <div className="header-right">
          {/* Camera Selector */}
          <div className="camera-select-wrap" title="Select webcam source">
            <Camera size={15} className="camera-select-icon" />
            <select
              className="camera-select"
              value={selectedCamera}
              onChange={(e) => setSelectedCamera(Number(e.target.value))}
              disabled={status !== 'idle'}
              aria-label="Camera source"
            >
              {cameras.map((cam) => (
                <option key={cam.index} value={cam.index}>
                  {cam.label}
                </option>
              ))}
            </select>
          </div>

          {/* Optional OpenCV Debug Overlay Toggle */}
          <button
            type="button"
            className={`btn-toggle-overlay ${showMeasurements ? 'active' : ''}`}
            onClick={handleToggleMeasurements}
            title="Toggle OpenCV measurements overlay on video stream"
          >
            <SlidersHorizontal size={15} />
            <span>{showMeasurements ? 'Overlay: On' : 'Overlay: Off'}</span>
          </button>

          {status === 'idle' && (
            <button onClick={handleStart} className="btn-start">
              <Play className="btn-icon" />
              Start Monitor
            </button>
          )}

          {status === 'running' && (
            <>
              <button
                onClick={handlePauseResume}
                className={`btn-pause ${paused ? 'resumed' : ''}`}
              >
                {paused ? <Play className="btn-icon" /> : <Pause className="btn-icon" />}
                {paused ? 'Resume' : 'Pause'}
              </button>
              <button
                onClick={handleNewSession}
                className="btn-new-session"
                title="Save current summary and immediately start a fresh session"
              >
                <RotateCcw className="btn-icon" />
                New Session
              </button>
              <button onClick={handleStop} className="btn-stop">
                <Square className="btn-icon" />
                Stop & Generate PDF
              </button>
            </>
          )}

          {status === 'stopping' && (
            <div className="btn-generating">
              <Loader2 className="btn-icon spinning" />
              Stopping Camera...
            </div>
          )}
        </div>
      </div>

      {/* Main Content */}
      <div className="live-content">
        <div className="video-container">
          <div className="video-wrapper" ref={videoWrapperRef}>
            {status === 'running' ? (
              <div className="video-feed">
                <video
                  ref={videoRef}
                  autoPlay
                  playsInline
                  muted
                  className="video-stream"
                />

                {/* Live / Paused Badge */}
                <div className={`live-badge ${paused ? 'is-paused' : ''}`}>
                  <span className={`live-dot ${paused ? 'paused' : ''}`}></span>
                  <span className="live-text">{paused ? 'PAUSED' : 'LIVE'}</span>
                  <span className="live-time">{formatTime(sessionTime)}</span>
                </div>

                {/* Status Overlay */}
                {stats.status && !paused && (
                  <div className={`status-overlay ${getStatusClass(stats.status)}`}>
                    <span className="status-dot"></span>
                    <span className="status-text">{stats.status}</span>
                  </div>
                )}

                {/* Active Feedback Bottom Chips inside Video */}
                {!paused && activeReasons.length > 0 && (
                  <div className="video-feedback-strip">
                    {(reasonDetails.length > 0 ? reasonDetails : activeReasons.map((r) => ({ label: r, severity: 'warning' }))).slice(0, 3).map((item, idx) => (
                      <span key={idx} className={`video-feedback-pill ${item.severity || 'warning'}`}>
                        <AlertTriangle size={12} />
                        {item.label}
                      </span>
                    ))}
                  </div>
                )}

                {/* Break Alert Overlay */}
                {stats?.active_alerts?.includes('BREAK') && (
                  <div className="break-overlay">
                    <button
                      onClick={() => handleDismissAlert('BREAK')}
                      className="break-dismiss"
                    >
                      <X className="dismiss-icon" />
                    </button>
                    <div className="break-content">
                      <span className="break-emoji">👁️</span>
                      <h2 className="break-title">20-20-20 RULE</h2>
                      <p className="break-message">
                        Look at something 20 feet away for 20 seconds
                      </p>
                    </div>
                  </div>
                )}

                {/* Water Reminder */}
                {stats?.active_alerts?.includes('WATER') && (
                  <div className="water-overlay">
                    <button
                      onClick={() => handleDismissAlert('WATER')}
                      className="water-dismiss"
                    >
                      <X className="dismiss-icon" />
                    </button>
                    <div className="water-content">
                      <span className="water-emoji">💧</span>
                      <span className="water-text">Hydration Reminder</span>
                    </div>
                  </div>
                )}
              </div>
            ) : (
              <div className="video-placeholder">
                <div className="placeholder-content">
                  <div className="placeholder-icon-wrapper">
                    <Camera className="placeholder-icon" />
                  </div>
                  <h3 className="placeholder-title">
                    {status === 'idle' ? 'Ready to Start' : 'Releasing Camera...'}
                  </h3>
                  <p className="placeholder-text">
                    {status === 'idle'
                      ? 'Select a camera and click "Start Monitor" to begin.'
                      : 'Saving your session averages...'}
                  </p>
                </div>
              </div>
            )}

            {/* Video Controls */}
            <div className="video-controls">
              <button
                className="control-btn"
                onClick={handleToggleFullscreen}
                title="Toggle Fullscreen"
              >
                {isFullscreen ?
                  <Minimize2 className="control-icon" /> :
                  <Maximize2 className="control-icon" />
                }
              </button>
            </div>
          </div>

          {/* Notifications */}
          {notifications.length > 0 && (
            <div className="notifications-container">
              {notifications.map((notif) => {
                const config = ALERT_CONFIG[notif.type];
                if (!config) return null;
                const elapsed = Math.floor((Date.now() - notif.timestamp) / 1000);
                const remaining = Math.max(0, 60 - elapsed);
                return (
                  <div key={notif.type} className="notification-card">
                    <div className="notification-icon" style={{ background: config.gradient }}>
                      <span>{config.icon}</span>
                    </div>
                    <div className="notification-content">
                      <h4 className="notification-title">{config.title}</h4>
                      <p className="notification-message">{config.message}</p>
                      <span className="notification-timer">Auto-dismiss in {remaining}s</span>
                    </div>
                    <button
                      onClick={() => handleDismissAlert(notif.type)}
                      className="notification-action"
                    >
                      <CheckCircle className="action-icon" />
                      Accept
                    </button>
                  </div>
                );
              })}
            </div>
          )}
        </div>

        {/* Stats Sidebar */}
        {status === 'running' && (
          <div className="stats-sidebar-compact">
            <div className="stats-status-header" style={{ background: statusBg }}>
              <div className="stats-status-label">
                {paused ? 'SESSION PAUSED' : 'LIVE METRICS'}
              </div>
              <div className="stats-status-value" style={{ color: paused ? '#f59e0b' : statusColor }}>
                {paused ? 'PAUSED' : (stats.status || '—')}
              </div>
            </div>

            {/* Active Feedback Breakdown Strip */}
            <div className="active-feedback-box">
              <div className="active-feedback-title">Active Feedback</div>
              {activeReasons.length === 0 ? (
                <div className="feedback-chips">
                  <span className="feedback-chip safe">
                    <CheckCircle size={12} />
                    Posture & lighting optimal
                  </span>
                </div>
              ) : (
                <div className="feedback-chips">
                  {(reasonDetails.length > 0 ? reasonDetails : activeReasons.map((r) => ({ label: r, severity: 'warning' }))).map((item, idx) => (
                    <span key={idx} className={`feedback-chip ${item.severity || 'warning'}`}>
                      <AlertTriangle size={12} />
                      {item.label}
                    </span>
                  ))}
                </div>
              )}
            </div>

            {/* 2-Column Stats Grid */}
            <div className="stats-grid-compact">
              {statItems.map((item, index) => (
                <div key={index} className="stat-item-compact">
                  <div className="stat-item-label">
                    {item.icon && <item.icon className="stat-item-icon" />}
                    <span>{item.label}</span>
                  </div>
                  <div className="stat-item-value">{item.value}</div>
                </div>
              ))}
            </div>
          </div>
        )}
      </div>

      {/* Live Session Summary Card & Non-blocking PDF Banner */}
      {status === 'idle' && (lastSummary || pdfPath || pdfGenerating) && (
        <div className="post-session-stack">
          {lastSummary && (
            <div className="session-summary-card">
              <div className="summary-card-header">
                <div className="summary-title-group">
                  <div className="summary-icon-box">
                    <Award size={20} />
                  </div>
                  <div>
                    <h4 className="summary-card-title">Last Session Summary</h4>
                    <p className="summary-card-subtitle">
                      Averaged ergonomics & eye wellness breakdown saved to MongoDB
                    </p>
                  </div>
                </div>
                <div className="summary-score-pill">
                  <span className="summary-score-num">{Math.round(lastSummary.posture_score ?? 100)}%</span>
                  <span className="summary-score-lbl">Score</span>
                </div>
              </div>

              <div className="summary-metrics-row">
                <div className="summary-metric">
                  <span className="sm-label">Duration</span>
                  <span className="sm-value">{formatTime(lastSummary.duration_sec || 0)}</span>
                </div>
                <div className="summary-metric">
                  <span className="sm-label">Avg Distance</span>
                  <span className="sm-value">
                    {lastSummary.avg_distance_cm != null ? `${lastSummary.avg_distance_cm} cm` : '—'}
                  </span>
                </div>
                <div className="summary-metric">
                  <span className="sm-label">Avg Blink Rate</span>
                  <span className="sm-value">
                    {lastSummary.avg_blink_rate != null ? `${lastSummary.avg_blink_rate}/min` : '—'}
                  </span>
                </div>
                <div className="summary-metric">
                  <span className="sm-label">Frames Analyzed</span>
                  <span className="sm-value">{lastSummary.total_frames || 0}</span>
                </div>
              </div>

              {/* Safe / Warning / Non-Safe distribution bar */}
              <div className="summary-dist-bar">
                <div
                  className="dist-seg safe"
                  style={{ width: `${lastSummary.safe_pct || 0}%` }}
                  title={`Safe ${lastSummary.safe_pct || 0}%`}
                />
                <div
                  className="dist-seg warn"
                  style={{ width: `${lastSummary.warning_pct || 0}%` }}
                  title={`Warning ${lastSummary.warning_pct || 0}%`}
                />
                <div
                  className="dist-seg danger"
                  style={{ width: `${lastSummary.non_safe_pct || 0}%` }}
                  title={`Non-Safe ${lastSummary.non_safe_pct || 0}%`}
                />
              </div>

              {lastSummary.top_issues && lastSummary.top_issues.length > 0 && (
                <div className="summary-issues-row">
                  <span className="issues-label">Top Issues:</span>
                  {lastSummary.top_issues.map((issue, idx) => (
                    <span key={idx} className="summary-issue-chip">
                      {issue.label} ({issue.pct}%)
                    </span>
                  ))}
                </div>
              )}
            </div>
          )}

          {(pdfGenerating || pdfPath) && (
            <div className="pdf-banner">
              <div className="pdf-banner-content">
                <div className="pdf-banner-icon">
                  {pdfGenerating ? (
                    <Loader2 className="pdf-icon spinning" />
                  ) : (
                    <FileText className="pdf-icon" />
                  )}
                </div>
                <div className="pdf-banner-info">
                  <h4 className="pdf-banner-title">
                    {pdfGenerating ? 'Generating AI PDF Report in Background...' : 'PDF Ergonomic Report Ready!'}
                  </h4>
                  <p className="pdf-banner-subtitle">
                    {pdfGenerating
                      ? 'You can start a New Session immediately while Gemini compiles your report.'
                      : 'Your AI-generated session report and health insights are ready.'}
                  </p>
                </div>
                {pdfPath && !pdfGenerating && (
                  <a
                    href={api.downloadUrl('/api/download_pdf')}
                    target="_blank"
                    rel="noopener noreferrer"
                    className="pdf-download-btn"
                    download="Ergonomic_Report.pdf"
                  >
                    <Download className="download-btn-icon" />
                    Download PDF Report
                  </a>
                )}
              </div>
            </div>
          )}
        </div>
      )}
    </div>
  );
}
