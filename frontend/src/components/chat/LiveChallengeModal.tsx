import React, { useState } from "react";
import { ShieldAlert, X } from "lucide-react";
import { api } from "../../services/api";
import { PlatformSlug } from "../../types/terminator";

interface LiveChallengeModalProps {
  isOpen: boolean;
  platform: PlatformSlug;
  reason: string;
  sanitizedUrl?: string;
  campaignId?: string;
  accessToken: string;
  onClose: () => void;
  onResolved: () => Promise<void>;
}

export const LiveChallengeModal: React.FC<LiveChallengeModalProps> = ({
  isOpen,
  platform,
  reason,
  sanitizedUrl,
  campaignId,
  accessToken,
  onClose,
  onResolved,
}) => {
  const [code, setCode] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  if (!isOpen) return null;

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setSubmitting(true);
    setError(null);
    try {
      const res = await api.resolveChallenge(
        accessToken,
        platform,
        { code: code.trim() || undefined, challenge_completed: true },
        campaignId
      );
      if (res.outcome === "LOGGED_IN") {
        setCode("");
        await onResolved();
        onClose();
      } else {
        setError(res.reason || `Session returned ${res.outcome}`);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to submit challenge");
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/75 p-4">
      <div className="w-full max-w-md rounded-2xl border border-amber-500/40 bg-slate-900 p-6 shadow-2xl">
        <div className="flex items-center justify-between border-b border-slate-800 pb-4">
          <div className="flex items-center gap-2.5">
            <ShieldAlert className="h-5 w-5 text-amber-400" />
            <div>
              <h2 className="text-base font-semibold text-white">
                Live Browser Session Challenge ({platform})
              </h2>
              <p className="text-xs text-slate-400">Reason: {reason}</p>
            </div>
          </div>
          <button
            type="button"
            onClick={onClose}
            className="rounded-lg p-1.5 text-slate-400 hover:bg-slate-800 hover:text-white"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        <form onSubmit={(e) => void handleSubmit(e)} className="mt-4 space-y-4">
          {sanitizedUrl && (
            <div className="rounded-lg border border-slate-800 bg-slate-950 px-3 py-2 font-mono text-[11px] text-slate-400">
              {sanitizedUrl}
            </div>
          )}

          <div>
            <label className="block text-xs font-medium text-slate-300">
              One-Time Code / Verification Input (optional if completed visually)
            </label>
            <input
              type="text"
              autoComplete="one-time-code"
              value={code}
              onChange={(e) => setCode(e.target.value)}
              placeholder="Enter OTP or leave blank after solving challenge"
              className="mt-1 w-full rounded-lg border border-slate-800 bg-slate-950 px-3 py-2 text-sm text-white outline-none focus:border-amber-500"
            />
          </div>

          <p className="text-[11px] text-slate-400">
            For OTP/2FA codes, enter the code above and it is typed directly into the active
            browser page. For visual CAPTCHA or bot verification (
            <code className="text-slate-300">BROWSER_HEADLESS=false</code> in{" "}
            <code className="text-slate-300">.env</code>), complete the check directly in the
            open Chromium window, leave the box blank, and click Submit below to resume.
          </p>

          {error && (
            <div className="rounded-lg border border-red-500/40 bg-red-500/10 px-3 py-2 text-xs text-red-300">
              {error}
            </div>
          )}

          <div className="flex justify-end gap-2">
            <button
              type="button"
              onClick={onClose}
              className="rounded-lg border border-slate-700 px-3.5 py-2 text-xs font-medium text-slate-300 hover:bg-slate-800"
            >
              Cancel
            </button>
            <button
              type="submit"
              disabled={submitting}
              className="rounded-lg bg-amber-600 px-4 py-2 text-xs font-semibold text-white transition hover:bg-amber-500 disabled:opacity-50"
            >
              {submitting ? "Verifying Session..." : "Submit to Live Session"}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
};
