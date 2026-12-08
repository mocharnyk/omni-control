import { useState } from "react";
import { api } from "../api";
import { Empty, Modal, useToast } from "../components/ui";
import { useResource } from "../live";

type CompUser = {
  volume_total: string | null;
  volume_rank: number | null;
  pnl_total: string | null;
  pnl_rank: number | null;
  roi_total: string | null;
  roi_rank: number | null;
} | null;

type CompStatus = { start_time: string; end_time: string; volume_threshold: string; ongoing: boolean; user: CompUser };
type Row = { id: number; name: string; status?: CompStatus; error?: string };

export function Competition() {
  const { data, reload } = useResource<Row[]>("/api/competition", [], 300000);
  const toast = useToast();
  const [confirm, setConfirm] = useState<Row[] | null>(null);
  const first = data?.find((r) => r.status)?.status;
  const pending = (data ?? []).filter((r) => r.status?.ongoing && !r.status.user);

  const join = async () => {
    if (!confirm) return;
    try {
      const res = await api.post<{ id: number; ok: boolean; error?: string }[]>("/api/competition/join", {
        account_ids: confirm.map((r) => r.id),
        confirm: true,
      });
      const ok = res.filter((r) => r.ok).length;
      toast(ok === res.length ? "ok" : "err", `Joined: ${ok}/${res.length}`);
      setConfirm(null);
      reload();
    } catch (e) {
      toast("err", (e as Error).message);
    }
  };

  return (
    <div className="page">
      <div className="page-head">
        <h1>Competition</h1>
        <div className="actions">
          <button className="btn" onClick={reload}>
            Оновити
          </button>
          {pending.length > 0 && (
            <button className="btn primary" onClick={() => setConfirm(pending)}>
              Join ({pending.length})
            </button>
          )}
        </div>
      </div>
      {!data ? (
        <div className="muted">Запит статусу в Omni…</div>
      ) : (
        <>
          <div className="card">
            {first ? (
              first.ongoing ? (
                <p>
                  Omni competition активна: {first.start_time.slice(0, 10)} → {first.end_time.slice(0, 10)} UTC · min volume $
                  {Number(first.volume_threshold).toLocaleString()}
                </p>
              ) : (
                <p className="muted">
                  Немає активної competition. Останнє/наступне вікно: {first.start_time.slice(0, 16)} → {first.end_time.slice(0, 16)} UTC
                </p>
              )
            ) : (
              <Empty>Статус недоступний</Empty>
            )}
          </div>
          <div className="card flush">
            <table className="tbl">
              <thead>
                <tr>
                  <th>Account</th>
                  <th>Status</th>
                  <th className="r">Volume</th>
                  <th className="r">PnL</th>
                  <th className="r">ROI</th>
                </tr>
              </thead>
              <tbody>
                {data.map((r) => {
                  const u = r.status?.user;
                  const vol = Number(u?.volume_total ?? 0);
                  const eligible = r.status && vol >= Number(r.status.volume_threshold);
                  return (
                    <tr key={r.id}>
                      <td>{r.name}</td>
                      <td className={r.error ? "neg" : eligible ? "pos" : ""}>
                        {r.error ? `error: ${r.error}` : eligible ? "eligible" : u ? "joined" : "not joined"}
                      </td>
                      <td className="r mono">{u?.volume_total ? `${vol.toLocaleString()}${u.volume_rank ? ` (#${u.volume_rank})` : ""}` : "—"}</td>
                      <td className="r mono">{u?.pnl_total ?? "—"}</td>
                      <td className="r mono">{u?.roi_total ? `${u.roi_total}%` : "—"}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </>
      )}
      {confirm && (
        <Modal
          title="Join competition"
          onClose={() => setConfirm(null)}
          footer={
            <>
              <button className="btn" onClick={() => setConfirm(null)}>
                Скасувати
              </button>
              <button className="btn primary" onClick={join}>
                Join {confirm.length} accounts
              </button>
            </>
          }
        >
          <p>Зареєструвати в Omni competition: {confirm.map((r) => r.name).join(", ")}?</p>
        </Modal>
      )}
    </div>
  );
}
