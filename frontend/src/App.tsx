import React, { useEffect, useState } from "react";
import { BrowserRouter, Navigate, Route, Routes } from "react-router-dom";
import { AuthProvider, useAuth } from "./context/AuthContext";
import { LoginPage } from "./pages/LoginPage";
import { CampaignConversationPage } from "./pages/CampaignConversationPage";
import { api } from "./services/api";

const AppRoutes: React.FC = () => {
  const { user, loading, configured } = useAuth();
  const [framework, setFramework] = useState("google_adk");

  useEffect(() => {
    api
      .health()
      .then((res) => setFramework(res.agent_framework))
      .catch(() => {});
  }, []);

  if (loading) {
    return (
      <div className="flex min-h-screen items-center justify-center bg-slate-950 text-slate-400">
        Loading Terminator...
      </div>
    );
  }

  // Allow local UI exploration when Supabase env vars are not yet configured,
  // while enforcing login whenever Supabase Auth is configured.
  const isAuthenticated = configured ? Boolean(user) : true;

  return (
    <Routes>
      <Route
        path="/login"
        element={isAuthenticated && configured ? <Navigate to="/" replace /> : <LoginPage />}
      />
      <Route
        path="/"
        element={
          isAuthenticated ? (
            <CampaignConversationPage framework={framework} />
          ) : (
            <Navigate to="/login" replace />
          )
        }
      />
      <Route path="*" element={<Navigate to="/" replace />} />
    </Routes>
  );
};

export function App() {
  return (
    <BrowserRouter>
      <AuthProvider>
        <AppRoutes />
      </AuthProvider>
    </BrowserRouter>
  );
}

export default App;
