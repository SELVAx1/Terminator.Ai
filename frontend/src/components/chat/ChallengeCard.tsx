import React from "react";
import { ShieldAlert } from "lucide-react";
import { PlatformSlug } from "../../types/terminator";

interface ChallengeCardProps {
  payload: Record<string, unknown>;
  onOpenChallengeModal: (platform: PlatformSlug, reason: string, url?: string) => void;
}

export const ChallengeCard: React.FC<ChallengeCardProps> = ({
  payload,
  onOpenChallengeModal,
}) => {
  const platform = String(payload.platform ?? "twitter") as PlatformSlug;
  const reason = String(payload.reason ?? "verification required");
  const sanitizedUrl = payload.sanitized_url ? String(payload.sanitized_url) : undefined;

  return (
    <div className="ml-11 max-w-2xl rounded-xl border border-amber-500/40 bg-amber-950/25 p-4">
      <div className="flex items-start justify-between gap-4">
        <div className="flex items-start gap-3">
          <div className="rounded-lg bg-amber-500/20 p-2 text-amber-300">
            <ShieldAlert className="h-4 w-4" />
          </div>
          <div>
            <h4 className="text-sm font-semibold text-amber-200">
              Platform Challenge Required ({platform})
            </h4>
            <p className="mt-1 text-xs text-slate-300">
              Automation halted cleanly (NEEDS_USER: {reason}). Complete verification
              directly in the isolated browser session — codes are never typed into chat
              or seen by AI models.
            </p>
            {sanitizedUrl && (
              <p className="mt-1 font-mono text-[11px] text-slate-400">
                Checkpoint: {sanitizedUrl}
              </p>
            )}
          </div>
        </div>
        <button
          type="button"
          onClick={() => onOpenChallengeModal(platform, reason, sanitizedUrl)}
          className="shrink-0 rounded-lg bg-amber-600 px-3.5 py-2 text-xs font-semibold text-white transition hover:bg-amber-500"
        >
          Complete in Live Session
        </button>
      </div>
    </div>
  );
};
