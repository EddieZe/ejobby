const API_URL = process.env.NEXT_PUBLIC_API_URL ?? "http://localhost:8000";
const TOKEN_KEY = "ejobby_token";

export const POLL_INTERVAL_MS = Number(
  process.env.NEXT_PUBLIC_POLL_INTERVAL_MS ?? 5000,
);

export const JOB_TYPES = ["email", "webhook", "report", "batch"] as const;
export type JobType = (typeof JOB_TYPES)[number];

export type JobStatus =
  | "scheduled"
  | "pending"
  | "processing"
  | "completed"
  | "failed"
  | "cancelled";

export interface Job {
  id: string;
  type: string;
  payload: Record<string, unknown>;
  status: JobStatus;
  priority: number;
  attempts: number;
  max_attempts: number;
  progress: number;
  error: Record<string, unknown> | null;
  result: Record<string, unknown> | null;
  scheduled_at: string | null;
  idempotency_key: string | null;
  created_at: string;
  started_at: string | null;
  completed_at: string | null;
  archived_at: string | null;
}

export interface JobList {
  items: Job[];
  total: number;
  limit: number;
  offset: number;
}

export interface JobCreate {
  type: string;
  payload: Record<string, unknown>;
  priority?: number;
  max_attempts?: number;
  /** ISO-8601 with an explicit offset. Omit or null to run as soon as possible. */
  scheduled_at?: string | null;
  idempotency_key?: string | null;
}

export class ApiError extends Error {
  constructor(
    readonly status: number,
    message: string,
  ) {
    super(message);
  }
}

export function getToken(): string | null {
  if (typeof window === "undefined") return null;
  return window.localStorage.getItem(TOKEN_KEY);
}

export function setToken(token: string): void {
  window.localStorage.setItem(TOKEN_KEY, token);
}

export function clearToken(): void {
  window.localStorage.removeItem(TOKEN_KEY);
}

async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  const token = getToken();
  const response = await fetch(`${API_URL}${path}`, {
    ...init,
    headers: {
      "Content-Type": "application/json",
      ...(token ? { Authorization: `Bearer ${token}` } : {}),
      ...init.headers,
    },
  });

  if (!response.ok) {
    let detail = response.statusText;
    try {
      const body = await response.json();
      detail = typeof body.detail === "string" ? body.detail : detail;
    } catch {
      /* non-JSON error body */
    }
    throw new ApiError(response.status, detail);
  }

  return response.json() as Promise<T>;
}

export async function login(
  username: string,
  password: string,
): Promise<string> {
  const data = await request<{ access_token: string }>("/auth/token", {
    method: "POST",
    body: JSON.stringify({ username, password }),
  });
  setToken(data.access_token);
  return data.access_token;
}

export function listJobs(params: {
  status?: string;
  type?: string;
  archived?: boolean;
  limit?: number;
  offset?: number;
}): Promise<JobList> {
  const query = new URLSearchParams();
  if (params.status) query.set("status", params.status);
  if (params.type) query.set("type", params.type);
  if (params.archived !== undefined) query.set("archived", String(params.archived));
  query.set("limit", String(params.limit ?? 50));
  if (params.offset) query.set("offset", String(params.offset));
  return request<JobList>(`/jobs?${query.toString()}`);
}

/** Bulk triage. Server scopes every one of these to failed jobs. */
export interface BulkRequest {
  ids?: string[];
  type?: string | null;
  archived?: boolean | null;
}

export interface BulkResult {
  affected: number;
  capped: boolean;
}

function bulk(action: string, body: BulkRequest): Promise<BulkResult> {
  return request<BulkResult>(`/jobs/dead-letters/${action}`, {
    method: "POST",
    body: JSON.stringify(body),
  });
}

export const bulkRetryDeadLetters = (b: BulkRequest) => bulk("retry", b);
export const bulkArchiveDeadLetters = (b: BulkRequest) => bulk("archive", b);
export const bulkUnarchiveDeadLetters = (b: BulkRequest) => bulk("unarchive", b);
export const purgeDeadLetters = (b: BulkRequest) => bulk("purge", b);

export function createJob(body: JobCreate): Promise<Job> {
  return request<Job>("/jobs", { method: "POST", body: JSON.stringify(body) });
}

export function cancelJob(id: string): Promise<Job> {
  return request<Job>(`/jobs/${id}/cancel`, { method: "POST" });
}

export function retryJob(id: string): Promise<Job> {
  return request<Job>(`/jobs/${id}/retry`, { method: "POST" });
}

export interface JobLog {
  id: number;
  level: "info" | "warning" | "error";
  message: string;
  meta: Record<string, unknown> | null;
  created_at: string;
}

export function getJobLogs(id: string): Promise<{ items: JobLog[] }> {
  return request<{ items: JobLog[] }>(`/jobs/${id}/logs`);
}

export interface Stats {
  total: number;
  by_status: Record<string, number>;
  by_type: Record<string, number>;
  /** `unarchived` is the actionable count — failures nobody has triaged yet. */
  dead_letters: { total: number; unarchived: number };
  /**
   * Most recent write to any job. Paired with `total` this says whether the job
   * list is worth re-fetching — status counts alone would miss a progress
   * update, or one job entering `processing` as another leaves.
   */
  watermark: string | null;
}

export function getStats(): Promise<Stats> {
  return request<Stats>("/stats");
}

/** Fixed lifecycle order — segments and legend never reorder as counts change. */
export const STATUS_ORDER: JobStatus[] = [
  "scheduled",
  "pending",
  "processing",
  "completed",
  "failed",
  "cancelled",
];

/** Payload templates so the modal never asks the user to write JSON from scratch. */
export const PAYLOAD_TEMPLATES: Record<JobType, string> = {
  email: JSON.stringify(
    { to: "user@example.com", subject: "Hello", body: "Hi there" },
    null,
    2,
  ),
  webhook: JSON.stringify(
    { url: "https://example.com/hook", method: "POST", body: {} },
    null,
    2,
  ),
  report: JSON.stringify({ report_type: "monthly_sales" }, null, 2),
  batch: JSON.stringify({ items: [1, 2, 3, 4, 5], item_delay_ms: 500 }, null, 2),
};

export const STATUS_COLORS: Record<JobStatus, string> = {
  scheduled: "purple",
  pending: "gray",
  processing: "blue",
  completed: "green",
  failed: "red",
  cancelled: "orange",
};
