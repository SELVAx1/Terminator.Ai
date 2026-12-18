import React, { useState } from "react";
import { CheckCircle2, ShieldCheck } from "lucide-react";
import { ApprovalItem } from "../../types/terminator";

interface ApprovalCardProps {
  campaignId: string;
  payload: Record<string, unknown>;
  onApprove: (confirmToken: string, footprintIds: string[]) => Promise<void>;
}

export const ApprovalCard: React.FC<ApprovalCardProps> = ({
  campaignId,
  payload,
  onApprove,
}) => {
  const confirmToken = String(payload.confirm_token ?? "");
  const items = Array.isArray(payload.items) ? (payload.items as ApprovalItem[]) : [];
  const [selectedIds, setSelectedIds] = useState<string[]>(
    items.map((item) => item.footprint_id)
  );
  const [submitting, setSubmitting] = useState(false);
  const [approved, setApproved] = useState(String(payload.status ?? "pending") === "approved");
  const [error, setError] = useState<string | null>(null);

  const toggleItem = (id: string) => {
    setSelectedIds((prev) =>
      prev.includes(id) ? prev.filter((item) => item !== id) : [...prev, id]
    );
  };

  const handleConfirm = async () => {
    if (selectedIds.length === 0 || submitting || approved) return;
    setSubmitting(true);
    setError(null);
    try {
      await onApprove(confirmToken, selectedIds);
      setApproved(true);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to submit approval");
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div
      data-campaign-id={campaignId}
      className="ml-11 max-w-2xl rounded-xl border border-emerald-500/40 bg-slate-900 p-4 shadow-lg"
    >
      <div className="flex items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <ShieldCheck className="h-4 w-4 text-emerald-400" />
          <h4 className="text-sm font-semibold text-white">
            Explicit Deletion Consent Required
          </h4>
        </div>
        <span className="rounded bg-slate-800 px-2 py-0.5 font-mono text-[11px] text-slate-400">
          One-shot token
        </span>
      </div>

      <p className="mt-1.5 text-xs text-slate-400">
        Select the confirmed items below to authorize removal. No item is deleted without
        clicking this button; chat text never grants deletion consent.
      </p>

      <div className="mt-3 space-y-2">
        {items.map((item) => {
          const checked = selectedIds.includes(item.footprint_id);
          return (
            <label
              key={item.footprint_id}
              className="flex cursor-pointer items-start gap-3 rounded-lg border border-slate-800 bg-slate-950/70 p-2.5 text-xs transition hover:border-slate-700"
            >
              <input
                type="checkbox"
                checked={checked}
                disabled={approved || submitting}
                onChange={() => toggleItem(item.footprint_id)}
                className="mt-0.5 rounded border-slate-700 bg-slate-900 text-emerald-500"
              />
              <div className="min-w-0 flex-1">
                <div className="flex items-center justify-between gap-2">
                  <span className="font-semibold uppercase text-emerald-400">
                    {item.platform}
                  </span>
                  <span className="text-slate-400">
                    {item.execution_mode === "live" || item.strategy === "browser_session"
                      ? "live · browser session"
                      : item.strategy}
                  </span>
                </div>
                <p className="mt-0.5 truncate text-slate-200">{item.redacted_preview}</p>
              </div>
            </label>
          );
        })}
      </div>

      {error && (
        <div className="mt-3 rounded-lg border border-red-500/40 bg-red-500/10 px-3 py-2 text-xs text-red-300">
          {error}
        </div>
      )}

      <div className="mt-4 flex items-center justify-between">
        <span className="text-xs text-slate-400">
          {selectedIds.length} of {items.length} item(s) selected
        </span>
        {approved ? (
          <span className="inline-flex items-center gap-1.5 text-xs font-semibold text-emerald-400">
            <CheckCircle2 className="h-4 w-4" /> Consent Approved &amp; Executed
          </span>
        ) : (
          <button
            type="button"
            disabled={selectedIds.length === 0 || submitting}
            onClick={() => void handleConfirm()}
            className="rounded-lg bg-emerald-600 px-4 py-2 text-xs font-semibold text-white transition hover:bg-emerald-500 disabled:cursor-not-allowed disabled:opacity-50"
          >
            {submitting
              ? "Executing & Verifying..."
              : `Approve Removal of ${selectedIds.length} Selected Item${
                  selectedIds.length === 1 ? "" : "s"
                }`}
          </button>
        )}
      </div>
    </div>
  );
};
