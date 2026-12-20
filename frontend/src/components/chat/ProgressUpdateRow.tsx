import React from "react";
import { Activity } from "lucide-react";

interface ProgressUpdateRowProps {
  payload: Record<string, unknown>;
  onOpenActivity?: () => void;
}

export const ProgressUpdateRow: React.FC<ProgressUpdateRowProps> = ({
  payload,
  onOpenActivity,
}) => {
  const stage = String(payload.stage ?? "pipeline");
  const status = String(payload.status ?? "running");
  const message = String(payload.message ?? "");

  const isNeedsSetup = status === "needs_setup";
  const isErrorOrBlocked =
    status === "failed" || status === "blocked_by_platform" || status === "halted";
  const borderClass = isNeedsSetup
    ? "border-amber-500/40 bg-amber-500/10 text-amber-100"
    : isErrorOrBlocked
    ? "border-rose-500/40 bg-rose-500/10 text-rose-100"
    : "border-slate-800/80 bg-slate-900/50 text-slate-300";
  const iconClass = isNeedsSetup
    ? "text-amber-400"
    : isErrorOrBlocked
    ? "text-rose-400"
    : "text-emerald-400";

  return (
    <div
      className={`ml-11 flex max-w-2xl items-center justify-between gap-3 rounded-lg border px-3 py-2 text-xs ${borderClass}`}
    >
      <div className="flex items-center gap-2">
        <Activity className={`h-3.5 w-3.5 ${iconClass}`} />
        <span className="font-mono uppercase text-[11px] text-slate-400">
          [{stage}:{status}]
        </span>
        <span>{message}</span>
      </div>
      {onOpenActivity && (
        <button
          type="button"
          onClick={onOpenActivity}
          className="shrink-0 text-[11px] font-medium text-slate-400 hover:text-slate-200"
        >
          Logs
        </button>
      )}
    </div>
  );
};
