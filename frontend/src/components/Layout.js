// src/components/Layout.js
import React, { useState, useEffect, useRef, useMemo } from 'react';
import { Outlet, Navigate, useLocation, useNavigate } from 'react-router-dom';
import {
  Search,
  Bell,
  X,
  LayoutDashboard,
  Video,
  FileText,
  Activity,
  Award,
  Trash2,
  CheckCheck,
  Calendar,
} from 'lucide-react';
import Sidebar from './Sidebar';
import { useAuth } from '../context/AuthContext';
import api from '../utils/api';
import './Layout.css';

const ALERT_HISTORY_KEY = 'ergonomics_alert_history';

const APP_PAGES = [
  { id: 'page-dashboard', title: 'Dashboard', subtitle: 'Overview, scores & trends', path: '/dashboard', icon: LayoutDashboard },
  { id: 'page-live', title: 'Live Monitor', subtitle: 'Real-time webcam posture AI', path: '/live', icon: Video },
  { id: 'page-reports', title: 'Reports', subtitle: 'PDF reports & CSV/JSON export', path: '/reports', icon: FileText },
  { id: 'page-activity', title: 'Activity', subtitle: 'Session timeline & history', path: '/activity', icon: Activity },
  { id: 'page-achievements', title: 'Achievements', subtitle: 'Ergonomic milestones & badges', path: '/achievements', icon: Award },
];

export default function Layout() {
  const { user, logout } = useAuth();
  const location = useLocation();
  const navigate = useNavigate();

  const [isMobileMenuOpen, setIsMobileMenuOpen] = useState(false);
  const [isLoading, setIsLoading] = useState(true);

  // Header Search (⌘K / Ctrl+K)
  const [searchQuery, setSearchQuery] = useState('');
  const [searchOpen, setSearchOpen] = useState(false);
  const [recentSessions, setRecentSessions] = useState([]);
  const [activeIndex, setActiveIndex] = useState(0);
  const searchInputRef = useRef(null);
  const searchContainerRef = useRef(null);

  // Notifications Bell
  const [bellOpen, setBellOpen] = useState(false);
  const [alertHistory, setAlertHistory] = useState(() => {
    try {
      const saved = localStorage.getItem(ALERT_HISTORY_KEY);
      return saved ? JSON.parse(saved) : [];
    } catch {
      return [];
    }
  });
  const bellContainerRef = useRef(null);
  const mainRef = useRef(null);

  useEffect(() => {
    const timer = setTimeout(() => setIsLoading(false), 350);
    return () => clearTimeout(timer);
  }, []);

  useEffect(() => {
    setIsMobileMenuOpen(false);
    setSearchOpen(false);
    setBellOpen(false);
  }, [location]);

  // Fetch recent sessions once (and when search opens) for quick-jump search
  const loadRecentSessions = async () => {
    try {
      const res = await api.get('/api/sessions?limit=10');
      if (res.ok) {
        const data = await res.json();
        setRecentSessions(data.sessions || []);
      }
    } catch {}
  };

  useEffect(() => {
    if (user) {
      loadRecentSessions();
    }
  }, [user]);

  // Listen to global alert events emitted by LiveFeed.js
  useEffect(() => {
    const handleAlertEvent = (e) => {
      const detail = e?.detail;
      if (!detail) return;
      setAlertHistory((prev) => {
        const next = [{ ...detail, read: false }, ...prev].slice(0, 20);
        try {
          localStorage.setItem(ALERT_HISTORY_KEY, JSON.stringify(next));
        } catch {}
        return next;
      });
    };

    const handleStorage = (e) => {
      if (e.key === ALERT_HISTORY_KEY && e.newValue) {
        try {
          setAlertHistory(JSON.parse(e.newValue));
        } catch {}
      }
    };

    window.addEventListener('ergonomics-alert', handleAlertEvent);
    window.addEventListener('storage', handleStorage);
    return () => {
      window.removeEventListener('ergonomics-alert', handleAlertEvent);
      window.removeEventListener('storage', handleStorage);
    };
  }, []);

  // Keyboard shortcuts: Ctrl+K / Cmd+K to focus search, Escape to close overlays
  useEffect(() => {
    const handleKeyDown = (e) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') {
        e.preventDefault();
        setSearchOpen(true);
        setBellOpen(false);
        searchInputRef.current?.focus();
        loadRecentSessions();
      } else if (e.key === 'Escape') {
        setIsMobileMenuOpen(false);
        setSearchOpen(false);
        setBellOpen(false);
        searchInputRef.current?.blur();
      }
    };
    document.addEventListener('keydown', handleKeyDown);
    return () => document.removeEventListener('keydown', handleKeyDown);
  }, []);

  // Click outside to close popovers
  useEffect(() => {
    const handleClickOutside = (e) => {
      if (searchContainerRef.current && !searchContainerRef.current.contains(e.target)) {
        setSearchOpen(false);
      }
      if (bellContainerRef.current && !bellContainerRef.current.contains(e.target)) {
        setBellOpen(false);
      }
    };
    document.addEventListener('mousedown', handleClickOutside);
    return () => document.removeEventListener('mousedown', handleClickOutside);
  }, []);

  const searchResults = useMemo(() => {
    const q = searchQuery.trim().toLowerCase();
    const matchedPages = APP_PAGES.filter(
      (p) =>
        !q ||
        p.title.toLowerCase().includes(q) ||
        p.subtitle.toLowerCase().includes(q) ||
        p.path.toLowerCase().includes(q)
    ).map((p) => ({
      id: p.id,
      type: 'page',
      title: p.title,
      subtitle: p.subtitle,
      path: p.path,
      Icon: p.icon,
    }));

    const matchedSessions = recentSessions
      .map((s) => {
        const dt = s.started_at
          ? new Date(s.started_at).toLocaleString('en-US', {
              month: 'short',
              day: 'numeric',
              hour: '2-digit',
              minute: '2-digit',
            })
          : 'Recent';
        const score = s.summary?.posture_score ?? s.final_stats?.posture_score ?? 90;
        const mins = Math.max(1, Math.round((s.duration_sec || 0) / 60));
        const label = `Session #${(s.id || '').slice(-6)}`;
        return {
          id: `session-${s.id}`,
          type: 'session',
          title: `${label} • ${dt}`,
          subtitle: `${mins} min • Score ${Math.round(score)}% • ${s.status || 'completed'}`,
          path: '/reports',
          Icon: Calendar,
        };
      })
      .filter(
        (item) =>
          !q ||
          item.title.toLowerCase().includes(q) ||
          item.subtitle.toLowerCase().includes(q)
      )
      .slice(0, 5);

    return [...matchedPages, ...matchedSessions];
  }, [searchQuery, recentSessions]);

  useEffect(() => {
    setActiveIndex(0);
  }, [searchQuery, searchOpen]);

  const handleSelectResult = (item) => {
    if (!item) return;
    setSearchOpen(false);
    setSearchQuery('');
    navigate(item.path);
  };

  const handleSearchKeyDown = (e) => {
    if (!searchOpen && (e.key === 'ArrowDown' || e.key === 'Enter')) {
      setSearchOpen(true);
      return;
    }
    if (e.key === 'ArrowDown') {
      e.preventDefault();
      setActiveIndex((prev) => (searchResults.length ? (prev + 1) % searchResults.length : 0));
    } else if (e.key === 'ArrowUp') {
      e.preventDefault();
      setActiveIndex((prev) =>
        searchResults.length ? (prev - 1 + searchResults.length) % searchResults.length : 0
      );
    } else if (e.key === 'Enter' && searchResults[activeIndex]) {
      e.preventDefault();
      handleSelectResult(searchResults[activeIndex]);
    }
  };

  const unreadCount = alertHistory.filter((a) => !a.read).length;

  const markAllRead = () => {
    setAlertHistory((prev) => {
      const next = prev.map((a) => ({ ...a, read: true }));
      try {
        localStorage.setItem(ALERT_HISTORY_KEY, JSON.stringify(next));
      } catch {}
      return next;
    });
  };

  const clearAllAlerts = () => {
    setAlertHistory([]);
    try {
      localStorage.removeItem(ALERT_HISTORY_KEY);
    } catch {}
  };

  const formatAlertTime = (ts) => {
    if (!ts) return '';
    const diffSec = Math.max(0, Math.floor((Date.now() - ts) / 1000));
    if (diffSec < 60) return `${diffSec}s ago`;
    if (diffSec < 3600) return `${Math.floor(diffSec / 60)}m ago`;
    return new Date(ts).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
  };

  const userName = user?.displayName || user?.name || (user?.email ? user.email.split('@')[0] : 'User');

  if (!user) {
    return <Navigate to="/login" replace />;
  }

  return (
    <div className="layout-container">
      {isLoading && (
        <div className="layout-loader">
          <div className="loader-spinner">
            <div className="spinner-ring"></div>
            <div className="spinner-ring"></div>
            <div className="spinner-ring"></div>
          </div>
          <p className="loader-text">Loading Dashboard...</p>
        </div>
      )}

      {isMobileMenuOpen && (
        <div
          className="mobile-overlay"
          onClick={() => setIsMobileMenuOpen(false)}
        />
      )}

      <Sidebar
        isMobileOpen={isMobileMenuOpen}
        onClose={() => setIsMobileMenuOpen(false)}
      />

      <div className="layout-main">
        <header className="layout-header">
          <div className="header-left">
            <button
              className="header-menu-btn"
              onClick={() => setIsMobileMenuOpen(!isMobileMenuOpen)}
              aria-label="Toggle menu"
            >
              <span className={`hamburger ${isMobileMenuOpen ? 'active' : ''}`}>
                <span className="hamburger-line"></span>
                <span className="hamburger-line"></span>
                <span className="hamburger-line"></span>
              </span>
            </button>

            <div className="header-breadcrumb">
              <span className="breadcrumb-separator">/</span>
              <span className="breadcrumb-current">
                {location.pathname.split('/').pop() || 'Dashboard'}
              </span>
            </div>
          </div>

          <div className="header-right">
            {/* Functional Quick-Jump Search (⌘K / Ctrl+K) */}
            <div className="header-search-wrapper" ref={searchContainerRef}>
              <div className={`header-search ${searchOpen ? 'open' : ''}`}>
                <Search className="search-icon" size={15} />
                <input
                  ref={searchInputRef}
                  type="text"
                  className="search-input"
                  placeholder="Jump to page or session..."
                  value={searchQuery}
                  onFocus={() => {
                    setSearchOpen(true);
                    setBellOpen(false);
                    loadRecentSessions();
                  }}
                  onChange={(e) => {
                    setSearchQuery(e.target.value);
                    setSearchOpen(true);
                  }}
                  onKeyDown={handleSearchKeyDown}
                  aria-label="Quick search"
                />
                {searchQuery ? (
                  <button
                    type="button"
                    className="search-clear-btn"
                    onClick={() => setSearchQuery('')}
                    aria-label="Clear search"
                  >
                    <X size={13} />
                  </button>
                ) : (
                  <span className="search-shortcut">⌘K</span>
                )}
              </div>

              {searchOpen && (
                <div className="search-dropdown">
                  <div className="search-dropdown-header">
                    <span>Quick Jump</span>
                    <span className="search-hint">↑↓ Navigate • ↵ Open</span>
                  </div>
                  {searchResults.length === 0 ? (
                    <div className="search-empty">No matching pages or sessions</div>
                  ) : (
                    <div className="search-results-list">
                      {searchResults.map((item, idx) => {
                        const ItemIcon = item.Icon;
                        return (
                          <button
                            key={item.id}
                            type="button"
                            className={`search-result-item ${idx === activeIndex ? 'active' : ''}`}
                            onMouseEnter={() => setActiveIndex(idx)}
                            onClick={() => handleSelectResult(item)}
                          >
                            <div className="search-result-icon">
                              <ItemIcon size={15} />
                            </div>
                            <div className="search-result-text">
                              <span className="search-result-title">{item.title}</span>
                              <span className="search-result-subtitle">{item.subtitle}</span>
                            </div>
                            <span className="search-result-tag">{item.type}</span>
                          </button>
                        );
                      })}
                    </div>
                  )}
                </div>
              )}
            </div>

            {/* Functional Notifications Bell */}
            <div className="header-bell-wrapper" ref={bellContainerRef}>
              <button
                type="button"
                className="header-icon-btn"
                onClick={() => {
                  const nextOpen = !bellOpen;
                  setBellOpen(nextOpen);
                  setSearchOpen(false);
                  if (nextOpen && unreadCount > 0) {
                    markAllRead();
                  }
                }}
                aria-label="Notifications"
                title="Alert History"
              >
                <Bell size={18} />
                {unreadCount > 0 && <span className="notification-dot"></span>}
              </button>

              {bellOpen && (
                <div className="bell-dropdown">
                  <div className="bell-dropdown-header">
                    <span>Recent Alerts ({alertHistory.length})</span>
                    <div className="bell-actions">
                      {alertHistory.length > 0 && (
                        <>
                          <button type="button" onClick={markAllRead} title="Mark all read">
                            <CheckCheck size={14} />
                          </button>
                          <button type="button" onClick={clearAllAlerts} title="Clear all alerts">
                            <Trash2 size={14} />
                          </button>
                        </>
                      )}
                    </div>
                  </div>

                  {alertHistory.length === 0 ? (
                    <div className="bell-empty">
                      No posture, break, or hydration alerts yet.
                    </div>
                  ) : (
                    <div className="bell-list">
                      {alertHistory.map((a, idx) => (
                        <div key={`${a.type}-${a.timestamp}-${idx}`} className="bell-item">
                          <span className="bell-item-icon">{a.icon || '🔔'}</span>
                          <div className="bell-item-body">
                            <div className="bell-item-title">{a.title || a.type}</div>
                            <div className="bell-item-msg">{a.message}</div>
                            <div className="bell-item-time">{formatAlertTime(a.timestamp)}</div>
                          </div>
                        </div>
                      ))}
                    </div>
                  )}
                </div>
              )}
            </div>

            {/* User Profile */}
            <div className="header-profile">
              <div className="profile-avatar">
                <img
                  src={user?.photoURL || `https://ui-avatars.com/api/?name=${encodeURIComponent(userName)}&background=d47a5b&color=fff&size=32`}
                  alt={userName}
                  className="avatar-image"
                />
                <span className="avatar-status online"></span>
              </div>
              <div className="profile-info">
                <span className="profile-name">{userName}</span>
                <span className="profile-role">Active</span>
              </div>
            </div>

            {/* Logout Button */}
            <button
              className="header-logout-btn"
              onClick={logout}
              aria-label="Logout"
              title="Logout"
            >
              <i className="fa-solid fa-right-from-bracket"></i>
            </button>
          </div>
        </header>

        <main className="layout-content" ref={mainRef}>
          <div className="content-wrapper">
            <div className="page-content">
              <Outlet />
            </div>
          </div>
        </main>

        <footer className="layout-footer">
          <div className="footer-left">
            <span>© 2026 AI Ergonomics Monitor</span>
            <span className="footer-divider">|</span>
            <span>v2.2.0</span>
          </div>
          <div className="footer-right">
            <span className="footer-status">
              <span className="status-dot"></span>
              All systems operational
            </span>
          </div>
        </footer>
      </div>
    </div>
  );
}
