import type {
  AdminOverviewResponse,
  BoardResponse,
  BrainHit,
  HealthResponse,
  TaskDetailResponse,
} from "./types";

const BASE = "";
let bearerToken = "";

export function setCockpitBearerToken(token: string): void {
  bearerToken = token.trim();
}

export function getCockpitBearerToken(): string {
  return bearerToken;
}

async function jsonFetch<T>(path: string, init?: RequestInit): Promise<T> {
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
    ...(init?.headers as Record<string, string> | undefined),
  };
  if (init?.method === "POST" && bearerToken) {
    headers["Authorization"] = `Bearer ${bearerToken}`;
  }
  const res = await fetch(`${BASE}${path}`, { ...init, headers });
  if (!res.ok) {
    throw new Error(`HTTP ${res.status}: ${await res.text()}`);
  }
  return (await res.json()) as T;
}

export const cockpitApi = {
  health: () => jsonFetch<HealthResponse>("/api/health"),
  board: () => jsonFetch<BoardResponse>("/api/board"),
  taskDetail: (taskId: string) => jsonFetch<TaskDetailResponse>(`/api/tasks/${encodeURIComponent(taskId)}`),
  approvePlan: (taskId: string, planSha256: string) =>
    jsonFetch(`/api/tasks/${encodeURIComponent(taskId)}/approve-plan`, {
      method: "POST",
      body: JSON.stringify({ plan_sha256: planSha256 }),
    }),
  ownerApproveHead: (taskId: string, headSha: string) =>
    jsonFetch(`/api/tasks/${encodeURIComponent(taskId)}/owner-approve`, {
      method: "POST",
      body: JSON.stringify({ head_sha: headSha }),
    }),
  keepOrDelete: (taskId: string, decision: "done" | "canceled") =>
    jsonFetch(`/api/tasks/${encodeURIComponent(taskId)}/decision`, {
      method: "POST",
      body: JSON.stringify({ decision }),
    }),
  searchBrain: (q: string) =>
    jsonFetch<{ results: BrainHit[] }>(`/api/brain/search?q=${encodeURIComponent(q)}&limit=10`),
  adminOverview: () => jsonFetch<AdminOverviewResponse>("/api/admin/overview"),
  resolveSecret: (requestId: string, status: "granted" | "denied" | "withdrawn") =>
    jsonFetch(`/api/admin/secrets/${encodeURIComponent(requestId)}/resolve`, {
      method: "POST",
      body: JSON.stringify({ status }),
    }),
};
