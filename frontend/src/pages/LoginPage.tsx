import { FormEvent, useState } from "react";
import { Navigate } from "react-router-dom";
import { ApiError } from "../api";
import { useAuth } from "../auth";
import { useBranding } from "../branding";

export function LoginPage() {
  const { user, login } = useAuth();
  const { branding } = useBranding();
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState("");

  if (user) return <Navigate to="/" replace />;

  async function onSubmit(event: FormEvent) {
    event.preventDefault();
    setError("");
    try {
      await login(username, password);
    } catch (err) {
      setError(err instanceof ApiError ? err.message : "تعذر تسجيل الدخول");
    }
  }

  return (
    <div className="login-page">
      <form className="login-card" onSubmit={onSubmit}>
        <div className="login-brand">
          {branding?.logo && <img src={branding.logo} alt="" />}
          <div>
            <h1>{branding?.app_name || "\u00a0"}</h1>
            {branding?.app_tagline && <p>{branding.app_tagline}</p>}
          </div>
        </div>
        <p className="hint">سجل الدخول بحساب المدير أو الكاشير.</p>
        {error && <div className="error">{error}</div>}
        <div className="form-grid">
          <label>اسم المستخدم<input value={username} onChange={(event) => setUsername(event.target.value)} /></label>
          <label>كلمة المرور<input type="password" value={password} onChange={(event) => setPassword(event.target.value)} /></label>
          <button className="btn btn-primary" type="submit">دخول</button>
        </div>
      </form>
    </div>
  );
}
