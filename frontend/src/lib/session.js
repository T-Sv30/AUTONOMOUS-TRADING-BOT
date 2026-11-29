import axios from 'axios';

// Access token and user live in memory only. The refresh token is an httpOnly
// cookie managed by the backend, so nothing here touches web storage.
const API_URL = `${process.env.REACT_APP_BACKEND_URL}/api`;

let accessToken = null;
let currentUser = null;
let inFlight = null;
const listeners = new Set();

function notify() {
  listeners.forEach((listener) => listener({ user: currentUser, authenticated: Boolean(accessToken) }));
}

export function getAccessToken() {
  return accessToken;
}

export function getUser() {
  return currentUser;
}

export function setSession({ access_token, user }) {
  accessToken = access_token || null;
  if (user !== undefined) {
    currentUser = user;
  }
  notify();
}

export function clearSession() {
  accessToken = null;
  currentUser = null;
  notify();
}

export function onSessionChange(listener) {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

async function requestRefresh() {
  try {
    const response = await axios.post(`${API_URL}/auth/refresh`, null, {
      withCredentials: true,
      timeout: 15000,
    });
    setSession(response.data);
    return true;
  } catch {
    clearSession();
    return false;
  }
}

// Rotating refresh tokens: reuse signs the user out everywhere, so two
// refreshes must never run with the same cookie. Callers in one tab share a
// promise; tabs are serialized with a Web Lock when the browser has one.
export function refreshSession() {
  if (!inFlight) {
    const run = () => requestRefresh();
    const locks = typeof navigator !== 'undefined' ? navigator.locks : undefined;
    const task = locks && locks.request ? locks.request('rt-refresh', run) : run();
    inFlight = Promise.resolve(task).finally(() => {
      inFlight = null;
    });
  }
  return inFlight;
}
