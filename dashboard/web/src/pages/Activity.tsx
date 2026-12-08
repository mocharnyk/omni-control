import { useEffect, useState } from "react";
import { api, type EventItem } from "../api";
import { time } from "../format";
import { useOnEvent } from "../live";

const EVENTS = [
  "worker_started",
  "worker_stopped",
  "worker_crashed",
  "worker_restart",
  "login_success",
  "login_failure",
  "proxy_test",
  "position_opened",
  "position_closed",
  "trade",
  "pnl",
  "api_error",
  "network_error",
  "cloudflare",
  "config_changed",
  "account_changed",
  "emergency_close",
  "close",
  "auth",
  "log",
];

export function EventRow({ e, compact }: { e: EventItem; compact?: boolean }) {
  return (
    <div className={`event lvl-${e.level} ${compact ? "compact" : ""}`}>
      <span className="ev-time mono">{time(e.ts)}</span>
      <span className="ev-src">{[e.worker, e.account].filter(Boolean).join(" / ") || "system"}</span>
      <span className="ev-type">{e.event}</span>
      <span className="ev-msg">{e.message}</span>
    </div>
  );
}

export function Activity() {
  const [items, setItems] = useState<EventItem[]>([]);
  const [level, setLevel] = useState("");
  const [event, setEvent] = useState("");
  const [account, setAccount] = useState("");
  const [worker, setWorker] = useState("");
  const [done, setDone] = useState(false);

  const query = (before?: number) => {
    const p = new URLSearchParams({ limit: "200" });
    if (level) p.set("level", level);
    if (event) p.set("event", event);
    if (account) p.set("account", account);
    if (worker) p.set("worker", worker);
    if (before) p.set("before", String(before));
    return `/api/events?${p}`;
  };

  useEffect(() => {
    api.get<EventItem[]>(query()).then((xs) => {
      setItems(xs);
      setDone(xs.length < 200);
    });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [level, event, account, worker]);

  useOnEvent((e) => {
    if (level && e.level !== level) return;
    if (event && e.event !== event) return;
    if (account && e.account !== account) return;
    if (worker && e.worker !== worker) return;
    setItems((xs) => [e, ...xs].slice(0, 2000));
  });

  const more = () => {
    const last = items[items.length - 1];
    if (!last?.id) return;
    api.get<EventItem[]>(query(last.id)).then((xs) => {
      setItems((cur) => [...cur, ...xs]);
      setDone(xs.length < 200);
    });
  };

  return (
    <div className="page">
      <div className="page-head">
        <h1>Activity / Logs</h1>
        <div className="actions">
          <select className="input small" value={level} onChange={(e) => setLevel(e.target.value)} aria-label="Level">
            <option value="">Усі рівні</option>
            {["error", "warning", "success", "info", "debug"].map((l) => (
              <option key={l}>{l}</option>
            ))}
          </select>
          <select className="input small" value={event} onChange={(e) => setEvent(e.target.value)} aria-label="Event">
            <option value="">Усі події</option>
            {EVENTS.map((x) => (
              <option key={x}>{x}</option>
            ))}
          </select>
          <input className="input small" placeholder="account" value={account} onChange={(e) => setAccount(e.target.value.trim())} />
          <input className="input small" placeholder="worker (група)" value={worker} onChange={(e) => setWorker(e.target.value.trim())} />
        </div>
      </div>
      <div className="card flush events">
        <div className="event head">
          <span>Timestamp</span>
          <span>Worker / Account</span>
          <span>Event</span>
          <span>Message</span>
        </div>
        {items.map((e, i) => (
          <EventRow key={e.id ?? `live-${i}`} e={e} />
        ))}
        {!done && (
          <button className="btn small center" onClick={more}>
            Завантажити ще
          </button>
        )}
      </div>
      <p className="muted small">
        Private keys, proxy credentials, tokens і cookies вирізаються з усіх повідомлень до збереження (redaction на сервері).
      </p>
    </div>
  );
}
