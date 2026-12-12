export type ColumnName = "to_do" | "needs_you" | "running" | "ready" | "done" | "canceled";

export interface TaskRecord {
  task_id: string;
  title: string;
  repo: string;
  lane: string;
  column_name: ColumnName;
  head_sha: string | null;
  base_sha: string | null;
  pr_number: number | null;
  claimed_files: string[];
  needs_you_reason: string | null;
  needs_you_payload: Record<string, unknown> | null;
  needs_you_since: string | null;
  owner_approved_head_sha: string | null;
  review_cycle: number;
  updated_at: string;
}

export interface BoardResponse {
  repo: string;
  columns: Record<ColumnName, TaskRecord[]>;
  counts: Record<ColumnName, number>;
  pending_alerts: number;
  pending_secrets: number;
}

export interface ReviewCardRecord {
  id: number;
  cycle: number;
  verdict: "PASS" | "CHANGES_REQUESTED" | "BLOCKED";
  risk_score: number;
  owner_approval: "not_required" | "required";
  payload: {
    builder_model: string;
    critic_model: string;
    mutation_status: string;
    bugs_and_security: { status: string; findings: string[] };
    plan_match: { status: string; findings: string[] };
    test_quality: { status: string; findings: string[] };
  };
}

export interface TaskDetailResponse {
  task: TaskRecord;
  plan: {
    plan_sha256: string;
    approved: boolean;
    payload: {
      goal: string;
      allowed_files: string[];
      acceptance_criteria: string[];
      blast_radius_summary: string;
      recommended_pick: string;
    };
  } | null;
  review_cards: ReviewCardRecord[];
  dsse_present: boolean;
  secret_requests: SecretRequestRecord[];
}

export interface SecretRequestRecord {
  request_id: string;
  task_id: string;
  secret_name: string;
  justification: string;
  status: "pending" | "granted" | "denied" | "withdrawn";
  created_at: string;
}

export interface BrainHit {
  repo: string;
  rel_path: string;
  decision_id: string | null;
  title: string;
  status: string;
  excerpt: string;
  notice: string;
}

export interface HealthResponse {
  status: string;
  bind_policy: string;
  secret_access: string;
  repo: string;
  brokers: Array<{ name: string; layer: string; isolation: string }>;
}

export interface AdminOverviewResponse {
  secret_requests: SecretRequestRecord[];
  container_journal: Array<{ id: number; run_id: string; event: string; created_at: string }>;
  pending_alerts: Array<{ id: number; level: string; message: string; created_at: string }>;
  deferred_local_opt_in: string[];
}
