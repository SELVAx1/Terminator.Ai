import React from "react";
import { AlertTriangle, CheckCircle2, ClipboardList, GitCompareArrows } from "lucide-react";

interface VerificationResultCardProps {
  payload: Record<string, unknown>;
  onInspectReport: () => void;
  onCompareFrameworks?: () => void;
}

export const VerificationResultCard: React.FC<VerificationResultCardProps> = ({
  payload,
  onInspectReport,
  onCompareFrameworks,
}) => {
  const campaignStatus = String(payload.campaign_status ?? "VERIFIED");
  const counts = (payload.counts as Record<string, number> | undefined) ?? {};
  const blockedAccounts = Array.isArray(payload.blocked_accounts)
    ? (payload.blocked_accounts as Array<Record<string, unknown>>)
    : [];
  const failedItems = Array.isArray(payload.failed_items)
    ? (payload.failed_items as Array<Record<string, unknown>>)
    : [];
  const verifications = Array.isArray(payload.verifications)
    ? (payload.verifications as Array<Record<string, unknown>>)
    : [];
  const fw = payload.framework_execution as Record<string, unknown> | undefined;

  const confirmedRemoved = counts.confirmed_removed ?? counts.verified_removed ?? 0;
  const unverifiedCount = counts.unverified ?? 0;
  const failedSkipped = counts.failed_skipped ?? 0;
  const blockedPlatforms = counts.blocked_platforms ?? blockedAccounts.length;
  const explicitMode = String(payload.execution_mode ?? "");
  const hasSimulatedNotes = verifications.some((v) =>
    String(v.notes ?? "").toLowerCase().includes("simulation")
  );
  const liveModeMismatch = explicitMode === "live" && hasSimulatedNotes;
  const isSimulated = explicitMode === "simulated" || (explicitMode !== "live" && hasSimulatedNotes);

  return (
    <div className="ml-11 max-w-2xl rounded-xl border border-slate-700 bg-slate-900 p-4">
      <div className="flex items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <CheckCircle2 className="h-4 w-4 text-emerald-400" />
          <h4 className="text-sm font-semibold text-white">
            Verification &amp; Campaign Result
          </h4>
        </div>
        <div className="flex items-center gap-2">
          <span
            className={`rounded-full px-2.5 py-0.5 text-[11px] font-semibold ${
              isSimulated
                ? "bg-indigo-500/20 text-indigo-300"
                : "bg-amber-500/20 text-amber-300"
            }`}
          >
            {isSimulated ? "Simulated Run (Sandbox)" : "Live Verified"}
          </span>
          <span className="rounded-full bg-emerald-500/15 px-2.5 py-0.5 text-xs font-semibold text-emerald-300">
            {campaignStatus}
          </span>
        </div>
      </div>

      <div className="mt-3 grid grid-cols-5 gap-1.5 text-center">
        <div className="rounded-lg border border-slate-800 bg-slate-950 p-2">
          <div className="text-base font-bold text-emerald-400">{confirmedRemoved}</div>
          <div className="text-[10px] leading-tight text-slate-400">
            {isSimulated ? "Simulated Removals" : "Confirmed Removed"}
          </div>
        </div>
        <div className="rounded-lg border border-slate-800 bg-slate-950 p-2">
          <div className="text-base font-bold text-amber-400">
            {counts.publicly_inaccessible ?? 0}
          </div>
          <div className="text-[10px] leading-tight text-slate-400">Publicly Inaccessible</div>
        </div>
        <div className="rounded-lg border border-slate-800 bg-slate-950 p-2" data-testid="box-unverified">
          <div className="text-base font-bold text-slate-300">{unverifiedCount}</div>
          <div className="text-[10px] leading-tight text-slate-400">Unverified</div>
        </div>
        <div className="rounded-lg border border-slate-800 bg-slate-950 p-2" data-testid="box-failed">
          <div className="text-base font-bold text-rose-400">{failedSkipped}</div>
          <div className="text-[10px] leading-tight text-slate-400">Failed / Skipped</div>
        </div>
        <div className="rounded-lg border border-slate-800 bg-slate-950 p-2">
          <div className="text-base font-bold text-orange-300">{blockedPlatforms}</div>
          <div className="text-[10px] leading-tight text-slate-400">Blocked Platforms</div>
        </div>
      </div>

      {liveModeMismatch && (
        <div className="mt-3 rounded-lg border border-rose-500/50 bg-rose-500/10 px-3 py-2 text-xs font-medium text-rose-200">
          Mode mismatch: this campaign was stored as live, but simulated verification notes were
          received. Do not treat these items as removed.
        </div>
      )}

      {blockedAccounts.length > 0 && (
        <div className="mt-3 space-y-2">
          {blockedAccounts.map((blk, i) => (
            <div
              key={`${String(blk.platform)}-${i}`}
              className="rounded-lg border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-xs text-amber-200"
            >
              <div className="flex items-center gap-1.5 font-semibold">
                <AlertTriangle className="h-3.5 w-3.5 text-amber-400" />
                {String(blk.platform ?? "platform").toUpperCase()} · {String(blk.status ?? "BLOCKED")} (
                {String(blk.block_type ?? "platform_block")})
              </div>
              <div className="mt-1 text-amber-100/90">
                {String(blk.resume_note ?? "Account is in cooldown; unverified items were not removed.")}
              </div>
            </div>
          ))}
        </div>
      )}

      {failedItems.length > 0 && (
        <div className="mt-3 space-y-1 border-t border-slate-800 pt-2.5 text-xs">
          <div className="text-[11px] font-semibold text-rose-300">
            Skipped Failures (zero retries)
          </div>
          {failedItems.slice(0, 4).map((item, idx) => (
            <div
              key={String(item.request_id ?? idx)}
              className="flex items-center justify-between gap-2 text-slate-300"
            >
              <span className="truncate">{String(item.reason ?? "Action failed")}</span>
              <span className="shrink-0 font-mono text-[11px] text-rose-300">
                {String(item.error_code ?? "FAILED")}
              </span>
            </div>
          ))}
        </div>
      )}

      {fw && (
        <div className="mt-3 flex flex-wrap items-center justify-between gap-2 rounded-lg border border-slate-800 bg-slate-950/70 px-3 py-2 text-[11px] text-slate-300">
          <div>
            <span className="font-semibold text-emerald-300">
              {String(fw.orchestrator ?? fw.active_framework)}
            </span>{" "}
            · {String(fw.model_name ?? "")} ·{" "}
            <span className="font-mono text-slate-400">
              {String(fw.telemetry_hook ?? "")}
            </span>
          </div>
          <div className="text-slate-400">
            {Number(fw.stages_recorded ?? 0)} stages · {Number(fw.total_latency_ms ?? 0)} ms
          </div>
        </div>
      )}

      {verifications.length > 0 && (
        <div className="mt-3 space-y-1.5 border-t border-slate-800 pt-2.5 text-xs">
          {verifications.slice(0, 4).map((v, index) => {
            const rawOutcome = String(v.outcome ?? "unknown");
            const displayOutcome =
              isSimulated && rawOutcome === "CONFIRMED_REMOVED"
                ? "SIMULATED_REMOVAL"
                : rawOutcome;
            const rawNotes = String(v.notes ?? v.check_method ?? "Check");
            const displayNotes =
              isSimulated && rawNotes.toLowerCase().includes("dual-view check confirmed removal")
                ? "Simulation sandbox dry-run: mock item marked absent in demo fixture."
                : rawNotes;
            const badgeClass =
              displayOutcome === "CONFIRMED_REMOVED"
                ? "text-emerald-300"
                : displayOutcome === "SIMULATED_REMOVAL"
                ? "text-indigo-300"
                : displayOutcome === "UNVERIFIABLE" || displayOutcome === "INCONCLUSIVE"
                ? "text-slate-300"
                : displayOutcome === "VISIBILITY_CHANGED"
                ? "text-amber-300"
                : "text-rose-300";
            return (
              <div
                key={String(v.id ?? index)}
                className="flex items-center justify-between gap-2 text-slate-300"
              >
                <span className="truncate">{displayNotes}</span>
                <span className={`shrink-0 font-mono text-[11px] ${badgeClass}`}>
                  {displayOutcome}
                </span>
              </div>
            );
          })}
        </div>
      )}

      <div className="mt-3 flex flex-wrap items-center justify-end gap-4">
        {onCompareFrameworks && (
          <button
            type="button"
            onClick={onCompareFrameworks}
            className="inline-flex items-center gap-1.5 text-xs font-medium text-indigo-300 hover:text-indigo-200"
          >
            <GitCompareArrows className="h-3.5 w-3.5" /> Provider Adapter Details
          </button>
        )}
        <button
          type="button"
          onClick={onInspectReport}
          className="inline-flex items-center gap-1.5 text-xs font-medium text-emerald-400 hover:text-emerald-300"
        >
          <ClipboardList className="h-3.5 w-3.5" /> Open Full Verification Report
        </button>
      </div>
    </div>
  );
};
