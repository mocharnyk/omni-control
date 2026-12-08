export function num(v: string | number | null | undefined): number | null {
  if (v === null || v === undefined || v === "") return null;
  const n = typeof v === "number" ? v : Number(v);
  return Number.isFinite(n) ? n : null;
}

export function usd(v: string | number | null | undefined, signed = false): string {
  const n = num(v);
  if (n === null) return "—";
  const s = Math.abs(n).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  const sign = n < 0 ? "−" : signed && n > 0 ? "+" : "";
  return `${sign}$${s}`;
}

export function qty(v: string | number | null | undefined): string {
  const n = num(v);
  return n === null ? "—" : n.toLocaleString("en-US", { maximumFractionDigits: 6 });
}

export function price(v: string | number | null | undefined): string {
  const n = num(v);
  return n === null ? "—" : n.toLocaleString("en-US", { maximumFractionDigits: 4 });
}

export function pnlClass(v: string | number | null | undefined): string {
  const n = num(v);
  if (n === null || n === 0) return "";
  return n > 0 ? "pos" : "neg";
}

export function ago(ts: number | null | undefined): string {
  if (!ts) return "—";
  const s = Math.max(0, Date.now() / 1000 - ts);
  if (s < 60) return `${Math.floor(s)}с тому`;
  if (s < 3600) return `${Math.floor(s / 60)}хв тому`;
  if (s < 86400) return `${Math.floor(s / 3600)}год тому`;
  return `${Math.floor(s / 86400)}д тому`;
}

export function duration(sec: number | null | undefined): string {
  if (sec === null || sec === undefined) return "—";
  const d = Math.floor(sec / 86400);
  const h = Math.floor((sec % 86400) / 3600);
  const m = Math.floor((sec % 3600) / 60);
  if (d) return `${d}д ${h}год`;
  if (h) return `${h}год ${m}хв`;
  return `${m}хв ${Math.floor(sec % 60)}с`;
}

export function time(ts: number | null | undefined): string {
  if (!ts) return "—";
  return new Date(ts * 1000).toLocaleString("uk-UA", { hour12: false });
}

export function shortAddr(a: string): string {
  return a.length > 12 ? `${a.slice(0, 6)}…${a.slice(-4)}` : a;
}

export function fmtValue(v: unknown): string {
  if (v === null || v === undefined) return "—";
  if (Array.isArray(v)) return v.join(", ");
  if (typeof v === "object") {
    const o = v as { min?: unknown; max?: unknown };
    if ("min" in o && "max" in o) return `${String(o.min)} – ${String(o.max)}`;
    const entries = Object.entries(v as Record<string, unknown>);
    if (!entries.length) return "—";
    if (entries.every(([, x]) => typeof x === "number")) return entries.map(([k, x]) => `${k}=${String(x)}`).join(", ");
    return JSON.stringify(v);
  }
  if (typeof v === "boolean") return v ? "true" : "false";
  return String(v);
}
