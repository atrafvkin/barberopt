export type SyncMode = "morning" | "evening";

export interface Period {
  start_date: string;
  end_date: string;
}

export interface DataState {
  state: "absent" | "partial" | "empty" | "complete";
  observed_at: string | null;
  last_complete_at: string | null;
  covered_days: number;
  requested_days: number;
  fresh: boolean;
}

interface JobEvent {
  at: string;
  attempt: number;
  status: string;
  error_code: string | null;
}

export interface Job extends Period {
  id: string;
  mode: SyncMode;
  status: string;
  attempts: number;
  error_code: string | null;
  created_at: string;
  finished_at: string | null;
  events: JobEvent[];
}

export interface Connection {
  id: string;
  branch_id: string;
  branch_name: string;
  enabled: boolean;
  authorization_required: boolean;
  morning_time: string;
  evening_time: string | null;
  last_success_at: string | null;
  schedule: DataState;
  visits: DataState;
  jobs: Job[];
}

export interface ControlState {
  period: Period;
  connections: Connection[];
}

interface SyncReply {
  state: "queued" | "coalesced" | "fresh";
  job: Job | null;
}

export interface ExcelResult {
  status: "success" | "empty" | "partial" | "error";
  error_code: string | null;
  counts: Record<string, number>;
  section_quality: Record<string, string>;
}

export class ControlError extends Error {
  constructor(public readonly status: number, public readonly code: string) {
    super(code);
  }
}

async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  const timeout = AbortSignal.timeout(35_000);
  const headers = new Headers(init.headers);
  if (init.method === "POST") headers.set("X-Barberopt-Request", "1");

  const response = await fetch(`/api/v1/integrations/dikidi/connections${path}`, {
    ...init,
    headers,
    credentials: "same-origin",
    mode: "same-origin",
    redirect: "error",
    cache: "no-store",
    signal: init.signal ? AbortSignal.any([init.signal, timeout]) : timeout,
  });

  if (!response.ok) {
    const body = await response.json().catch(() => null);
    const code = typeof body?.error?.code === "string" ? body.error.code : "";
    throw new ControlError(response.status, code);
  }

  return response.json();
}

export function getControl(signal: AbortSignal, day?: string) {
  const query = day ? `?${new URLSearchParams({ start_date: day, end_date: day })}` : "";
  return request<ControlState>(query, { signal });
}

export function requestSync(id: string, mode: SyncMode) {
  return request<SyncReply>(`/${encodeURIComponent(id)}/sync`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ mode }),
  });
}

export function uploadExcel(id: string, file: File, format: "xls" | "xlsx", period: Period) {
  const query = new URLSearchParams({ format, ...period });
  return request<ExcelResult>(`/${encodeURIComponent(id)}/excel?${query}`, {
    method: "POST",
    headers: { "Content-Type": "application/octet-stream" },
    body: file,
  });
}
