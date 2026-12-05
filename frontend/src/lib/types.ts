import type { PlanStatus } from "./planStatus";
// Shapes returned by the StackTester control-plane API (stacktester/server).
// Experiment results, metrics and resilience assessments are passed through
// unchanged from the Python models.

export type Classification =
  | "RESILIENT"
  | "PARTIALLY_RESILIENT"
  | "NON_RESILIENT"
  | "INCONCLUSIVE"
  | "NOT_APPLICABLE";

export type HealthStatus = "healthy" | "degraded" | "failed";
export type JobStatus = "queued" | "running" | "completed" | "failed" | "cancelled";
export type FaultType = "latency" | "partition" | "bandwidth" | "timeout" | "slicer";

export interface StageMetrics {
  average_latency_ms: number | null;
  p95_latency_ms: number | null;
  max_latency_ms: number | null;
  average_app_latency_ms: number | null;
  success_rate: number | null;
  error_rate: number | null;
  total_requests: number;
  successful_requests: number;
  failed_requests: number;
  latency_samples: number;
  malformed_entries: number;
  /** Requests cut short at the fault deadline (excluded above). Absent in older results. */
  truncated_requests?: number;
}

export interface ExperimentMetrics {
  baseline: StageMetrics;
  during_fault: StageMetrics;
  recovery: StageMetrics;
  latency_increase_percent: number | null;
  latency_reduction_percent: number | null;
  recovery_time_seconds: number | null;
  recovery_status: "recovered" | "recovery_timeout" | "not_recovered" | "undetermined" | "not_applicable";
  /** Recovery observation window (methodology 1.1+); absent in older results. */
  recovery_window_seconds?: number | null;
  recovery_cycles_observed?: number | null;
  recovery_observation_ended?: "healthy" | "window_elapsed" | "baseline_unavailable" | null;
}

export interface DimensionAssessment {
  name: string;
  score: number | null;
  weight: number;
  available: boolean;
  reason_unavailable: string | null;
  evidence: Record<string, unknown>;
  notes: string[];
}

export interface ResilienceAssessment {
  overall_score: number | null;
  classification: Classification;
  availability_score: number | null;
  performance_score: number | null;
  recovery_score: number | null;
  containment_score: number | null;
  dimension_evidence: Record<string, DimensionAssessment>;
  weights: Record<string, number>;
  overrides_applied: string[];
  warnings: string[];
  health_check_status: string | null;
  methodology_version: string;
  assessment_timestamp: string;
}

export interface ProbeObservation {
  method: string;
  endpoint: string;
  success: boolean;
  status_code: number | null;
  response_time_ms: number;
  app_latency_ms: number | null;
  value_matches: boolean | null;
  error_type: string | null;
  error: string | null;
  timestamp: string;
  deadline_limited?: boolean;
}

export interface ProbeCycle {
  target_service: string;
  key: string;
  success: boolean;
  observations: ProbeObservation[];
  error?: string | null;
  truncated?: boolean;
  payload_bytes?: number | null;
}

export interface BaselineHealth {
  checked_at: string;
  status: string;
  ready: boolean;
  open_circuit_breakers: string[];
  body: Record<string, unknown>;
  cooldown_waited_seconds: number;
  readiness_wait_seconds: number;
  leftover_toxics_removed: string[];
}

export interface ExperimentResult {
  experiment_id: string;
  target_service: string;
  fault_type: string;
  status: HealthStatus;
  health_response: Record<string, unknown>;
  probe_key: string | null;
  observations: { baseline: ProbeCycle[]; during_fault: ProbeCycle[]; recovery: ProbeCycle[] };
  inject_ok: boolean;
  cleanup_ok: boolean;
  cleanup_completed_at: string | null;
  metrics: ExperimentMetrics | null;
  resilience_assessment: ResilienceAssessment | null;
  error: string | null;
  started_at: string;
  finished_at: string;
  actual_duration_seconds: number;
  // Added with methodology 1.1; absent in results recorded earlier.
  toxic_name?: string | null;
  cleanup_method?: "normal" | "forced" | "reset" | "failed" | null;
  cleanup_verified?: boolean | null;
  cleanup_errors?: string[];
  baseline_health?: BaselineHealth | null;
  preflight_warning?: string | null;
  probe_payload_bytes?: number | null;
}

export interface ResilienceTest {
  experiment_id: string;
  target_service: string;
  fault_type: FaultType;
  duration_seconds: number;
  rationale: string;
  expected_impact: string;
  risk_level: "low" | "medium" | "high";
  rollback: string;
  latency_ms: number | null;
  jitter_ms: number | null;
  rate_kb: number | null;
  timeout_ms: number | null;
  average_size: number | null;
  size_variation: number | null;
  delay_us: number | null;
}

export interface ResilienceTestPlan {
  summary: string;
  total_experiments: number;
  experiments: ResilienceTest[];
  execution_order: string[];
  warnings: string[];
}

export interface ServiceInfo {
  name: string;
  image: string | null;
  build: string | null;
  role: string;
  ports: string[];
  depends_on: string[];
  environment: Record<string, string>;
  has_healthcheck: boolean;
  has_volumes: boolean;
}

export interface DependencyGraph {
  services: Record<string, ServiceInfo>;
  edges: { source: string; target: string; condition: string | null }[];
  adjacency: Record<string, string[]>;
  reverse_adjacency: Record<string, string[]>;
}

export interface InfraParse {
  services: Record<string, ServiceInfo>;
  dependency_graph: DependencyGraph;
  graph_summary: string;
  critical_services: string[];
}

export interface PlanRecord extends InfraParse {
  plan_id: string;
  source: string;
  status: PlanStatus;
  filename: string;
  created_at: string;
  updated_at: string;
  generation_job_id?: string | null;
  generation_started_at?: string | null;
  cancelled_at?: string | null;
  failure_reason?: "generation_error" | "orphaned_generation" | null;
  approved_at: string | null;
  run_ids: string[];
  error: string | null;
  test_plan: ResilienceTestPlan | null;
  compose_yaml?: string;
  /** Deterministic consistency warnings computed on read; the stored plan is unchanged. */
  review_warnings?: string[];
}

export interface PlanListItem {
  plan_id: string;
  status: PlanRecord["status"];
  filename: string;
  created_at: string;
  approved_at: string | null;
  run_ids: string[];
  error: string | null;
  total_experiments: number;
  updated_at?: string;
  /** True while a Resilience Planning Agent job in this server process owns the generation. */
  generation_active?: boolean;
}

export interface Job {
  job_id: string;
  kind: "planner" | "execution" | "analysis" | "batch";
  status: JobStatus;
  stage: string | null;
  stages: string[] | null;
  progress: number;
  ref: Record<string, string>;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
  error: string | null;
  current_experiment: string | null;
  completed_experiments: number;
  total_experiments: number;
  log_count: number;
  logs: string[] | null;
  /** Batch jobs: the experiment record being analysed now. */
  current_record_id?: string | null;
}

export interface ExperimentSummary {
  id: string;
  run_id: string;
  run_name: string | null;
  source: "dashboard" | "legacy";
  experiment_id: string;
  target_service: string;
  fault_type: string;
  duration_seconds: number | null;
  actual_duration_seconds: number | null;
  overall_score: number | null;
  classification: Classification | null;
  health_status: HealthStatus | null;
  inject_ok: boolean | null;
  cleanup_ok: boolean | null;
  recovery_time_seconds: number | null;
  started_at: string | null;
  finished_at: string | null;
  rca_status: "completed" | "failed" | "missing";
  /** null for reports generated before RCA validation existed (legacy). */
  rca_validation_status?: ValidationStatus | null;
  /** Explicit-analysis lifecycle; the Resilience Analysis Agent only starts on request. */
  analysis_status?: AnalysisStatus;
  /** True when the executor saved this experiment's service logs at execution time. */
  evidence_saved?: boolean;
  /** Whether the experiment can be selected for analysis (single or multi), and why not. */
  analysis_eligible?: boolean;
  analysis_ineligible_reason?: string | null;
}

export type AnalysisStatus = "not_started" | "running" | "completed" | "failed";

export interface SavedEvidenceOverview {
  saved: boolean;
  collected_at?: string | null;
  window?: { since: string | null; until: string | null; applied: boolean; basis: string } | null;
  services?: Record<string, { status: string; lines: number }>;
  limitations?: string[];
}

export interface AnalysisStatusView {
  experiment_record_id: string;
  analysis_status: AnalysisStatus;
  job: Job | null;
  can_analyze: boolean;
  analyze_unavailable_reason: string | null;
  evidence: SavedEvidenceOverview;
  rca: RcaInfo | null;
}

export type ValidationStatus = "passed" | "passed_with_warnings" | "failed";

export interface TokenUsage {
  input_tokens: number | null;
  output_tokens: number | null;
  total_tokens: number | null;
}

/** Provenance recorded for every RCA generated since prompt v2.0 (absent on legacy reports). */
export interface AnalyzerMetadata {
  provider: string | null;
  model: string | null;
  response_model: string | null;
  temperature: number | null;
  prompt_version: string;
  evidence_schema_version?: string;
  validator_version?: string;
  started_at: string;
  generated_at: string | null;
  duration_seconds: number | null;
  llm_duration_seconds: number | null;
  usage: TokenUsage | null;
  response_id: string | null;
  finish_reason: string | null;
  source: string;
  status: "completed" | "failed";
  validation_status: ValidationStatus | null;
}

export interface ValidationIssue {
  check: string;
  severity: "error" | "warning";
  message: string;
  excerpt: string | null;
}

export interface RcaValidation {
  status: ValidationStatus;
  validator_version: string;
  validated_at: string;
  checks: { name: string; status: "passed" | "warning" | "failed" }[];
  errors: ValidationIssue[];
  warnings: ValidationIssue[];
  /** Set when the result came from re-validating an existing report. */
  revalidated?: boolean;
  validated_text?: "raw_llm_output" | "final_report";
}

/** A replaced validation result (or a marker that the report was never validated). */
export interface ValidationHistoryEntry {
  status: ValidationStatus | null;
  validator_version: string | null;
  validated_at: string | null;
  replaced_at: string;
  errors?: ValidationIssue[];
  warnings?: ValidationIssue[];
  note?: string;
}

export interface RevalidationResult {
  experiment_record_id: string;
  experiment_id: string;
  report_id: string;
  validation_status: ValidationStatus;
  validator_version: string;
  revalidated_at: string;
  validation: RcaValidation;
  previous_validation: RcaValidation | null;
  validation_history: ValidationHistoryEntry[];
}

export interface EvidenceSummary {
  evidence_schema_version: string;
  log_window: { since: string | null; until: string | null; basis: string; applied: boolean; padding_seconds: number } | null;
  timeline: { event: string; timestamp: string | null; basis: string; note: string }[];
  services: Record<string, { status: string; error: string | null; lines_in_window: number; entries_selected: number; lines_omitted: number }>;
  limitations: string[];
}

export interface RcaInfo {
  status: "completed" | "failed";
  rca_markdown: string;
  report_path: string | null;
  missing_sections: string[];
  generated_at: string | null;
  source: string;
  report_id: string;
  kind: "run" | "file" | "consolidated";
  analyzer?: AnalyzerMetadata;
  validation_status?: ValidationStatus;
  validation?: RcaValidation;
  evidence_summary?: EvidenceSummary;
  raw_llm_output?: string;
  error?: string;
  /** Earlier validation results replaced by re-validation, oldest first. */
  validation_history?: ValidationHistoryEntry[];
  revalidated_at?: string;
}

export interface RunView {
  run_id: string;
  source: string;
  name: string | null;
  status: string;
  plan_id: string | null;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
  overall_status: string | null;
  error: string | null;
}

export interface ExperimentDetail {
  summary: ExperimentSummary;
  configuration: ResilienceTest | null;
  result: ExperimentResult;
  rca: RcaInfo | null;
  run: RunView;
  can_analyze: boolean;
  analyze_unavailable_reason: string | null;
  analysis_status?: AnalysisStatus;
  /** The analysis job currently running for this experiment, if any. */
  analysis_job?: Job | null;
  evidence?: SavedEvidenceOverview;
}

export interface ReportSummary {
  report_id: string;
  kind: "run" | "file" | "consolidated";
  title: string;
  experiment_id: string | null;
  experiment_record_id: string | null;
  generated_at: string | null;
  missing_sections: string[];
  size_bytes: number;
}

export interface ReportDetail extends ReportSummary {
  markdown: string;
  present_sections: string[];
}

export interface ContainerView {
  available: boolean;
  state: string;
  health: string | null;
  status_text: string;
  reason: string | null;
  published_ports: string[];
  container_name?: string;
}

export interface ToxiproxyProxy {
  name: string;
  enabled: boolean;
  listen: string | null;
  upstream: string | null;
  toxics: { name: string; type: string; attributes: Record<string, unknown> }[];
}

export interface ComponentHealth {
  id: string;
  name: string;
  service: string;
  kind: string;
  container: ContainerView;
  application: {
    status: "healthy" | "degraded" | "down" | "unreachable" | "unknown";
    source: string;
    detail: string | null;
    latency_ms?: number;
    circuit_breaker?: Record<string, unknown> | null;
    proxies?: ToxiproxyProxy[];
    fault_target?: string;
  };
}

export interface HealthSnapshot {
  checked_at: string;
  overall: "healthy" | "degraded" | "unreachable";
  components: ComponentHealth[];
  docker: { available: boolean; reason: string | null; services: Record<string, unknown> };
  active_faults: { proxy_api: string; proxy: string; enabled: boolean; toxics: ToxiproxyProxy["toxics"] }[];
}

export interface Infrastructure {
  compose_file: string;
  compose: InfraParse | null;
  compose_error: string | null;
  health: HealthSnapshot;
}

export interface ActivityEntry {
  timestamp: string;
  agent: "planner" | "executor" | "analyzer";
  action: string;
  status: string;
  detail: string;
  ref: Record<string, string>;
}

export interface DashboardSummary {
  total_experiments: number;
  scored_experiments: number;
  average_score: number | null;
  classification_counts: Record<string, number>;
  resilient: number;
  partially_resilient: number;
  non_resilient: number;
  trend: {
    id: string;
    experiment_id: string;
    timestamp: string | null;
    score: number;
    classification: Classification | null;
    target_service: string;
    fault_type: string;
  }[];
  recent_experiments: ExperimentSummary[];
  latest_findings: {
    id: string;
    experiment_id: string;
    report_id: string;
    classification: Classification | null;
    generated_at: string | null;
    executive_summary: string | null;
  }[];
  activity: ActivityEntry[];
  active_execution: Job | null;
}

export interface Catalog {
  targets: { name: string; toxiproxy_api: string; probe_endpoint: string | null }[];
  fault_types: { name: FaultType; parameters: { name: string; description: string; required: boolean }[] }[];
  max_duration_seconds: number;
  execution_stages: string[];
  rca_sections: string[];
}

export interface SettingsView {
  project_root: string;
  data_dir: string;
  reports_dir: string;
  compose_file: string;
  compose_file_exists: boolean;
  api_base_url: string;
  healthcheck_url: string;
  proxy_api_map: Record<string, string>;
  openai_api_key_configured: boolean;
  planner_model: string;
  analyzer_model: string | null;
  analyzer: AnalyzerSettings;
  max_duration_seconds: number;
  max_compose_kb: number;
  cors_origins: string[];
  compose_project: string | null;
  version: string;
  cooldown_seconds: number;
  recovery_window_seconds: number;
  preflight_timeout_seconds: number;
  bandwidth_probe_payload_bytes: number;
}

/** Live Analyzer LLM configuration (environment variables; never includes the API key). */
export interface AnalyzerSettings {
  provider: string;
  model: string | null;
  temperature: number | null;
  timeout_seconds: number | null;
  sources: Record<string, string>;
  valid: boolean;
  error: string | null;
  api_key_env: string;
  api_key_configured: boolean;
  supported_providers: string[];
  env_vars: { provider: string; model: string; temperature: string; timeout_seconds: string };
  editable: boolean;
  restart_required: boolean;
}

// ── Multi-experiment analysis ───────────────────────────────

export type BatchStatus = "queued" | "running" | "completed" | "partially_failed" | "failed" | "interrupted";
export type BatchItemStatus = "pending" | "running" | "completed" | "reused" | "failed";

export interface BatchExperiment {
  record_id: string;
  run_id: string;
  experiment_id: string;
  target_service: string | null;
  fault_type: string | null;
  overall_score: number | null;
  classification: Classification | null;
  executed_at: string | null;
  /** analyse = no report yet; reuse = existing report kept; regenerate = explicitly re-analysed. */
  mode: "analyse" | "reuse" | "regenerate";
  status: BatchItemStatus;
  stage: string | null;
  error: string | null;
  report_id: string | null;
  report_path: string | null;
  validation_status: ValidationStatus | null;
  generated_at: string | null;
  started_at: string | null;
  finished_at: string | null;
  analysis_status: AnalysisStatus | null;
}

export interface ConsolidatedInfo {
  status: "not_started" | "running" | "completed" | "failed";
  reason?: string;
  report_id?: string;
  rca_markdown?: string;
  report_path?: string | null;
  generated_at?: string | null;
  missing_sections?: string[];
  experiment_ids?: string[];
  analyzer?: AnalyzerMetadata & { task?: string };
  validation_status?: ValidationStatus;
  validation?: RcaValidation;
  error?: string;
}

export interface BatchView {
  batch_id: string;
  status: BatchStatus;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
  updated_at: string | null;
  attempts: number;
  job_id: string | null;
  job: Job | null;
  stage: string | null;
  message: string | null;
  current_record_id: string | null;
  current_index: number | null;
  error: string | null;
  experiments: BatchExperiment[];
  progress: { total: number; completed: number; failed: number; running: number; pending: number };
  consolidated: ConsolidatedInfo | null;
  can_retry: boolean;
}
