import axios from 'axios';
import { apiClient } from '../lib/apiClient';
import {
  getAccessToken,
  setSession,
  clearSession,
  refreshSession,
  onSessionChange,
} from '../lib/session';

const okRefresh = { data: { access_token: 'new-token', user: { email: 'a@b.c' } } };

afterEach(() => {
  jest.restoreAllMocks();
  clearSession();
  localStorage.clear();
});

describe('session', () => {
  test('concurrent refreshSession calls share one request', async () => {
    let resolve;
    const post = jest.spyOn(axios, 'post').mockReturnValue(new Promise((r) => { resolve = r; }));
    const first = refreshSession();
    const second = refreshSession();
    resolve(okRefresh);
    await expect(Promise.all([first, second])).resolves.toEqual([true, true]);
    expect(post).toHaveBeenCalledTimes(1);
    expect(post.mock.calls[0][2].withCredentials).toBe(true);
    expect(getAccessToken()).toBe('new-token');
  });

  test('failed refresh clears the session and returns false', async () => {
    setSession({ access_token: 'old', user: {} });
    jest.spyOn(axios, 'post').mockRejectedValue(new Error('401'));
    await expect(refreshSession()).resolves.toBe(false);
    expect(getAccessToken()).toBeNull();
  });

  test('setSession writes nothing to localStorage and notifies listeners', () => {
    const listener = jest.fn();
    const off = onSessionChange(listener);
    setSession({ access_token: 't', user: { email: 'x' } });
    off();
    expect(localStorage.length).toBe(0);
    expect(listener).toHaveBeenCalledWith({ user: { email: 'x' }, authenticated: true });
  });
});

describe('apiClient 401 handling', () => {
  const makeAdapter = (statuses) => {
    const adapter = jest.fn(async (config) => {
      const status = statuses.shift();
      const response = { data: {}, status, statusText: '', headers: {}, config };
      if (status >= 400) {
        const err = new Error(`status ${status}`);
        err.config = config;
        err.response = response;
        throw err;
      }
      return response;
    });
    apiClient.defaults.adapter = adapter;
    return adapter;
  };

  test('one 401 triggers one refresh and one retry with the new token', async () => {
    setSession({ access_token: 'old', user: {} });
    const adapter = makeAdapter([401, 200]);
    const post = jest.spyOn(axios, 'post').mockResolvedValue(okRefresh);
    const response = await apiClient.get('/trading-mode');
    expect(response.status).toBe(200);
    expect(post).toHaveBeenCalledTimes(1);
    expect(adapter).toHaveBeenCalledTimes(2);
    expect(adapter.mock.calls[1][0].headers.Authorization).toBe('Bearer new-token');
  });

  test('a second 401 clears the session without another refresh', async () => {
    setSession({ access_token: 'old', user: {} });
    const adapter = makeAdapter([401, 401]);
    const post = jest.spyOn(axios, 'post').mockResolvedValue(okRefresh);
    await expect(apiClient.get('/trading-mode')).rejects.toMatchObject({ status: 401 });
    expect(post).toHaveBeenCalledTimes(1);
    expect(adapter).toHaveBeenCalledTimes(2);
    expect(getAccessToken()).toBeNull();
  });
});
