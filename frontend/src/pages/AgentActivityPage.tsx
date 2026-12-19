import React, { useCallback, useEffect, useState } from "react";
import { GitCompareArrows, RefreshCw } from "lucide-react";
import { useAuth } from "../context/AuthContext";
import { api } from "../services/api";
import { Campaign, FrameworkComparisonReport } from "../types/terminator";

export const AgentActivityPage: React.FC<{
  framework: string;
  campaignId?: string;
}> = ({ framework, campaignId }) => {
  const { session } = useAuth();
  const token = session?.access_token ?? "local-dev-token";
  const [campaigns, setCampaigns] = useState<Campaign[]>([]);
  const [comparison, setComparison] = useState<FrameworkComparisonReport | null>(null);
  const [loadingCompare, setLoadingCompare] = useState(false);
  const [tasks, setTasks] = useState<
    Array<{
      id: string;
      agent_name: string;
      framework: string;
      model_name: string;
      status: string;
      latency_ms: number;
      tool_calls_summary: Array<Record<string, unknown>>;
    }>
  >([]);
  const [auditLogs, setAuditLogs] = useState<
    Array<{
      id: string;
      actor_type: string;
      action: string;
      decision: string;
      reason: string;
      created_at: string;
    }>
  >([]);

  const loadComparison = useCallback(
    async (targetCampaignId?: string) => {
      setLoadingCompare(true);
      try {
        const cmp = await api.compareFrameworks(token, targetCampaignId);
        setComparison(cmp);
      } catch {
        // Ignore transient offline error
      } finally {
        setLoadingCompare(false);
      }
    },
    [token]
  );

  useEffect(() => {
    Promise.all([api.listCampaigns(token), api.listAuditLogs(token)])
      .then(async ([list, logs]) => {
        setCampaigns(list);
        setAuditLogs(logs);
        const resolvedId = campaignId || list[0]?.id;
        if (resolvedId) {
          const rep = await api.getCampaignReport(token, resolvedId);
          setTasks(rep.agent_tasks);
        }
        await loadComparison(resolvedId);
      })
      .catch(() => {});
  }, [token, campaignId, loadComparison]);

  const adk = comparison?.comparison.google_adk;
  const foundry = comparison?.comparison.azure_foundry;

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-2xl font-bold text-white">
            Adapter Activity &amp; Execution Logs
          </h1>
          <p className="mt-1 text-sm text-slate-400">
            One shared deterministic pipeline (<span className="font-mono">SharedAgentToolSet</span>)
            with two advisory provider adapters. No side-by-side SDK benchmark is fabricated inside
            the live product.
          </p>
        </div>
        <span className="rounded-lg border border-emerald-500/30 bg-emerald-500/10 px-3 py-1.5 font-mono text-xs text-emerald-300">
          Active Adapter: {framework}
        </span>
      </div>

      {/* Shared Pipeline Advisory Provider Summaries (never a side-by-side SDK comparison table) */}
      <div className="rounded-xl border border-indigo-500/30 bg-slate-900/80 p-5">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="flex items-center gap-2">
            <GitCompareArrows className="h-4 w-4 text-indigo-400" />
            <h2 className="text-base font-semibold text-white">
              Shared Pipeline · Advisory Provider Adapters
            </h2>
            {comparison?.simulated !== false && (
              <span className="rounded border border-amber-500/40 bg-amber-500/10 px-2 py-0.5 text-[11px] font-medium text-amber-300">
                Simulated
              </span>
            )}
          </div>
          <button
            type="button"
            disabled={loadingCompare}
            onClick={() => void loadComparison(campaignId || campaigns[0]?.id)}
            className="inline-flex items-center gap-1.5 rounded-lg border border-slate-700 bg-slate-950 px-3 py-1.5 text-xs font-medium text-indigo-300 hover:border-indigo-500/50 disabled:opacity-50"
          >
            <RefreshCw className={`h-3.5 w-3.5 ${loadingCompare ? "animate-spin" : ""}`} />
            {loadingCompare ? "Refreshing..." : "Refresh Adapter Summaries"}
          </button>
        </div>

        {comparison?.comparison_note && (
          <p className="mt-2 rounded-lg border border-slate-800 bg-slate-950/70 px-3 py-2 text-xs text-slate-400">
            {comparison.comparison_note}
          </p>
        )}

        {adk && foundry ? (
          <div className="mt-4 space-y-3">
            {[
              { title: "Google ADK Adapter (Advisory)", data: adk, accent: "border-emerald-500/30" },
              { title: "Azure AI Foundry Adapter (Advisory)", data: foundry, accent: "border-indigo-500/30" },
            ].map(({ title, data, accent }) => (
              <div
                key={title}
                className={`rounded-lg border ${accent} bg-slate-950/60 p-4 text-xs text-slate-200`}
              >
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <span className="font-semibold text-white">{title}</span>
                  <span className="font-mono text-[11px] text-slate-400">
                    pipeline: SharedAgentToolSet · adapter: {data.model_or_deployment}
                  </span>
                </div>
                <p className="mt-2 text-slate-300">{data.summary}</p>
                <div className="mt-2 flex flex-wrap gap-3 font-mono text-[11px] text-slate-400">
                  <span>orchestrator={data.orchestrator}</span>
                  <span>tool_adapter={data.tool_adapter}</span>
                  <span>hook={data.telemetry_hook}</span>
                  <span>tasks={data.agent_tasks_logged}</span>
                </div>
              </div>
            ))}
          </div>
        ) : (
          <p className="mt-3 text-xs text-slate-400">
            Loading simulated adapter summaries...
          </p>
        )}
      </div>

      <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-5">
        <h2 className="text-base font-semibold text-white">
          Campaign Agent Tasks ({campaigns.find((c) => c.id === campaignId)?.title ?? campaigns[0]?.title ?? "None"})
        </h2>
        {tasks.length === 0 ? (
          <p className="mt-2 text-xs text-slate-400">Run a campaign to view agent task traces.</p>
        ) : (
          <div className="mt-3 divide-y divide-slate-800">
            {tasks.map((t) => (
              <div key={t.id} className="flex items-center justify-between py-2.5 text-xs">
                <div>
                  <span className="font-semibold uppercase text-emerald-300">
                    {t.agent_name}
                  </span>{" "}
                  <span className="text-slate-400">
                    ({t.framework} · {t.model_name})
                  </span>
                  <div className="text-slate-400">
                    Tools: {t.tool_calls_summary.length} call(s) · {t.latency_ms} ms
                  </div>
                </div>
                <span className="rounded bg-slate-800 px-2 py-0.5 font-mono text-slate-200">
                  {t.status}
                </span>
              </div>
            ))}
          </div>
        )}
      </div>

      <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-5">
        <h2 className="text-base font-semibold text-white">
          Security &amp; Authorization Audit Logs
        </h2>
        {auditLogs.length === 0 ? (
          <p className="mt-2 text-xs text-slate-400">No audit events recorded yet.</p>
        ) : (
          <div className="mt-3 divide-y divide-slate-800">
            {auditLogs.slice(0, 15).map((log) => (
              <div key={log.id} className="flex items-center justify-between py-2 text-xs">
                <div>
                  <span className="font-mono text-slate-200">{log.action}</span>
                  {log.reason && (
                    <span className="ml-2 text-slate-400">— {log.reason}</span>
                  )}
                </div>
                <span
                  className={`rounded px-2 py-0.5 font-mono ${
                    log.decision === "denied"
                      ? "bg-rose-500/15 text-rose-300"
                      : "bg-emerald-500/15 text-emerald-300"
                  }`}
                >
                  {log.decision}
                </span>
              </div>
            ))}
          </div>
        )}
      </div>
    </div>
  );
};
