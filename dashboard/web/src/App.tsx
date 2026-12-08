import { useCallback, useEffect, useState } from "react";
import { api, setCsrf, setUnauthorizedHandler } from "./api";
import { ControlsProvider } from "./components/controls";
import { ToastProvider } from "./components/ui";
import { connectLive, disconnectLive, useLiveConnected } from "./live";
import { Accounts } from "./pages/Accounts";
import { Activity } from "./pages/Activity";
import { Competition } from "./pages/Competition";
import { Login } from "./pages/Login";
import { Overview } from "./pages/Overview";
import { Positions } from "./pages/Positions";
import { Rebalance } from "./pages/Rebalance";
import { Settings } from "./pages/Settings";
import { Skew } from "./pages/Skew";
import { Stats } from "./pages/Stats";
import { Strategy } from "./pages/Strategy";
import { Var } from "./pages/Var";

const PAGES = [
  ["overview", "Overview"],
  ["accounts", "Accounts"],
  ["positions", "Positions"],
  ["skew", "Перекіс"],
  ["stats", "Статистика"],
  ["rebalance", "Ребаланс"],
  ["strategy", "Strategy"],
  ["activity", "Activity / Logs"],
  ["competition", "Competition"],
  ["var", "VAR дроп"],
  ["settings", "Settings"],
] as const;

type Page = (typeof PAGES)[number][0];

function currentPage(): Page {
  const h = window.location.hash.replace("#/", "");
  return (PAGES.find(([k]) => k === h)?.[0] ?? "overview") as Page;
}

export function App() {
  const [user, setUser] = useState<string | null | undefined>(undefined);
  const [page, setPage] = useState<Page>(currentPage());
  const [menuOpen, setMenuOpen] = useState(false);

  const loggedOut = useCallback(() => {
    setCsrf(null);
    disconnectLive();
    setUser(null);
  }, []);

  useEffect(() => {
    setUnauthorizedHandler(loggedOut);
    api.get<{ username: string; csrf: string }>("/api/auth/me").then(
      (me) => {
        setCsrf(me.csrf);
        setUser(me.username);
      },
      () => setUser(null),
    );
  }, [loggedOut]);

  useEffect(() => {
    const onHash = () => setPage(currentPage());
    window.addEventListener("hashchange", onHash);
    return () => window.removeEventListener("hashchange", onHash);
  }, []);

  useEffect(() => {
    if (user) connectLive();
  }, [user]);

  const go = (p: string) => {
    window.location.hash = `#/${p}`;
    setMenuOpen(false);
  };

  const logout = async () => {
    try {
      await api.post("/api/auth/logout");
    } finally {
      loggedOut();
    }
  };

  if (user === undefined) return <div className="boot">…</div>;
  if (user === null)
    return (
      <ToastProvider>
        <Login
          onLogin={(u, csrf) => {
            setCsrf(csrf);
            setUser(u);
          }}
        />
      </ToastProvider>
    );

  return (
    <ToastProvider>
      <ControlsProvider>
        <div className={`layout ${menuOpen ? "menu-open" : ""}`}>
          <aside className="sidebar">
            <div className="brand">
              <span className="logo">Ω</span> Omni Control
            </div>
            <nav>
              {PAGES.map(([key, label]) => (
                <button key={key} className={`nav-item ${page === key ? "active" : ""}`} onClick={() => go(key)}>
                  {label}
                </button>
              ))}
            </nav>
            <div className="sidebar-foot">
              <LiveIndicator />
              <div className="small muted">{user}</div>
              <button className="link small" onClick={logout}>
                Вийти
              </button>
            </div>
          </aside>
          <div className="menu-backdrop" onClick={() => setMenuOpen(false)} />
          <button className="menu-toggle" onClick={() => setMenuOpen((o) => !o)} aria-label="Меню">
            ☰
          </button>
          <main className="main">
            {page === "overview" && <Overview go={go} />}
            {page === "accounts" && <Accounts />}
            {page === "positions" && <Positions />}
            {page === "skew" && <Skew />}
            {page === "stats" && <Stats />}
            {page === "rebalance" && <Rebalance />}
            {page === "strategy" && <Strategy />}
            {page === "activity" && <Activity />}
            {page === "competition" && <Competition />}
            {page === "var" && <Var />}
            {page === "settings" && <Settings onLoggedOut={loggedOut} />}
          </main>
        </div>
      </ControlsProvider>
    </ToastProvider>
  );
}

function LiveIndicator() {
  const live = useLiveConnected();
  return (
    <div className="small">
      <span className={`dot ${live ? "ok" : "err"}`} /> {live ? "live" : "reconnecting…"}
    </div>
  );
}
