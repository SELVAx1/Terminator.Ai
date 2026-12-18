import React from "react";
import { LifecycleStatus } from "../../types/terminator";

const STATUS_STYLES: Record<string, string> = {
  DISCOVERED: "bg-sky-500/15 text-sky-300 border-sky-500/30",
  CLASSIFIED: "bg-indigo-500/15 text-indigo-300 border-indigo-500/30",
  PLANNED: "bg-violet-500/15 text-violet-300 border-violet-500/30",
  AUTHORIZED: "bg-cyan-500/15 text-cyan-300 border-cyan-500/30",
  SUBMITTED: "bg-amber-500/15 text-amber-300 border-amber-500/30",
  ACKNOWLEDGED: "bg-amber-500/20 text-amber-200 border-amber-400/40",
  IN_PROGRESS: "bg-blue-500/15 text-blue-300 border-blue-500/30",
  PARTIALLY_COMPLETED: "bg-amber-500/20 text-amber-200 border-amber-500/40",
  VERIFIED: "bg-emerald-500/15 text-emerald-300 border-emerald-500/30",
  NEEDS_USER_ACTION: "bg-orange-500/15 text-orange-300 border-orange-500/30",
  BLOCKED_BY_PLATFORM: "bg-rose-500/20 text-rose-200 border-rose-500/40",
  INCONCLUSIVE: "bg-yellow-500/15 text-yellow-300 border-yellow-500/30",
  REJECTED: "bg-rose-500/15 text-rose-300 border-rose-500/30",
  FAILED: "bg-red-500/15 text-red-300 border-red-500/30",
  EXEMPTED: "bg-slate-500/15 text-slate-300 border-slate-500/30",
  CANCELLED: "bg-slate-600/20 text-slate-400 border-slate-600/40",
};

export const StatusBadge: React.FC<{ status: LifecycleStatus | string }> = ({ status }) => {
  const style = STATUS_STYLES[status] ?? "bg-slate-700/40 text-slate-300 border-slate-600";
  return (
    <span
      className={`inline-flex items-center rounded-full border px-2.5 py-0.5 text-xs font-medium ${style}`}
    >
      {status.replaceAll("_", " ")}
    </span>
  );
};
