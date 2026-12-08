// Telegram alerts settings: bot token (write-only), chat id, categories, periodic summary.
import { useEffect, useState } from "react";
import { api } from "../api";
import { useToast } from "./ui";

export type TelegramConfig = {
  configured: boolean;
  chat_id: string;
  categories: string[];
  summary_hours: number;
  enabled: boolean;
  last_error: string | null;
  sent: number;
  available: Record<string, string>;
};

const SUMMARY = [
  [0, "вимкнено"],
  [1, "щогодини"],
  [3, "кожні 3 год"],
  [6, "кожні 6 год"],
  [12, "кожні 12 год"],
  [24, "раз на добу"],
] as const;

export function TelegramSettings({ config, reload }: { config: TelegramConfig; reload: () => void }) {
  const toast = useToast();
  const [token, setToken] = useState("");
  const [chatId, setChatId] = useState(config.chat_id);
  const [categories, setCategories] = useState<string[]>(config.categories);
  const [summary, setSummary] = useState(config.summary_hours);
  const [enabled, setEnabled] = useState(config.enabled);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    setChatId(config.chat_id);
    setCategories(config.categories);
    setSummary(config.summary_hours);
    setEnabled(config.enabled);
  }, [config.chat_id, config.categories, config.summary_hours, config.enabled]);

  const save = async () => {
    setBusy(true);
    try {
      await api.put("/api/settings/telegram", { token: token || null, chat_id: chatId, categories, summary_hours: summary, enabled });
      setToken("");
      toast("ok", "Telegram збережено");
      reload();
    } catch (e) {
      toast("err", (e as Error).message);
    } finally {
      setBusy(false);
    }
  };

  const test = async () => {
    try {
      await api.post("/api/settings/telegram/test");
      toast("ok", "Тестове повідомлення надіслано — перевірте чат");
    } catch (e) {
      toast("err", (e as Error).message);
    }
  };

  const remove = async () => {
    try {
      await api.put("/api/settings/telegram", { remove: true });
      toast("ok", "Telegram відключено");
      reload();
    } catch (e) {
      toast("err", (e as Error).message);
    }
  };

  const toggle = (c: string) => setCategories((xs) => (xs.includes(c) ? xs.filter((x) => x !== c) : [...xs, c]));

  return (
    <div className="card">
      <div className="card-head">
        <h2>Telegram сповіщення</h2>
        <span className={`badge ${config.configured ? (config.enabled ? "ok" : "warn") : "muted"}`}>
          {config.configured ? (config.enabled ? "увімкнено" : "на паузі") : "не налаштовано"}
        </span>
      </div>
      <details className="small muted">
        <summary>Як отримати token і chat_id</summary>
        <ol>
          <li>
            У Telegram напишіть <code>@BotFather</code> → <code>/newbot</code> → отримаєте token виду <code>123456789:AA…</code>.
          </li>
          <li>Додайте бота в потрібний чат/групу (або напишіть боту в особисті) і надішліть туди будь-яке повідомлення.</li>
          <li>
            Відкрийте <code>https://api.telegram.org/bot&lt;token&gt;/getUpdates</code> — у відповіді <code>"chat":{"{"}"id": …{"}"}</code>. Для
            груп id від'ємний, напр. <code>-1001234567890</code>.
          </li>
        </ol>
      </details>
      <form className="form" autoComplete="off" onSubmit={(e) => (e.preventDefault(), save())}>
        <label>
          Bot token {config.configured && <span className="small">(збережений; введіть новий лише щоб замінити)</span>}
          <input
            className="input mono"
            type="password"
            autoComplete="off"
            value={token}
            onChange={(e) => setToken(e.target.value)}
            placeholder={config.configured ? "••••••••  (не змінювати)" : "123456789:AA…"}
          />
        </label>
        <label>
          Chat ID
          <input className="input mono" value={chatId} onChange={(e) => setChatId(e.target.value)} placeholder="-1001234567890" />
        </label>
        <div className="tg-cats">
          {Object.entries(config.available).map(([key, label]) => (
            <label key={key} className="check small">
              <input type="checkbox" checked={categories.includes(key)} onChange={() => toggle(key)} /> {label}
            </label>
          ))}
        </div>
        <label>
          Зведення (групи, баланс, позиції, обсяг і витрати за день)
          <select className="input" value={summary} onChange={(e) => setSummary(Number(e.target.value))}>
            {SUMMARY.map(([v, l]) => (
              <option key={v} value={v}>
                {l}
              </option>
            ))}
          </select>
        </label>
        <label className="check">
          <input type="checkbox" checked={enabled} onChange={(e) => setEnabled(e.target.checked)} /> Надсилати сповіщення
        </label>
        <div className="row">
          <button className="btn primary" disabled={busy || (!config.configured && !token) || !chatId}>
            Зберегти
          </button>
          <button type="button" className="btn" disabled={!config.configured} onClick={test}>
            Надіслати тест
          </button>
          {config.configured && (
            <button type="button" className="btn ghost-danger" onClick={remove}>
              Відключити
            </button>
          )}
        </div>
        <div className="small muted">
          Надіслано: {config.sent}
          {config.last_error && <span className="neg"> · остання помилка: {config.last_error}</span>}
        </div>
      </form>
    </div>
  );
}
