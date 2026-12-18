import React, { useEffect, useState } from "react";
import { Download } from "lucide-react";
import { useAuth } from "../context/AuthContext";
import { api } from "../services/api";
import { Campaign } from "../types/terminator";
import { StatusBadge } from "../components/common/StatusBadge";

export const VerificationPage: React.FC = () => {
  const { session } = useAuth();
  const [campaigns, setCampaigns] = useState<Campaign[]>([]);
  const [selectedId, setSelectedId] = useState<string>("");
  const [report, setReport] = useState<Awaited<ReturnType<typeof api.getCampaignReport>> | null>(
    null
  );

  useEffect(() => {
    if (!session?.access_token) return;
    api
      .listCampaigns(session.access_token)
      .then((list) => {
        setCampaigns(list);
        if (list.length > 0) setSelectedId(list[0].id);
      })
      .catch(() => {});
  }, [session?.access_token]);

  useEffect(() => {
    if (!session?.access_token || !selectedId) return;
    api
      .getCampaignReport(session.access_token, selectedId)
      .then(setReport)
      .catch(() => setReport(null));
  }, [session?.access_token, selectedId]);

  const handleDownloadJson = () => {
    if (!report) return;
    const blob = new Blob([JSON.stringify(report, null, 2)], { type: "application/json" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `terminator-report-${selectedId}.json`;
    a.click();
    URL.revokeObjectURL(url);
  };

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div>
          <h1 className="text-2xl font-bold text-white">Verification & Reports</h1>
          <p className="mt-1 text-sm text-slate-400">
            Distinguishes Request Submitted, Acknowledged, Processing, Removal Confirmed, Publicly
            Inaccessible, Inconclusive, Rejected, and User Action Required.
          </p>
        </div>

        <div className="flex items-center gap-3">
          {campaigns.length > 0 && (
            <select
              value={selectedId}
              onChange={(e) => setSelectedId(e.target.value)}
              className="rounded-lg border border-slate-700 bg-slate-900 px-3 py-2 text-xs text-white"
            >
              {campaigns.map((c) => (
                <option key={c.id} value={c.id}>
                  {c.title}
                </option>
              ))}
            </select>
          )}
          <button
            type="button"
            disabled={!report}
            onClick={handleDownloadJson}
            className="inline-flex items-center gap-2 rounded-lg border border-slate-700 bg-slate-900 px-3 py-2 text-xs font-medium text-slate-200 hover:bg-slate-800 disabled:opacity-50"
          >
            <Download className="h-3.5 w-3.5" />
            Export Report JSON
          </button>
        </div>
      </div>

      {!report ? (
        <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-8 text-center text-sm text-slate-400">
          Select or run a campaign to inspect verification results and evidence reports.
        </div>
      ) : (() => {
        const isSimulated =
          report.execution_mode === "simulated" ||
          (report.execution_mode !== "live" && report.campaign.is_simulation);
        const labelForMetric = (key: string) => {
          if (
            isSimulated &&
            (key === "confirmed_removed" ||
              key === "confirmed_removals" ||
              key === "verified_removed")
          ) {
            return "simulated removals";
          }
          return key.replaceAll("_", " ");
        };
        return (
        <div className="space-y-6">
          <div className="grid gap-3 sm:grid-cols-3 lg:grid-cols-6">
            {Object.entries(report.counts).map(([k, val]) => (
              <div key={k} className="rounded-xl border border-slate-800 bg-slate-900/70 p-3">
                <div className="text-[11px] uppercase text-slate-400">{labelForMetric(k)}</div>
                <div className="mt-1 text-xl font-bold text-white">{val}</div>
              </div>
            ))}
          </div>

          <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-5">
            <h2 className="text-base font-semibold text-white">Verification Checks</h2>
            {report.verifications.length === 0 ? (
              <p className="mt-2 text-xs text-slate-400">No verification checks recorded yet.</p>
            ) : (
              <div className="mt-3 divide-y divide-slate-800">
                {report.verifications.map((v) => (
                  <div key={v.id} className="flex items-center justify-between py-3 text-xs">
                    <div>
                      <div className="font-medium text-white">{v.notes}</div>
                      <div className="text-slate-400">
                        Method: {v.check_method} · HTTP: {v.http_status ?? "—"}
                      </div>
                    </div>
                    <StatusBadge
                      status={
                        isSimulated && v.outcome === "CONFIRMED_REMOVED"
                          ? "SIMULATED_REMOVAL"
                          : v.outcome
                      }
                    />
                  </div>
                ))}
              </div>
            )}
          </div>
        </div>
        );
      })()}
    </div>
  );
};
