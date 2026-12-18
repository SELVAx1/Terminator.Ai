import React from "react";
import { ExternalLink, FileSearch } from "lucide-react";

interface DiscoveredItemCardProps {
  payload: Record<string, unknown>;
  onInspectDetails: () => void;
}

const BADGE_STYLES: Record<string, string> = {
  confirmed_match: "bg-emerald-500/20 text-emerald-300 border-emerald-500/40",
  requires_user_review: "bg-amber-500/20 text-amber-300 border-amber-500/40",
  excluded: "bg-slate-700/40 text-slate-300 border-slate-600",
};

export const DiscoveredItemCard: React.FC<DiscoveredItemCardProps> = ({
  payload,
  onInspectDetails,
}) => {
  const platform = String(payload.platform ?? "unknown");
  const contentType = String(payload.content_type ?? "post");
  const preview = String(payload.redacted_preview ?? payload.source_url ?? "");
  const sourceUrl = String(payload.source_url ?? "");
  const classification = String(payload.match_classification ?? "possible_match");
  const confidence = Number(payload.confidence_score ?? 0);
  const rawStrategy = payload.removal_strategy ? String(payload.removal_strategy) : "";
  const resolvedMode = String(payload.execution_mode ?? "");
  const isLive =
    resolvedMode === "live" || (resolvedMode === "" && rawStrategy === "browser_session");

  const isConfirmed = classification === "confirmed_match";
  const singleBelowThresholdStatus =
    String(
      payload.status_badge ??
        (classification === "false_positive" ? "excluded" : "requires_user_review")
    ) === "excluded"
      ? "excluded"
      : "requires_user_review";

  return (
    <div className="ml-11 max-w-2xl rounded-xl border border-slate-800 bg-slate-900 p-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <FileSearch className="h-4 w-4 text-emerald-400" />
          <span className="text-xs font-semibold uppercase tracking-wider text-slate-300">
            {platform} · {contentType}
          </span>
        </div>
        <div className="flex items-center gap-2">
          {isConfirmed ? (
            <>
              <span
                className={`rounded-full border px-2 py-0.5 text-[11px] font-medium ${BADGE_STYLES.confirmed_match}`}
              >
                confirmed match ({Math.round(confidence * 100)}%)
              </span>
              {isLive ? (
                <span className="rounded bg-amber-500/20 px-2 py-0.5 text-[11px] font-medium text-amber-300">
                  live · browser session
                </span>
              ) : (
                rawStrategy &&
                rawStrategy !== "exempted" && (
                  <span className="rounded bg-slate-800 px-2 py-0.5 text-[11px] text-slate-300">
                    {rawStrategy.replace(/_/g, " ")}
                  </span>
                )
              )}
            </>
          ) : (
            <span
              className={`rounded-full border px-2 py-0.5 text-[11px] font-medium ${
                BADGE_STYLES[singleBelowThresholdStatus] ?? BADGE_STYLES.requires_user_review
              }`}
            >
              {singleBelowThresholdStatus.replace(/_/g, " ")}
            </span>
          )}
        </div>
      </div>

      <p className="mt-2.5 text-sm text-slate-200">{preview}</p>

      <div className="mt-3 flex flex-wrap items-center justify-between gap-2 border-t border-slate-800 pt-2.5 text-xs">
        <div className="flex flex-wrap items-center gap-1.5">
          {(Array.isArray(payload.pii_categories) ? (payload.pii_categories as string[]) : []).map(
            (cat) => (
              <span
                key={cat}
                className="rounded bg-slate-950 px-2 py-0.5 text-[11px] text-slate-400"
              >
                {cat}
              </span>
            )
          )}
        </div>
        <div className="flex items-center gap-3">
          {sourceUrl && (
            <a
              href={sourceUrl}
              target="_blank"
              rel="noreferrer"
              className="inline-flex items-center gap-1 text-slate-400 hover:text-slate-200"
            >
              Source <ExternalLink className="h-3 w-3" />
            </a>
          )}
          <button
            type="button"
            onClick={onInspectDetails}
            className="font-medium text-emerald-400 hover:text-emerald-300"
          >
            View in Explorer
          </button>
        </div>
      </div>
    </div>
  );
};
