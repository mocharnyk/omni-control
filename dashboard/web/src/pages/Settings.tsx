import { useState } from "react";
import { api, type SystemInfo } from "../api";
import { TelegramSettings, type TelegramConfig } from "../components/telegram";
import { useToast } from "../components/ui";
import { duration } from "../format";
import { useResource } from "../live";

type SettingsData = {
  captcha_key_set: boolean;
  solver: "astrum" | "shared";
  telemetry: string;
  telegram: TelegramConfig;
  restart_policy: { max_restarts: number; backoff_sec: number; window_sec: number };
  stop_timeout_sec: number;
  monitor_interval_sec: number;
};

export function Settings({ onLoggedOut }: { onLoggedOut: () => void }) {
  const { data, reload } = useResource<SettingsData>("/api/settings", ["strategy"]);
  const { data: sys } = useResource<SystemInfo>("/api/system", ["workers"], 15000);
  const toast = useToast();
  const [captcha, setCaptcha] = useState("");
  const [pw, setPw] = useState({ current: "", next: "", repeat: "" });

  const saveCaptcha = async (value: string) => {
    try {
      const r = await api.put<{ captcha_key_set: boolean; restart_required: { name: string }[] }>("/api/settings/captcha-key", { value });
      setCaptcha("");
      reload();
      toast(
        "ok",
        (r.captcha_key_set ? "captcha_key збережено" : "captcha_key видалено") +
          (r.restart_required.length ? ` · перезапустіть workers: ${r.restart_required.map((g) => g.name).join(", ")}` : ""),
      );
    } catch (e) {
      toast("err", (e as Error).message);
    }
  };

  const changePassword = async () => {
    if (pw.next !== pw.repeat) return toast("err", "Нові паролі не збігаються");
    try {
      await api.post("/api/auth/password", { current: pw.current, new: pw.next });
      toast("ok", "Пароль змінено. Увійдіть знову.");
      onLoggedOut();
    } catch (e) {
      toast("err", (e as Error).message);
    }
  };

  return (
    <div className="page">
      <div className="page-head">
        <h1>Settings</h1>
      </div>
      {data && <TelegramSettings config={data.telegram} reload={reload} />}

      <div className="grid2">
        <div className="card">
          <div className="card-head">
            <h2>Cloudflare solver</h2>
          </div>
          <p>
            Зараз:{" "}
            <b>{data?.solver === "astrum" ? "власний Astrum captcha_key" : "shared solver автора delta-farmer (безкоштовно)"}</b>
          </p>
          <p className="muted small">
            При Cloudflare Managed Challenge solver отримує URL proxy (з логіном/паролем), щоб пройти перевірку з того самого IP. З власним ключем
            proxy бачить тільки Astrum. Ключ шифрується на сервері і передається workers через env <code>CAPTCHA_KEY</code>. Нове значення діє
            після restart workers.
          </p>
          <div className="row">
            <input
              className="input mono"
              type="password"
              autoComplete="off"
              placeholder={data?.captcha_key_set ? "••••••••  (встановлено)" : "Astrum captcha_key"}
              value={captcha}
              onChange={(e) => setCaptcha(e.target.value)}
            />
            <button className="btn primary" disabled={!captcha} onClick={() => saveCaptcha(captcha)}>
              Зберегти
            </button>
            {data?.captcha_key_set && (
              <button className="btn" onClick={() => saveCaptcha("")}>
                Видалити
              </button>
            )}
          </div>
        </div>

        <div className="card">
          <div className="card-head">
            <h2>Пароль dashboard</h2>
          </div>
          <form className="form" onSubmit={(e) => (e.preventDefault(), changePassword())}>
            <input className="input" type="password" autoComplete="current-password" placeholder="Поточний пароль" value={pw.current} onChange={(e) => setPw({ ...pw, current: e.target.value })} />
            <input className="input" type="password" autoComplete="new-password" placeholder="Новий пароль (≥12 символів)" value={pw.next} onChange={(e) => setPw({ ...pw, next: e.target.value })} />
            <input className="input" type="password" autoComplete="new-password" placeholder="Повторіть" value={pw.repeat} onChange={(e) => setPw({ ...pw, repeat: e.target.value })} />
            <button className="btn" disabled={!pw.current || pw.next.length < 12}>
              Змінити пароль
            </button>
          </form>
        </div>
      </div>

      <div className="card">
        <div className="card-head">
          <h2>Runtime (задається через env на сервері)</h2>
        </div>
        {data && (
          <div className="kv">
            <div>
              <span>Restart policy</span>
              <b>
                max {data.restart_policy.max_restarts} за {duration(data.restart_policy.window_sec)}, backoff від {data.restart_policy.backoff_sec}s (×2)
              </b>
            </div>
            <div>
              <span>Stop timeout (SIGINT → kill)</span>
              <b>{data.stop_timeout_sec}s</b>
            </div>
            <div>
              <span>Monitoring interval</span>
              <b>{data.monitor_interval_sec}s / account</b>
            </div>
            <div>
              <span>Telemetry delta-farmer</span>
              <b>вимкнена (DF_TELEMETRY=0)</b>
            </div>
            {sys && (
              <div>
                <span>Dashboard uptime</span>
                <b>{duration(sys.uptime_sec)}</b>
              </div>
            )}
          </div>
        )}
      </div>
    </div>
  );
}
