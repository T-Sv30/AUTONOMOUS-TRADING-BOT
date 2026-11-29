import axios from 'axios';
import { getAccessToken, refreshSession, clearSession } from './session';

export const BACKEND_URL = process.env.REACT_APP_BACKEND_URL;
export const API_BASE_URL = `${BACKEND_URL}/api`;

export class ApiClientError extends Error {
  constructor({ code, message, requestId, status, details }) {
    super(message || 'API request failed');
    this.name = 'ApiClientError';
    this.code = code || 'API_ERROR';
    this.requestId = requestId || null;
    this.status = status || null;
    this.details = details || {};
  }
}

export function createRequestId() {
  if (typeof crypto !== 'undefined' && crypto.randomUUID) {
    return crypto.randomUUID();
  }
  return `req-${Date.now()}-${Math.random().toString(16).slice(2)}`;
}

export function normalizeApiError(error) {
  const response = error?.response;
  const envelope = response?.data?.error;
  const requestId = response?.headers?.['x-request-id'] || envelope?.request_id || null;

  if (envelope) {
    return new ApiClientError({
      code: envelope.code,
      message: envelope.message,
      requestId,
      status: response.status,
      details: envelope.details || {},
    });
  }

  if (response) {
    return new ApiClientError({
      code: `HTTP_${response.status}`,
      message: response.statusText || 'HTTP request failed',
      requestId,
      status: response.status,
      details: response.data || {},
    });
  }

  return new ApiClientError({
    code: 'NETWORK_ERROR',
    message: error?.message || 'Network request failed',
    requestId: null,
    status: null,
    details: {},
  });
}

export const apiClient = axios.create({
  baseURL: API_BASE_URL,
  timeout: 15000,
});

apiClient.interceptors.request.use((config) => {
  const token = getAccessToken();
  if (token) {
    config.headers.Authorization = `Bearer ${token}`;
  }
  config.headers['X-Request-ID'] = config.headers['X-Request-ID'] || createRequestId();
  return config;
});

apiClient.interceptors.response.use(
  (response) => response,
  async (error) => {
    const config = error?.config;
    const isAuthCall = typeof config?.url === 'string' && config.url.startsWith('/auth/');
    if (error?.response?.status === 401 && config && !isAuthCall) {
      if (config._retried) {
        clearSession();
        return Promise.reject(normalizeApiError(error));
      }
      config._retried = true;
      if (await refreshSession()) {
        return apiClient.request(config);
      }
      clearSession();
    }
    return Promise.reject(normalizeApiError(error));
  }
);

export async function login(email, password) {
  const response = await apiClient.post('/auth/login', { email, password }, { withCredentials: true });
  return response.data;
}

export async function signup({ email, password, inviteCode, acceptTerms }) {
  // A pasted code often carries spaces or a newline. A blank code is left out: only the
  // very first account on a new server signs up without one (it becomes the admin).
  const code = (inviteCode || '').trim();
  const body = { email, password, accept_terms: acceptTerms };
  if (code) {
    body.invite_code = code;
  }
  const response = await apiClient.post('/auth/signup', body, { withCredentials: true });
  return response.data;
}

export async function logoutRequest() {
  try {
    await apiClient.post('/auth/logout', null, { withCredentials: true });
  } catch {
    // Local sign-out proceeds regardless.
  }
}

export async function getTradingMode() {
  const response = await apiClient.get('/trading-mode');
  return response.data;
}

export async function getOperationalReadiness(strict = false) {
  const response = await apiClient.get(`/ops/readiness?strict=${strict ? 'true' : 'false'}`);
  return response.data;
}

export async function getWorkerStatus() {
  const response = await apiClient.get('/ops/workers');
  return response.data;
}

export async function getLiveReadonlyStatus() {
  const response = await apiClient.get('/live-readonly/status');
  return response.data;
}

export async function getPilotReadiness() {
  const response = await apiClient.get('/live-trading/pilot-readiness');
  return response.data;
}

export async function getPilotExpansionStatus() {
  const response = await apiClient.get('/live-trading/pilot/expansion-status');
  return response.data;
}

export async function getPilotPendingReconciliation(limit = 100) {
  const response = await apiClient.get(`/live-trading/pilot/pending-reconciliation?limit=${limit}`);
  return response.data;
}

export async function getPilotReports(limit = 100) {
  const response = await apiClient.get(`/live-trading/pilot/reports?limit=${limit}`);
  return response.data;
}

export async function getPilotSignoffs(limit = 100) {
  const response = await apiClient.get(`/live-trading/pilot/signoffs?limit=${limit}`);
  return response.data;
}

export async function resolvePilotReconciliation({ liveOrderId, resolution, notes }) {
  const response = await apiClient.post('/live-trading/pilot/resolve-reconciliation', {
    live_order_id: liveOrderId,
    resolution,
    notes,
  });
  return response.data;
}

export async function buildPilotReport(liveOrderId) {
  const response = await apiClient.post('/live-trading/pilot/report', {
    live_order_id: liveOrderId,
  });
  return response.data;
}

export async function signoffPilotReport({ liveOrderId, decision, notes }) {
  const response = await apiClient.post('/live-trading/pilot/signoff', {
    live_order_id: liveOrderId,
    decision,
    notes,
  });
  return response.data;
}

export async function emitPilotReconciliationAlerts() {
  const response = await apiClient.post('/live-trading/pilot/unresolved-reconciliation-alerts');
  return response.data;
}
