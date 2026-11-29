import React from 'react';
import { createRoot } from 'react-dom/client';
import { act } from 'react-dom/test-utils';
import { apiClient } from '../lib/apiClient';
import { getAccessToken, clearSession } from '../lib/session';
import Auth from '../components/Auth';

jest.mock('../components/ui/button', () => ({
  Button: (props) => <button {...props} />,
}));
jest.mock('../components/ui/input', () => ({
  Input: (props) => <input {...props} />,
}));
jest.mock('../components/ui/card', () => ({
  Card: (props) => <div {...props} />,
}));

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

let container;
let root;

beforeEach(() => {
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
});

afterEach(() => {
  act(() => root.unmount());
  container.remove();
  jest.restoreAllMocks();
  clearSession();
  localStorage.clear();
});

const q = (id) => container.querySelector(`[data-testid="${id}"]`);

const type = (el, value) => {
  const proto = Object.getPrototypeOf(el);
  Object.getOwnPropertyDescriptor(proto, 'value').set.call(el, value);
  act(() => {
    el.dispatchEvent(new Event('input', { bubbles: true }));
  });
};

describe('signup form', () => {
  test('submit stays disabled until terms are ticked and body carries invite_code', async () => {
    const post = jest
      .spyOn(apiClient, 'post')
      .mockResolvedValue({ data: { access_token: 'tok', user: { email: 'a@b.co' } } });
    act(() => root.render(<Auth />));
    act(() => q('toggle-auth-mode').click());

    expect(q('auth-submit-button').disabled).toBe(true);
    type(q('email-input'), 'a@b.co');
    type(q('password-input'), 'password123');
    type(q('invite-code-input'), '  INV-1\n');
    expect(q('auth-submit-button').disabled).toBe(true);

    act(() => q('accept-terms-checkbox').click());
    expect(q('auth-submit-button').disabled).toBe(false);
    expect(container.querySelector('a[rel="noopener noreferrer"]').textContent).toBe('member terms');

    await act(async () => {
      q('auth-submit-button').click();
    });
    expect(post).toHaveBeenCalledWith(
      '/auth/signup',
      { email: 'a@b.co', password: 'password123', invite_code: 'INV-1', accept_terms: true },
      { withCredentials: true }
    );
    expect(getAccessToken()).toBe('tok');
    expect(localStorage.length).toBe(0);
  });

  test('invite code is optional so the first admin can sign up, and a blank code is not sent', async () => {
    const post = jest
      .spyOn(apiClient, 'post')
      .mockResolvedValue({ data: { access_token: 'tok', user: { email: 'first@b.co' } } });
    act(() => root.render(<Auth />));
    act(() => q('toggle-auth-mode').click());

    expect(q('invite-code-input').required).toBe(false);
    type(q('email-input'), 'first@b.co');
    type(q('password-input'), 'password123');
    type(q('invite-code-input'), '   ');
    act(() => q('accept-terms-checkbox').click());
    expect(q('auth-submit-button').disabled).toBe(false);

    await act(async () => {
      q('auth-submit-button').click();
    });
    expect(post).toHaveBeenCalledWith(
      '/auth/signup',
      { email: 'first@b.co', password: 'password123', accept_terms: true },
      { withCredentials: true }
    );
  });
});
