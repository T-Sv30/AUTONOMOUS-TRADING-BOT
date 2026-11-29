import React, { useState, useEffect } from 'react';
import { BrowserRouter, Routes, Route, Navigate } from 'react-router-dom';
import './App.css';
import Auth from './components/Auth';
import Dashboard from './components/Dashboard';
import PilotReviewPage from './components/PilotReviewPage';
import { Toaster } from './components/ui/sonner';
import { apiClient, API_BASE_URL, logoutRequest } from './lib/apiClient';
import { clearSession, getAccessToken, getUser, onSessionChange, refreshSession } from './lib/session';

function App() {
  const [loading, setLoading] = useState(true);
  const [session, setSessionState] = useState({ user: getUser(), authenticated: Boolean(getAccessToken()) });

  useEffect(() => {
    localStorage.removeItem('token');
    localStorage.removeItem('user');
    const unsubscribe = onSessionChange(setSessionState);
    let active = true;
    refreshSession().finally(() => {
      if (active) setLoading(false);
    });
    return () => {
      active = false;
      unsubscribe();
    };
  }, []);

  const isAuthenticated = session.authenticated;
  const user = session.user;

  const handleLogout = async () => {
    await logoutRequest();
    clearSession();
  };

  if (loading) {
    return (
      <div className="App flex items-center justify-center min-h-screen">
        <div className="text-center">
          <div className="animate-spin rounded-full h-12 w-12 border-b-2 border-primary mx-auto"></div>
          <p className="mt-4 text-muted-foreground">Loading...</p>
        </div>
      </div>
    );
  }

  return (
    <div className="App">
      <Toaster position="top-right" richColors />
      <BrowserRouter>
        <Routes>
          <Route
            path="/"
            element={
              isAuthenticated ? (
                <Navigate to="/dashboard" replace />
              ) : (
                <Auth />
              )
            }
          />
          <Route
            path="/dashboard"
            element={
              isAuthenticated ? (
                <Dashboard user={user} onLogout={handleLogout} />
              ) : (
                <Navigate to="/" replace />
              )
            }
          />
          <Route
            path="/pilot-review"
            element={
              isAuthenticated ? (
                <PilotReviewPage user={user} onLogout={handleLogout} />
              ) : (
                <Navigate to="/" replace />
              )
            }
          />
        </Routes>
      </BrowserRouter>
    </div>
  );
}

export default App;
export const API = API_BASE_URL;
export { apiClient };
