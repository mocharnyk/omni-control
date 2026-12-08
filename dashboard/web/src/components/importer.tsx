// Bulk account import: paste lines, check, import (all-or-nothing), watch background tests.
import { useEffect, useState } from "react";
import { api, type Job } from "../api";
import { useOnJob } from "../live";
import { Modal } from "./ui";

type CheckRow = { line: number; name: string | null; address: string | null; proxy_display: string | null; ok: boolean; error: string | null };
type CheckResult = { rows: CheckRow[]; count: number; valid: boolean };
type ImportItem = { account_id: number; name: string; state: string; detail: string | null };
type ImportJob = Omit<Job, "items" | "stopped_groups"> & { items: ImportItem[]; groups: string[] };

const EXAMPLE = `# один account на рядок: name, privkey, proxy  або  privkey, proxy
# acc21, 0x…64 hex…, http://user:pass@host:port
# 0x…64 hex…, host:port:user:pass`;

export function ImportDialog({ onClose, onDone }: { onClose: () => void; onDone: () => void }) {
  const [text, setText] = useState("");
  const [prefix, setPrefix] = useState("omni");
  const [enabled, setEnabled] = useState(true);
  const [groupSize, setGroupSize] = useState<number | "">("");
  const [groupPrefix, setGroupPrefix] = useState("g");
  const [check, setCheck] = useState<CheckResult | null>(null);
  const [checkedFor, setCheckedFor] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [job, setJob] = useState<ImportJob | null>(null);

  useOnJob((j) => {
    if (job && j.id === job.id) setJob(j as unknown as ImportJob);
  });
  useEffect(() => {
    if (!job || job.status !== "running") return;
    const id = setInterval(() => api.get<ImportJob>(`/api/jobs/${job.id}`).then(setJob, () => {}), 3000);
    return () => clearInterval(id);
  }, [job]);

  const body = () => ({ text, prefix, enabled, group_size: groupSize === "" ? null : groupSize, group_prefix: groupPrefix });

  const runCheck = async () => {
    setBusy(true);
    setError(null);
    try {
      setCheck(await api.post<CheckResult>("/api/accounts/import/check", body()));
      setCheckedFor(JSON.stringify(body()));
    } catch (e) {
      setError((e as Error).message);
      setCheck(null);
    } finally {
      setBusy(false);
    }
  };

  const runImport = async () => {
    setBusy(true);
    setError(null);
    try {
      const j = await api.post<ImportJob>("/api/accounts/import", body());
      setText(""); // private keys leave the page as soon as they are stored
      setJob(j);
      onDone();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  };

  const stale = !!check && checkedFor !== JSON.stringify(body());
  const groupsPlanned = check?.valid && groupSize ? Math.ceil(check.count / groupSize) : 0;
  const leftover = check?.valid && groupSize ? check.count % groupSize : 0;

  return (
    <Modal
      title="Імпорт accounts"
      wide
      onClose={busy ? () => {} : onClose}
      footer={
        job ? (
          <button className="btn" onClick={onClose}>
            {job.status === "running" ? "Закрити (тести продовжаться у фоні)" : "Готово"}
          </button>
        ) : (
          <>
            <button className="btn" onClick={onClose}>
              Скасувати
            </button>
            <button className="btn" disabled={busy || !text.trim()} onClick={runCheck}>
              Перевірити
            </button>
            <button className="btn primary" disabled={busy || !check?.valid || stale} onClick={runImport}>
              {busy ? "Шифрування і збереження…" : `Імпортувати ${check?.valid && !stale ? check.count : ""}`}
            </button>
          </>
        )
      }
    >
      {error && <div className="alert err">{error}</div>}
      {!job && (
        <>
          <textarea
            className="input mono import-text"
            spellCheck={false}
            autoComplete="off"
            placeholder={EXAMPLE}
            value={text}
            onChange={(e) => setText(e.target.value)}
          />
          <div className="row wrap">
            <label className="small muted row">
              Префікс автоімен
              <input className="input small" value={prefix} onChange={(e) => setPrefix(e.target.value)} />
            </label>
            <label className="small muted row">
              Групувати по
              <select className="input small" value={groupSize} onChange={(e) => setGroupSize(e.target.value === "" ? "" : Number(e.target.value))}>
                <option value="">не групувати</option>
                {[2, 3, 4, 5].map((n) => (
                  <option key={n} value={n}>
                    {n}
                  </option>
                ))}
              </select>
            </label>
            {groupSize !== "" && (
              <label className="small muted row">
                Префікс груп
                <input className="input small" value={groupPrefix} onChange={(e) => setGroupPrefix(e.target.value)} />
              </label>
            )}
            <label className="check small">
              <input type="checkbox" checked={enabled} onChange={(e) => setEnabled(e.target.checked)} /> Enabled
            </label>
          </div>
          <p className="small muted">
            Роздільник — кома, крапка з комою, табуляція або пробіл. Якщо хоч один рядок з помилкою, не імпортується нічого. Ключі й proxy
            шифруються на сервері і більше ніколи не показуються. Після імпорту кожен account по черзі перевіряється (proxy → Omni).
          </p>
          {check && (
            <>
              {stale && <div className="alert warn">Текст або параметри змінились — натисніть «Перевірити» ще раз.</div>}
              <div className={`alert ${check.valid ? "ok" : "err"}`}>
                {check.valid
                  ? `Усі ${check.count} рядків коректні.` +
                    (groupsPlanned ? ` Буде створено ${groupsPlanned} груп по ${groupSize}.` : "") +
                    (leftover ? ` Остання група матиме ${leftover} account — для торгівлі потрібно щонайменше 2.` : "")
                  : `Помилки в ${check.rows.filter((r) => !r.ok).length} рядках — виправте і перевірте знову.`}
              </div>
              <div className="table-wrap import-table">
                <table className="tbl compact">
                  <thead>
                    <tr>
                      <th>Рядок</th>
                      <th>Name</th>
                      <th>Адреса</th>
                      <th>Proxy</th>
                      <th>Статус</th>
                    </tr>
                  </thead>
                  <tbody>
                    {check.rows.map((r) => (
                      <tr key={r.line} className={r.ok ? "" : "row-err"}>
                        <td className="mono">{r.line}</td>
                        <td>{r.name ?? "—"}</td>
                        <td className="mono small">{r.address ?? "—"}</td>
                        <td className="small">{r.proxy_display ?? "—"}</td>
                        <td className={`small ${r.ok ? "pos" : "neg"}`}>{r.ok ? "ок" : r.error}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </>
          )}
        </>
      )}
      {job && (
        <div className="progress-list">
          <div className="muted">
            Імпортовано {job.items.length} accounts{job.groups.length ? `, групи: ${job.groups.join(", ")}` : ""}.{" "}
            {job.status === "running" ? "Перевірка proxy і входу в Omni…" : `Перевірено: ${job.ok}/${job.items.length} OK`}
          </div>
          {job.items.map((it, i) => (
            <div key={it.account_id} className="progress-item">
              <span className="mono muted">{String(i + 1).padStart(2, "0")}</span>
              <span>{it.name}</span>
              <span className={it.state === "ok" ? "pos" : it.state === "failed" ? "neg" : "muted"}>
                {it.state === "ok" ? "✓" : it.state === "failed" ? "✗" : "…"} {it.state}
              </span>
              <span className="muted small">{it.detail}</span>
            </div>
          ))}
        </div>
      )}
    </Modal>
  );
}
