import { useState } from "react";
import { NavLink } from "react-router-dom";
import { useAuth } from "../auth";
import { useBranding } from "../branding";
import { PasswordDialog } from "./PasswordDialog";

const LINKS = [
  { to: "/", label: "📊 لوحة التحكم", end: true, managerOnly: false },
  { to: "/pos", label: "🛒 نقطة البيع (POS)", end: false, managerOnly: false },
  { to: "/sales", label: "🧾 فواتير المبيعات", end: false, managerOnly: true },
  { to: "/inventory", label: "📦 المخزون والمنتجات", end: true, managerOnly: true },
  { to: "/inventory/configuration", label: "🧾 تهيئة المخزون", end: false, managerOnly: true },
  { to: "/suppliers", label: "🚚 المورّدون والمشتريات", end: false, managerOnly: true },
  { to: "/customers", label: "👥 العملاء والولاء", end: false, managerOnly: true },
  { to: "/analytics", label: "📈 التحليلات والتقارير", end: false, managerOnly: true },
  { to: "/pos-analysis", label: "⏱️ تحليل نقاط البيع", end: false, managerOnly: true },
  { to: "/investors", label: "💼 الممولين", end: false, managerOnly: true },
  { to: "/users", label: "👤 المستخدمون", end: false, managerOnly: true },
  { to: "/settings", label: "⚙️ الإعدادات", end: false, managerOnly: true },
];

export function Layout({ children }: { children: React.ReactNode }) {
  const { user, logout } = useAuth();
  const { branding } = useBranding();
  const [passwordOpen, setPasswordOpen] = useState(false);
  const [passwordNotice, setPasswordNotice] = useState("");
  const links = LINKS.filter((link) => user?.role === "manager" || !link.managerOnly);

  return (
    <div className="app-shell">
      <aside className="sidebar">
        <div className="logo">
          {branding?.logo && <img src={branding.logo} alt="" />}
          <div>
            <strong>{branding && !branding.logo && "🏬 "}{branding?.app_name}</strong>
            {branding?.app_tagline && <span>{branding.app_tagline}</span>}
          </div>
        </div>
        <nav className="nav">
          {links.map((link) => (
            <NavLink key={link.to} to={link.to} end={link.end} className={({ isActive }) => (isActive ? "active" : "")}>
              {link.label}
            </NavLink>
          ))}
        </nav>
        <div className="sidebar-footer">
          <p>{user?.role === "manager" ? "👤 مدير النظام" : "👤 الكاشير"}: {user?.username}</p>
          <p className="ok">🟢 قاعدة البيانات متصلة</p>
          {passwordNotice && <p className="ok" role="status">{passwordNotice}</p>}
          <button className="sidebar-link" onClick={() => { setPasswordNotice(""); setPasswordOpen(true); }}>🔑 تغيير كلمة المرور</button>
          <button className="danger-link" onClick={() => logout()}>🚪 تسجيل الخروج</button>
        </div>
      </aside>
      <main className="content">{children}</main>
      {passwordOpen && <PasswordDialog onClose={() => setPasswordOpen(false)} onSaved={(message) => { setPasswordOpen(false); setPasswordNotice(message); }} />}
    </div>
  );
}
