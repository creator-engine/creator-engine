import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  AlertTriangle,
  BookOpen,
  CheckCircle2,
  Columns3,
  Cpu,
  KeyRound,
  Radio,
  Search,
  ShieldAlert,
  ShieldCheck,
  Terminal,
} from "lucide-react";
import { useEffect, useState } from "react";
import { cockpitApi, setCockpitBearerToken } from "./api";
import type { ColumnName, TaskRecord } from "./types";

type Screen = "board" | "workspace" | "brain" | "admin";

const COLUMN_META: Array<{ key: ColumnName; label: string; accent: string }> = [
  { key: "to_do", label: "To do", accent: "border-zinc-700" },
  { key: "needs_you", label: "Needs you", accent: "border-amber-500/70" },
  { key: "running", label: "Running", accent: "border-blue-500/70" },
  { key: "ready", label: "Ready", accent: "border-emerald-500/70" },
  { key: "done", label: "Done", accent: "border-zinc-700" },
  { key: "canceled", label: "Canceled", accent: "border-rose-800/70" },
];

function waitLabel(since: string | null): string {
  if (!since) return "";
  const mins = Math.max(0, Math.floor((Date.now() - Date.parse(since)) / 60000));
  return mins < 60 ? `${mins}m waiting` : `${Math.floor(mins / 60)}h ${mins % 60}m waiting`;
}

export function CockpitApp() {
  const qc = useQueryClient();
  const [screen, setScreen] = useState<Screen>("board");
  const [selectedTaskId, setSelectedTaskId] = useState<string | null>(null);
  const [brainQuery, setBrainQuery] = useState("ADR-0001");
  const [sseConnected, setSseConnected] = useState(false);
  const [tokenInput, setTokenInput] = useState("");
  const [actionError, setActionError] = useState<string | null>(null);

  // Live SSE stream from SQLite WAL (/api/events/stream)
  useEffect(() => {
    const es = new EventSource("/api/events/stream?follow=true");
    es.onopen = () => setSseConnected(true);
    es.onerror = () => setSseConnected(false);
    const invalidate = () => {
      void qc.invalidateQueries({ queryKey: ["board"] });
      void qc.invalidateQueries({ queryKey: ["task"] });
      void qc.invalidateQueries({ queryKey: ["admin"] });
    };
    for (const ev of [
      "task_created",
      "task_transition",
      "plan_approved",
      "review_card_saved",
      "dsse_signed",
      "secret_requested",
      "secret_request_resolved",
      "alert",
    ]) {
      es.addEventListener(ev, invalidate);
    }
    return () => {
      es.close();
      setSseConnected(false);
    };
  }, [qc]);

  const healthQ = useQuery({ queryKey: ["health"], queryFn: cockpitApi.health });
  const boardQ = useQuery({ queryKey: ["board"], queryFn: cockpitApi.board });
  const adminQ = useQuery({ queryKey: ["admin"], queryFn: cockpitApi.adminOverview, enabled: screen === "admin" });
  const brainQ = useQuery({
    queryKey: ["brain", brainQuery],
    queryFn: () => cockpitApi.searchBrain(brainQuery),
    enabled: screen === "brain" && brainQuery.trim().length > 0,
  });

  const allTasks: TaskRecord[] = boardQ.data ? Object.values(boardQ.data.columns).flat() : [];
  const activeTaskId = selectedTaskId ?? allTasks[0]?.task_id ?? null;

  const detailQ = useQuery({
    queryKey: ["task", activeTaskId],
    queryFn: () => cockpitApi.taskDetail(activeTaskId!),
    enabled: screen === "workspace" && activeTaskId !== null,
  });

  const onSuccess = () => {
    setActionError(null);
    void qc.invalidateQueries({ queryKey: ["board"] });
    void qc.invalidateQueries({ queryKey: ["task"] });
    void qc.invalidateQueries({ queryKey: ["admin"] });
  };
  const onError = (err: Error) => setActionError(err.message);

  const approvePlanM = useMutation({
    mutationFn: ({ id, sha }: { id: string; sha: string }) => cockpitApi.approvePlan(id, sha),
    onSuccess,
    onError,
  });
  const ownerApproveM = useMutation({
    mutationFn: ({ id, sha }: { id: string; sha: string }) => cockpitApi.ownerApproveHead(id, sha),
    onSuccess,
    onError,
  });
  const keepOrDeleteM = useMutation({
    mutationFn: ({ id, decision }: { id: string; decision: "done" | "canceled" }) =>
      cockpitApi.keepOrDelete(id, decision),
    onSuccess,
    onError,
  });
  const resolveSecretM = useMutation({
    mutationFn: ({ id, status }: { id: string; status: "granted" | "denied" | "withdrawn" }) =>
      cockpitApi.resolveSecret(id, status),
    onSuccess,
    onError,
  });

  return (
    <div className="min-h-screen bg-[#0a0c12] text-zinc-100">
      <header className="border-b border-[#272f45] bg-[#121520] px-5 py-3 flex flex-wrap items-center justify-between gap-3">
        <div className="flex items-center gap-3">
          <ShieldCheck className="w-5 h-5 text-blue-400" />
          <div>
            <h1 className="text-sm font-bold tracking-tight">CE4 Lean Dark Factory — Cockpit</h1>
            <p className="text-xs text-zinc-400 flex items-center gap-2">
              <span>{healthQ.data?.repo ?? "127.0.0.1"} · Localhost-Only · Zero Secret Access</span>
              <span className={`inline-flex items-center gap-1 ${sseConnected ? "text-emerald-400" : "text-amber-400"}`}>
                <Radio className="w-3 h-3" /> {sseConnected ? "SSE Live" : "SSE Reconnecting"}
              </span>
            </p>
          </div>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <input
            type="password"
            value={tokenInput}
            onChange={(e) => {
              setTokenInput(e.target.value);
              setCockpitBearerToken(e.target.value);
            }}
            placeholder="Session Bearer Token"
            className="rounded-lg border border-[#272f45] bg-[#0a0c12] px-2.5 py-1 text-xs text-zinc-200 w-44"
          />
          <nav className="flex items-center gap-1.5">
            {(
              [
                ["board", "6-Col Board", Columns3],
                ["workspace", "3-Pane Review", Terminal],
                ["brain", "FTS5 Brain", BookOpen],
                ["admin", "Admin & Brokers", KeyRound],
              ] as const
            ).map(([id, label, Icon]) => (
              <button
                key={id}
                onClick={() => setScreen(id)}
                className={`flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs font-semibold border transition ${
                  screen === id
                    ? "bg-blue-600 border-blue-500 text-white"
                    : "bg-[#191e2e] border-[#272f45] text-zinc-300 hover:border-blue-500"
                }`}
              >
                <Icon className="w-3.5 h-3.5" />
                {label}
              </button>
            ))}
          </nav>
        </div>
      </header>

      {actionError && (
        <div className="mx-auto max-w-7xl px-5 pt-3">
          <div className="rounded-lg border border-rose-500/60 bg-rose-950/40 px-3 py-2 text-xs text-rose-200">
            Action refused: {actionError}
          </div>
        </div>
      )}

      <main className="mx-auto max-w-7xl p-5">
        {screen === "board" && (
          <section className="grid grid-cols-1 md:grid-cols-3 lg:grid-cols-6 gap-3">
            {COLUMN_META.map(({ key, label, accent }) => {
              const items = boardQ.data?.columns[key] ?? [];
              return (
                <div key={key} className={`rounded-xl border ${accent} bg-[#121520] p-3 flex flex-col gap-2`}>
                  <div className="flex items-center justify-between text-xs font-bold uppercase tracking-wide text-zinc-400">
                    <span>{label}</span>
                    <span className="rounded-full bg-[#191e2e] px-2 py-0.5 text-zinc-200">{items.length}</span>
                  </div>
                  {items.map((t) => (
                    <button
                      key={t.task_id}
                      onClick={() => {
                        setSelectedTaskId(t.task_id);
                        setScreen("workspace");
                      }}
                      className="text-left rounded-lg border border-[#272f45] bg-[#191e2e] p-2.5 hover:border-blue-500 transition"
                    >
                      <div className="flex items-center justify-between text-[11px] font-mono text-zinc-400">
                        <span>{t.task_id}</span>
                        <span className="text-blue-400">{t.lane.replace("lane_", "L").split("_")[0]}</span>
                      </div>
                      <div className="mt-1 text-xs font-semibold text-zinc-100">{t.title}</div>
                      {t.column_name === "needs_you" && (
                        <div className="mt-2 flex flex-wrap items-center gap-1 text-[10px] text-amber-300">
                          <AlertTriangle className="w-3 h-3" />
                          <span>{t.needs_you_reason}</span>
                          {t.needs_you_since && <span className="ml-auto">{waitLabel(t.needs_you_since)}</span>}
                        </div>
                      )}
                    </button>
                  ))}
                  {items.length === 0 && <div className="text-[11px] text-zinc-500 py-4 text-center">Empty</div>}
                </div>
              );
            })}
          </section>
        )}

        {screen === "workspace" && (
          <section className="grid grid-cols-1 lg:grid-cols-12 gap-4">
            <aside className="lg:col-span-3 rounded-xl border border-[#272f45] bg-[#121520] p-3 space-y-2">
              <h2 className="text-xs font-bold uppercase text-zinc-400">Tasks</h2>
              {allTasks.map((t) => (
                <button
                  key={t.task_id}
                  onClick={() => setSelectedTaskId(t.task_id)}
                  className={`w-full text-left rounded-lg border p-2.5 text-xs ${
                    t.task_id === activeTaskId
                      ? "border-blue-500 bg-blue-950/30"
                      : "border-[#272f45] bg-[#191e2e] hover:border-blue-500/60"
                  }`}
                >
                  <div className="font-mono text-[11px] text-zinc-400">{t.task_id} · {t.column_name}</div>
                  <div className="font-semibold text-zinc-100 mt-0.5">{t.title}</div>
                </button>
              ))}
            </aside>

            <div className="lg:col-span-5 rounded-xl border border-[#272f45] bg-[#121520] p-4 space-y-3">
              <h2 className="text-xs font-bold uppercase text-zinc-400">Plan Scope & Mutation Findings</h2>
              {detailQ.data?.plan ? (
                <div className="space-y-2 text-xs">
                  <div className="rounded-lg bg-[#191e2e] border border-[#272f45] p-3">
                    <div className="font-semibold text-zinc-100">{detailQ.data.plan.payload.goal}</div>
                    <p className="mt-1 text-zinc-400">{detailQ.data.plan.payload.blast_radius_summary}</p>
                    <div className="mt-2 font-mono text-[11px] text-blue-300">
                      plan_sha256: {detailQ.data.plan.plan_sha256.slice(0, 16)}…
                    </div>
                  </div>
                  <div className="rounded-lg bg-[#07090e] border border-[#272f45] p-3 font-mono text-[11px] space-y-1">
                    <div className="text-zinc-400"># Host-enforced allowed_files:</div>
                    {detailQ.data.plan.payload.allowed_files.map((f) => (
                      <div key={f} className="text-emerald-300">+ {f}</div>
                    ))}
                  </div>
                  {detailQ.data.review_cards[0] && (
                    <div className="rounded-lg bg-[#07090e] border border-amber-500/40 p-3 font-mono text-[11px] space-y-1">
                      <div className="text-amber-300">
                        # Planted-Bug Status: {detailQ.data.review_cards[0].payload.mutation_status}
                      </div>
                      {detailQ.data.review_cards[0].payload.test_quality.findings.map((msg, i) => (
                        <div key={i} className="text-rose-300">! {msg}</div>
                      ))}
                    </div>
                  )}
                </div>
              ) : (
                <div className="text-xs text-zinc-500">Select a task to inspect its Plan & Mutation status.</div>
              )}
            </div>

            <div className="lg:col-span-4 rounded-xl border border-[#272f45] bg-[#121520] p-4 space-y-3">
              <h2 className="text-xs font-bold uppercase text-zinc-400">3-Axis Disprove-Done Card & Actions</h2>
              {detailQ.data?.review_cards[0] ? (
                <div className="space-y-2 text-xs">
                  {(() => {
                    const rc = detailQ.data.review_cards[0];
                    return (
                      <>
                        <div className="flex items-center justify-between rounded-lg bg-[#191e2e] p-2.5 border border-[#272f45]">
                          <span className="font-bold">Verdict: {rc.verdict}</span>
                          <span className="rounded-full bg-amber-500/20 px-2 py-0.5 text-amber-300 font-mono">
                            Risk {rc.risk_score}/10
                          </span>
                        </div>
                        <div className="rounded-lg bg-[#191e2e] p-2.5 border border-[#272f45] space-y-1">
                          <div>Bugs & Security: <strong>{rc.payload.bugs_and_security.status}</strong></div>
                          <div>Plan Match: <strong>{rc.payload.plan_match.status}</strong></div>
                          <div>Test Quality / Planted-Bug: <strong>{rc.payload.mutation_status}</strong></div>
                          <div className="text-[11px] text-zinc-400">
                            {rc.payload.critic_model} vs {rc.payload.builder_model} · DSSE:{" "}
                            {detailQ.data.dsse_present ? "SIGNED" : "UNSIGNED"}
                          </div>
                        </div>
                      </>
                    );
                  })()}
                </div>
              ) : (
                <div className="text-xs text-zinc-500">No review card recorded yet.</div>
              )}

              {detailQ.data && (
                <div className="flex flex-wrap gap-2 pt-2 border-t border-[#272f45]">
                  {detailQ.data.plan && !detailQ.data.plan.approved && detailQ.data.task.column_name === "needs_you" && (
                    <button
                      onClick={() =>
                        approvePlanM.mutate({
                          id: detailQ.data.task.task_id,
                          sha: detailQ.data.plan!.plan_sha256,
                        })
                      }
                      className="rounded-lg bg-blue-600 px-3 py-1.5 text-xs font-bold hover:bg-blue-500"
                    >
                      1-Click Approve Plan
                    </button>
                  )}
                  {detailQ.data.task.head_sha && (
                    <button
                      onClick={() =>
                        ownerApproveM.mutate({
                          id: detailQ.data.task.task_id,
                          sha: detailQ.data.task.head_sha!,
                        })
                      }
                      className="rounded-lg bg-amber-600 px-3 py-1.5 text-xs font-bold hover:bg-amber-500"
                    >
                      Approve Exact Head
                    </button>
                  )}
                  {detailQ.data.task.column_name === "ready" && detailQ.data.dsse_present && (
                    <button
                      onClick={() => keepOrDeleteM.mutate({ id: detailQ.data.task.task_id, decision: "done" })}
                      className="rounded-lg bg-emerald-600 px-3 py-1.5 text-xs font-bold hover:bg-emerald-500"
                    >
                      Keep (Done)
                    </button>
                  )}
                  {detailQ.data.task.column_name !== "done" && detailQ.data.task.column_name !== "canceled" && (
                    <button
                      onClick={() => keepOrDeleteM.mutate({ id: detailQ.data.task.task_id, decision: "canceled" })}
                      className="rounded-lg bg-rose-700 px-3 py-1.5 text-xs font-bold hover:bg-rose-600"
                    >
                      Delete (Cancel)
                    </button>
                  )}
                </div>
              )}
            </div>
          </section>
        )}

        {screen === "brain" && (
          <section className="space-y-4">
            <div className="rounded-xl border border-[#272f45] bg-[#121520] p-4 flex items-center gap-2">
              <Search className="w-4 h-4 text-zinc-400" />
              <input
                value={brainQuery}
                onChange={(e) => setBrainQuery(e.target.value)}
                placeholder="Search deterministic SQLite FTS5 Brain (e.g. ADR-0001)..."
                className="w-full bg-transparent text-sm focus:outline-none"
              />
            </div>
            <div className="rounded-xl border border-amber-500/40 bg-amber-950/20 px-4 py-2 text-xs text-amber-200 flex items-center gap-2">
              <ShieldAlert className="w-4 h-4 shrink-0" />
              <span>BREADCRUMB ONLY — Brain/FTS5 recall is never ground truth; verify against HEAD code first.</span>
            </div>
            <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
              {(brainQ.data?.results ?? []).map((hit) => (
                <div key={hit.rel_path} className="rounded-xl border border-[#272f45] bg-[#121520] p-4 space-y-1.5">
                  <div className="flex items-center justify-between text-xs">
                    <span className="font-bold text-blue-300">{hit.title}</span>
                    <span className="font-mono text-[11px] text-zinc-400">{hit.decision_id ?? hit.status}</span>
                  </div>
                  <div className="font-mono text-[11px] text-zinc-400">{hit.rel_path}</div>
                  <p className="text-xs text-zinc-300">{hit.excerpt}</p>
                </div>
              ))}
            </div>
          </section>
        )}

        {screen === "admin" && (
          <section className="grid grid-cols-1 lg:grid-cols-2 gap-4">
            <div className="rounded-xl border border-[#272f45] bg-[#121520] p-4 space-y-3">
              <h2 className="text-xs font-bold uppercase text-zinc-400 flex items-center gap-1.5">
                <Cpu className="w-4 h-4 text-blue-400" /> 5 Isolated Brokers & Alerts
              </h2>
              <div className="space-y-2">
                {(healthQ.data?.brokers ?? []).map((b) => (
                  <div key={b.name} className="flex items-center justify-between rounded-lg bg-[#191e2e] border border-[#272f45] px-3 py-2 text-xs">
                    <span className="font-mono font-semibold">{b.name}</span>
                    <span className="text-emerald-400 flex items-center gap-1">
                      <CheckCircle2 className="w-3.5 h-3.5" /> Layer {b.layer} · {b.isolation}
                    </span>
                  </div>
                ))}
              </div>
              {(adminQ.data?.pending_alerts.length ?? 0) > 0 && (
                <div className="pt-2 border-t border-[#272f45] space-y-1">
                  <div className="text-xs font-bold text-rose-300">Pending Alerts</div>
                  {adminQ.data!.pending_alerts.map((a) => (
                    <div key={a.id} className="text-xs text-rose-200 font-mono">
                      [{a.level}] {a.message}
                    </div>
                  ))}
                </div>
              )}
              <div className="pt-2 border-t border-[#272f45] text-xs text-zinc-400">
                <div className="font-semibold text-zinc-300 mb-1">DEFERRED_UNTIL_OWNER_LOCAL_OPT_IN:</div>
                {(adminQ.data?.deferred_local_opt_in ?? []).join(" · ")}
              </div>
            </div>

            <div className="rounded-xl border border-[#272f45] bg-[#121520] p-4 space-y-3">
              <h2 className="text-xs font-bold uppercase text-zinc-400">Worker JIT Secrets & Container Journal</h2>
              {(adminQ.data?.secret_requests ?? []).map((s) => (
                <div key={s.request_id} className="rounded-lg bg-[#191e2e] border border-[#272f45] p-3 text-xs space-y-2">
                  <div className="flex items-center justify-between">
                    <span className="font-mono font-bold text-zinc-100">{s.secret_name}</span>
                    <span className="rounded-full bg-[#121520] px-2 py-0.5 font-mono text-[11px]">{s.status}</span>
                  </div>
                  <div className="text-zinc-400">{s.task_id} — {s.justification}</div>
                  {s.status === "pending" && (
                    <div className="flex gap-2">
                      <button
                        onClick={() => resolveSecretM.mutate({ id: s.request_id, status: "granted" })}
                        className="rounded bg-emerald-600 px-2.5 py-1 font-bold"
                      >
                        Grant JIT
                      </button>
                      <button
                        onClick={() => resolveSecretM.mutate({ id: s.request_id, status: "denied" })}
                        className="rounded bg-rose-700 px-2.5 py-1 font-bold"
                      >
                        Deny
                      </button>
                    </div>
                  )}
                </div>
              ))}
              {(adminQ.data?.container_journal.length ?? 0) > 0 && (
                <div className="pt-2 border-t border-[#272f45] space-y-1">
                  <div className="text-xs font-bold text-zinc-300">Container Journal</div>
                  {adminQ.data!.container_journal.slice(0, 8).map((c) => (
                    <div key={c.id} className="text-[11px] font-mono text-zinc-400">
                      {c.run_id} · {c.event}
                    </div>
                  ))}
                </div>
              )}
            </div>
          </section>
        )}
      </main>
    </div>
  );
}
