// REST client. Session is an HttpOnly cookie; CSRF token lives in memory only (never storage).

export type Position = {
  symbol: string;
  side: "long" | "short";
  size: string;
  entry_price: string;
  mark_price: string | null;
  leverage: number | null;
  pnl: string | null;
  liquidation_price: string | null;
};

export type Account = {
  id: number;
  name: string;
  address: string;
  enabled: boolean;
  group_id: number | null;
  group_name: string | null;
  position: number;
  proxy_display: string | null;
  created_at: number;
  updated_at: number;
  registered: boolean | null;
  balance: string | null;
  positions: Position[];
  unrealized_pnl: string | null;
  realized_pnl: string | null;
  volume: string | null;
  points: string | null;
  last_sync: number | null;
  last_error: string | null;
  last_error_at: number | null;
  proxy_status: "ok" | "failed" | "missing" | null;
  proxy_ip: string | null;
  proxy_latency_ms: number | null;
  proxy_error: string | null;
  proxy_checked_at: number | null;
  proxy_ip_shared_with: string[];
  worker_status: WorkerStatus | null;
  referral: Referral | null;
};

// The account's own Omni referral code (Rewards → Referrals), from the profile sync.
export type Referral = {
  code: string | null;
  status: string | null;
  used: number | null;
  max: number | null;
  own_volume: string | null;
  referred_volume: string | null;
  referred_by: string | null;
};

export type WorkerStatus = "stopped" | "starting" | "running" | "stopping" | "backoff" | "error" | "orphaned";

export type Group = {
  id: number;
  name: string;
  enabled: boolean;
  section?: "main" | "test";
  test_since?: number | null;
  status: WorkerStatus;
  desired: string | null;
  pid: number | null;
  started_at: number | null;
  stopped_at: number | null;
  exit_code: number | null;
  last_error: string | null;
  last_error_at: number | null;
  last_success: string | null;
  last_success_at: number | null;
  restart_count: number;
  restart_required: boolean;
  profile: string;
  queued_at?: number | null;
  stop_queued_at?: number | null;
  draining?: "restart" | "update" | "stop" | "regroup" | "withdraw" | null;
  accounts: { id: number; name: string; enabled: boolean }[];
};

export type EventItem = {
  id?: number;
  ts: number;
  account: string | null;
  worker: string | null;
  level: "debug" | "info" | "success" | "warning" | "error";
  event: string;
  message: string;
};

export type SystemInfo = {
  uptime_sec: number;
  db_ok: boolean;
  monitor_enabled: boolean;
  monitor_interval_sec: number;
  monitor_last_sweep: number | null;
  omni_last_success: number | null;
  proxies_ok: number;
  proxies_failed: number;
  proxies_unchecked: number;
  workers_running: number;
  workers_error: number;
  workers_total: number;
  captcha_key_set: boolean;
  loadavg?: number[];
  mem_total_mb?: number;
  mem_available_mb?: number;
};

export type Overview = {
  accounts_total: number;
  accounts_enabled: number;
  accounts_online: number;
  accounts_error: number;
  total_balance: string;
  balances_reported: number;
  unrealized_pnl: string;
  realized_pnl: string | null;
  open_positions: number;
  workers_active: number;
  workers_total: number;
  orphans: { id: number; name: string; positions: number }[];
  problems: { id: number; name: string; problem: string }[];
  latest_errors: EventItem[];
  latest_activity: EventItem[];
  system: SystemInfo;
};

export type Issue = { field: string; message: string };

export type ParamMeta = {
  kind: "int" | "float" | "bool" | "enum" | "symbols" | "symbol_amounts" | "duration" | "range_float" | "range_duration";
  group: string;
  help: string;
  min?: number;
  max?: number;
  min_exclusive?: number;
  max_exclusive?: number;
  step?: number;
  options?: string[];
  option_labels?: Record<string, string>;
  nullable?: boolean;
  label: string;
  simple?: boolean;
  percent?: boolean;
};

export type StrategyValues = Record<string, unknown>;

export type Version = {
  id: number;
  created_at: number;
  author: string | null;
  note: string | null;
  profiles: Record<string, StrategyValues>;
  default: string;
  groups: Record<string, string>;
};

export type StrategyGroup = {
  id: number;
  name: string;
  status: WorkerStatus;
  profile: string;
  restart_required: boolean;
  accounts: string[];
  balances: string[];
};

export type StrategyState = {
  version: Version;
  group_profiles: Record<string, string>;
  group_list: StrategyGroup[];
  params: Record<string, ParamMeta>;
  defaults: StrategyValues;
  starting: StrategyValues;
};

export type StrategyPreview = {
  valid: boolean;
  issues: Issue[];
  diff: string;
  changed: boolean;
  restart_required: { id: number; name: string }[];
  base_version: number;
};

export type StartSummary = {
  groups: {
    id: number;
    name: string;
    status: WorkerStatus;
    issues: Issue[];
    accounts: { name: string; balance: string | null; proxy: string | null; proxy_status: string | null; registered: boolean | null }[];
    strategy: StrategyValues;
    profile: string;
  }[];
  worker_count: number;
  strategy_version: number;
  defaults: StrategyValues;
  captcha_key_set: boolean;
  valid: boolean;
};

export type ClosePreview = {
  accounts: { id: number; name: string; balance: string | null; positions: number; group: string | null; last_sync: number | null }[];
  open_positions: number;
  total_balance: string;
  running_groups: { id: number; name: string }[];
  also_stopped_accounts: string[];
  strategy: StrategyValues;
  strategy_version: number;
};

export type JobItem = { account_id: number; name: string; state: string; detail: string | null };
export type Job = {
  id: string;
  kind: string;
  status: "running" | "done" | "failed";
  started_at: number;
  finished_at: number | null;
  stopped_groups: string[];
  items: JobItem[];
  ok: number;
  failed: number;
};

export type WorkerResult = { group_id: number; result: string; pid?: number; error?: string; exit_code?: number };

export class ApiError extends Error {
  status: number;
  field: string | null;
  constructor(message: string, status: number, field: string | null = null) {
    super(message);
    this.status = status;
    this.field = field;
  }
}

let csrfToken: string | null = null;
let onUnauthorized: () => void = () => {};

export function setCsrf(token: string | null) {
  csrfToken = token;
}

export function setUnauthorizedHandler(fn: () => void) {
  onUnauthorized = fn;
}

async function request<T>(method: string, path: string, body?: unknown, retried = false): Promise<T> {
  const headers: Record<string, string> = {};
  if (body !== undefined) headers["content-type"] = "application/json";
  if (method !== "GET" && csrfToken) headers["x-csrf-token"] = csrfToken;
  const res = await fetch(path, {
    method,
    headers,
    body: body === undefined ? undefined : JSON.stringify(body),
    credentials: "same-origin",
    cache: "no-store",
  });
  const text = await res.text();
  const data = text ? JSON.parse(text) : null;
  if (!res.ok) {
    if (res.status === 401 && path !== "/api/auth/login") onUnauthorized();
    // stale CSRF token (e.g. logged in again in another tab): refresh it from the session and retry once
    if (res.status === 403 && !retried && data?.detail === "CSRF token missing or invalid") {
      const me = await request<{ csrf: string }>("GET", "/api/auth/me").catch(() => null);
      if (me?.csrf) {
        csrfToken = me.csrf;
        return request<T>(method, path, body, true);
      }
    }
    const detail = data && typeof data.detail === "string" ? data.detail : `HTTP ${res.status}`;
    throw new ApiError(detail, res.status, data?.field ?? null);
  }
  return data as T;
}

export const api = {
  get: <T>(path: string) => request<T>("GET", path),
  post: <T>(path: string, body: unknown = {}) => request<T>("POST", path, body),
  put: <T>(path: string, body: unknown = {}) => request<T>("PUT", path, body),
  patch: <T>(path: string, body: unknown = {}) => request<T>("PATCH", path, body),
  del: <T>(path: string, body: unknown = {}) => request<T>("DELETE", path, body),
};

export interface UpdateStatus {
  draining: Record<string, "restart" | "update" | "stop" | "regroup" | "withdraw">;
  plan: { groups: number[]; interval: number; since: number } | null;
  regroup?: { kind?: "regroup" | "withdraw"; groups: number[]; interval: number; since: number; ran?: number[]; running?: boolean; stop_now?: boolean } | null;
  restarting: boolean;
}
