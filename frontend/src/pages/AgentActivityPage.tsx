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
            Agent Activity &amp; ADK vs Azure Comparison
          </h1>
          <p className="mt-1 text-sm text-slate-400">
            Execution traces across the 6 specialized agents and side-by-side framework
            differences on the identical ToolGateway pipeline.
          </p>
        </div>
        <span className="rounded-lg border border-emerald-500/30 bg-emerald-500/10 px-3 py-1.5 font-mono text-xs text-emerald-300">
          Active Runner: {framework}
        </span>
      </div>

      {/* ADK vs Azure Foundry Side-by-Side Comparison */}
      <div className="rounded-xl border border-indigo-500/30 bg-slate-900/80 p-5">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="flex items-center gap-2">
            <GitCompareArrows className="h-4 w-4 text-indigo-400" />
            <h2 className="text-base font-semibold text-white">
              Google ADK vs Microsoft Azure AI Foundry
            </h2>
          </div>
          <button
            type="button"
            disabled={loadingCompare}
            onClick={() => void loadComparison(campaignId || campaigns[0]?.id)}
            className="inline-flex items-center gap-1.5 rounded-lg border border-slate-700 bg-slate-950 px-3 py-1.5 text-xs font-medium text-indigo-300 hover:border-indigo-500/50 disabled:opacity-50"
          >
            <RefreshCw className={`h-3.5 w-3.5 ${loadingCompare ? "animate-spin" : ""}`} />
            {loadingCompare ? "Benchmarking..." : "Re-run Side-by-Side Comparison"}
          </button>
        </div>

        {adk && foundry ? (
          <div className="mt-4 overflow-x-auto">
            <table className="w-full text-left text-xs">
              <thead>
                <tr className="border-b border-slate-800 text-slate-400">
                  <th className="py-2 pr-4 font-medium">Dimension</th>
                  <th className="py-2 pr-4 font-semibold text-emerald-300">Google ADK</th>
                  <th className="py-2 font-semibold text-indigo-300">Azure AI Foundry</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-800/70 text-slate-200">
                <tr>
                  <td className="py-2 pr-4 text-slate-400">Orchestrator</td>
                  <td className="py-2 pr-4 font-mono">{adk.orchestrator}</td>
                  <td className="py-2 font-mono">{foundry.orchestrator}</td>
                </tr>
                <tr>
                  <td className="py-2 pr-4 text-slate-400">Model / Deployment</td>
                  <td className="py-2 pr-4 font-mono">{adk.model_or_deployment}</td>
                  <td className="py-2 font-mono">{foundry.model_or_deployment}</td>
                </tr>
                <tr>
                  <td className="py-2 pr-4 text-slate-400">Tool Adapter</td>
                  <td className="py-2 pr-4 font-mono">{adk.tool_adapter}</td>
                  <td className="py-2 font-mono">{foundry.tool_adapter}</td>
                </tr>
                <tr>
                  <td className="py-2 pr-4 text-slate-400">Telemetry Hook</td>
                  <td className="py-2 pr-4 font-mono">{adk.telemetry_hook}</td>
                  <td className="py-2 font-mono">{foundry.telemetry_hook}</td>
                </tr>
                <tr>
                  <td className="py-2 pr-4 text-slate-400">Parity Run Latency</td>
                  <td className="py-2 pr-4">{adk.latency_ms} ms</td>
                  <td className="py-2">{foundry.latency_ms} ms</td>
                </tr>
                <tr>
                  <td className="py-2 pr-4 text-slate-400">Stages Logged</td>
                  <td className="py-2 pr-4">
                    {adk.agent_tasks_logged} ({adk.unique_agents_observed} agents)
                  </td>
                  <td className="py-2">
                    {foundry.agent_tasks_logged} ({foundry.unique_agents_observed} agents)
                  </td>
                </tr>
                <tr>
                  <td className="py-2 pr-4 text-slate-400">Confirmed Removals / False Claims</td>
                  <td className="py-2 pr-4 text-emerald-400">
                    {adk.confirmed_removals} removed · {adk.false_deletion_claims} false claims
                  </td>
                  <td className="py-2 text-emerald-400">
                    {foundry.confirmed_removals} removed · {foundry.false_deletion_claims}{" "}
                    false claims
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
        ) : (
          <p className="mt-3 text-xs text-slate-400">
            Loading side-by-side comparison benchmark...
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
