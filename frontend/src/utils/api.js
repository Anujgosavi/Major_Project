// src/utils/api.js
// Centralized fetch wrapper that auto-injects JWT Authorization headers

export const API_BASE = (typeof window !== 'undefined' && window.location.port === '3000') ? 'http://localhost:5000' : '';

export const getAuthHeader = () => {
  const token = localStorage.getItem('ergonomics_token');
  return token ? { Authorization: `Bearer ${token}` } : {};
};

const api = {
  get: (url, options = {}) =>
    fetch(`${API_BASE}${url}`, {
      ...options,
      headers: {
        'Content-Type': 'application/json',
        ...getAuthHeader(),
        ...(options.headers || {}),
      },
    }),

  post: (url, body, options = {}) =>
    fetch(`${API_BASE}${url}`, {
      method: 'POST',
      ...options,
      headers: {
        'Content-Type': 'application/json',
        ...getAuthHeader(),
        ...(options.headers || {}),
      },
      body: body !== undefined ? JSON.stringify(body) : undefined,
    }),

  delete: (url) =>
    fetch(`${API_BASE}${url}`, {
      method: 'DELETE',
      headers: {
        'Content-Type': 'application/json',
        ...getAuthHeader(),
      },
    }),

  stream: (url, signal) =>
    fetch(`${API_BASE}${url}`, {
      method: 'GET',
      signal,
      headers: {
        Accept: 'text/event-stream',
        ...getAuthHeader(),
      },
    }),

  downloadUrl: (url) => {
    const token = localStorage.getItem('ergonomics_token');
    if (!token) return `${API_BASE}${url}`;
    const sep = url.includes('?') ? '&' : '?';
    return `${API_BASE}${url}${sep}token=${encodeURIComponent(token)}`;
  },

  openDownload: (url) => {
    window.open(api.downloadUrl(url), '_blank', 'noopener,noreferrer');
  },

  stopKeepalive: () => {
    const token = localStorage.getItem('ergonomics_token');
    if (!token) return;
    try {
      fetch(`${API_BASE}/api/stop_beacon`, {
        method: 'POST',
        keepalive: true,
        headers: {
          'Content-Type': 'application/json',
          Authorization: `Bearer ${token}`,
        },
        body: JSON.stringify({ token }),
      }).catch(() => {});
    } catch (e) {}
  },
};

export default api;
