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

  return (
    <div className="ml-11 flex max-w-2xl items-center justify-between gap-3 rounded-lg border border-slate-800/80 bg-slate-900/50 px-3 py-2 text-xs text-slate-300">
      <div className="flex items-center gap-2">
        <Activity className="h-3.5 w-3.5 text-emerald-400" />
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
