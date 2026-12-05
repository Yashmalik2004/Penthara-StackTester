import type {
  AnalysisStatusView, BatchView, Catalog, RevalidationResult, DashboardSummary, ExperimentDetail, ExperimentSummary, HealthSnapshot,
  InfraParse, Infrastructure, Job, PlanListItem, PlanRecord, ReportDetail, ReportSummary,
  SettingsView,
} from "./types";

export class ApiError extends Error {
  status: number;
  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

function describe(detail: unknown): string {
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) {
    return detail
      .map((d) => {
        const loc = Array.isArray(d?.loc) ? d.loc.filter((x: unknown) => x !== "body").join(".") : "";
        return loc ? `${loc}: ${d?.msg ?? ""}` : String(d?.msg ?? JSON.stringify(d));
      })
      .join("; ");
  }
  return JSON.stringify(detail);
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  let res: Response;
  try {
    res = await fetch(`/api${path}`, {
      ...init,
      headers: { "Content-Type": "application/json", ...(init?.headers ?? {}) },
    });
  } catch {
    throw new ApiError(0, "Cannot reach the StackTester control-plane API.");
  }
  if (!res.ok) {
    let message = `${res.status} ${res.statusText}`;
    try {
      const body = await res.json();
      if (body?.detail !== undefined) message = describe(body.detail);
    } catch {
      /* non-JSON error body (e.g. proxy error) */
      if (res.status === 502 || res.status === 504) message = "Control-plane API is not running.";
    }
    throw new ApiError(res.status, message);
  }
  return res.json() as Promise<T>;
}

const del = <T>(path: string) => request<T>(path, { method: "DELETE" });

const post = <T>(path: string, body?: unknown) =>
  request<T>(path, { method: "POST", body: body === undefined ? undefined : JSON.stringify(body) });

export const enc = encodeURIComponent;

export const api = {
  ping: () => request<{ status: string; version: string }>("/health"),
  settings: () => request<SettingsView>("/settings"),
  catalog: () => request<Catalog>("/catalog"),
  health: () => request<HealthSnapshot>("/dashboard/health"),
  summary: () => request<DashboardSummary>("/dashboard/summary"),
  infrastructure: () => request<Infrastructure>("/infrastructure"),

  projectCompose: () => request<{ filename: string; compose_yaml: string }>("/planner/project-compose"),
  parseCompose: (compose_yaml: string) => post<InfraParse>("/planner/parse", { compose_yaml }),
  analyzeCompose: (compose_yaml: string, filename?: string) =>
    post<{ plan: PlanRecord; job: Job }>("/planner/analyze", { compose_yaml, filename }),
  plans: () => request<PlanListItem[]>("/plans"),
  plan: (id: string) => request<PlanRecord>(`/plans/${enc(id)}`),
  approvePlan: (id: string) => post<PlanRecord>(`/plans/${enc(id)}/approve`),
  executePlan: (id: string) => post<Job>(`/plans/${enc(id)}/execute`),
  cancelPlan: (id: string) =>
    post<PlanRecord & { job_stopped: boolean; removed_temp_files: string[] }>(`/plans/${enc(id)}/cancel`),
  deletePlan: (id: string) =>
    del<{ plan_id: string; deleted: boolean; removed_files: string[] }>(`/plans/${enc(id)}`),

  createExperiment: (body: Record<string, unknown>) => post<Job>("/experiments", body),
  experiments: () => request<ExperimentSummary[]>("/experiments"),
  experiment: (id: string) => request<ExperimentDetail>(`/experiments/${enc(id)}`),
  analyzeExperiment: (id: string) => post<Job>(`/experiments/${enc(id)}/analyze`),
  analysisStatus: (id: string) => request<AnalysisStatusView>(`/experiments/${enc(id)}/analysis`),
  /** Re-run the current deterministic validator on the stored report (no LLM, nothing re-run). */
  revalidateReport: (id: string) =>
    post<RevalidationResult>(`/experiments/${enc(id)}/analysis/revalidate`),

  // Multi-experiment analysis: sequential individual RCAs, then one consolidated report.
  batches: () => request<BatchView[]>("/analysis-batches"),
  batch: (id: string) => request<BatchView>(`/analysis-batches/${enc(id)}`),
  startBatch: (record_ids: string[], regenerate_ids: string[] = []) =>
    post<BatchView>("/analysis-batches", { record_ids, regenerate_ids }),
  retryBatch: (id: string) => post<BatchView>(`/analysis-batches/${enc(id)}/retry`),

  run: (id: string) => request<{ run_id: string; status: string; results: { experiment_id: string }[] }>(`/runs/${enc(id)}`),

  jobs: () => request<Job[]>("/jobs"),
  job: (id: string) => request<Job>(`/jobs/${enc(id)}`),

  reports: () => request<ReportSummary[]>("/reports"),
  report: (id: string) => request<ReportDetail>(`/reports/${enc(id)}`),
  reportDownloadUrl: (id: string) => `/api/reports/${enc(id)}/download`,
};
