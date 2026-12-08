import { createContext, useCallback, useContext, useEffect, useRef, useState, type ReactNode } from "react";
import type { WorkerStatus } from "../api";

export function Modal({
  title,
  onClose,
  children,
  footer,
  wide,
}: {
  title: string;
  onClose: () => void;
  children: ReactNode;
  footer?: ReactNode;
  wide?: boolean;
}) {
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && onClose();
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);
  return (
    <div className="modal-backdrop" onMouseDown={(e) => e.target === e.currentTarget && onClose()}>
      <div className={`modal ${wide ? "wide" : ""}`} role="dialog" aria-modal="true" aria-label={title}>
        <div className="modal-head">
          <h3>{title}</h3>
          <button className="icon-btn" onClick={onClose} aria-label="Закрити">
            ×
          </button>
        </div>
        <div className="modal-body">{children}</div>
        {footer && <div className="modal-foot">{footer}</div>}
      </div>
    </div>
  );
}

const STATUS_LABEL: Record<string, string> = {
  running: "RUNNING",
  starting: "STARTING",
  stopping: "STOPPING",
  stopped: "STOPPED",
  backoff: "RESTARTING",
  error: "ERROR",
  orphaned: "ORPHANED",
};

export function WorkerBadge({ status }: { status: WorkerStatus | null | undefined }) {
  if (!status) return <span className="badge muted">no group</span>;
  const cls =
    status === "running" ? "ok" : status === "error" || status === "orphaned" ? "err" : status === "stopped" ? "muted" : "warn";
  return <span className={`badge ${cls}`}>{STATUS_LABEL[status] ?? status}</span>;
}

export function Dot({ tone }: { tone: "ok" | "warn" | "err" | "muted" }) {
  return <span className={`dot ${tone}`} />;
}

export function Kpi({ label, value, sub, tone }: { label: string; value: ReactNode; sub?: ReactNode; tone?: string }) {
  return (
    <div className="kpi">
      <div className="kpi-label">{label}</div>
      <div className={`kpi-value ${tone ?? ""}`}>{value}</div>
      {sub !== undefined && <div className="kpi-sub">{sub}</div>}
    </div>
  );
}

export function Empty({ children }: { children: ReactNode }) {
  return <div className="empty">{children}</div>;
}

// MARK: Toasts

type Toast = { id: number; tone: "ok" | "err" | "info"; text: string };
const ToastCtx = createContext<(tone: Toast["tone"], text: string) => void>(() => {});

export function ToastProvider({ children }: { children: ReactNode }) {
  const [items, setItems] = useState<Toast[]>([]);
  const push = useCallback((tone: Toast["tone"], text: string) => {
    const id = Date.now() + Math.random();
    setItems((xs) => [...xs, { id, tone, text }]);
    setTimeout(() => setItems((xs) => xs.filter((x) => x.id !== id)), tone === "err" ? 9000 : 4500);
  }, []);
  return (
    <ToastCtx.Provider value={push}>
      {children}
      <div className="toasts" aria-live="polite">
        {items.map((t) => (
          <div key={t.id} className={`toast ${t.tone}`}>
            {t.text}
          </div>
        ))}
      </div>
    </ToastCtx.Provider>
  );
}

export function useToast() {
  return useContext(ToastCtx);
}


// Confirmation for money moves and CLOSE (2026-11-30, instead of typing a word): the action runs only
// after the button is held for `ms`; letting go earlier cancels. Mouse, touch and keyboard
// (Space / Enter held) alike.
export function HoldButton({
  children,
  onConfirm,
  disabled,
  className = "btn primary",
  ms = 2000,
}: {
  children: ReactNode;
  onConfirm: () => void;
  disabled?: boolean;
  className?: string;
  ms?: number;
}) {
  const [progress, setProgress] = useState(0);
  const timer = useRef<number | null>(null);
  const started = useRef(0);
  const stop = () => {
    if (timer.current !== null) cancelAnimationFrame(timer.current);
    timer.current = null;
    setProgress(0);
  };
  const start = () => {
    if (disabled || timer.current !== null) return;
    started.current = performance.now();
    const tick = () => {
      const p = Math.min((performance.now() - started.current) / ms, 1);
      setProgress(p);
      if (p >= 1) {
        timer.current = null;
        setProgress(0);
        onConfirm();
      } else timer.current = requestAnimationFrame(tick);
    };
    timer.current = requestAnimationFrame(tick);
  };
  useEffect(() => stop, []);
  const holding = progress > 0;
  return (
    <button
      type="button"
      className={`${className} hold-btn`}
      disabled={disabled}
      title={`Утримуйте ${ms / 1000} с, щоб підтвердити`}
      onPointerDown={(e) => {
        e.currentTarget.setPointerCapture?.(e.pointerId);
        start();
      }}
      onPointerUp={stop}
      onPointerCancel={stop}
      onLostPointerCapture={stop}
      onKeyDown={(e) => {
        if ((e.key === " " || e.key === "Enter") && !e.repeat) {
          e.preventDefault();
          start();
        }
      }}
      onKeyUp={(e) => (e.key === " " || e.key === "Enter") && stop()}
      onBlur={stop}
      onContextMenu={(e) => e.preventDefault()}
    >
      <span className="hold-fill" style={{ transform: `scaleX(${progress})` }} />
      <span className="hold-label">{holding ? `Тримайте… ${Math.ceil((1 - progress) * (ms / 1000))} с` : children}</span>
    </button>
  );
}
