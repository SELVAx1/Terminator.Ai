import React from "react";
import { KeyRound, Lock, ShieldAlert } from "lucide-react";
import { PlatformSlug } from "../../types/terminator";

interface SecureEntryCardProps {
  payload: Record<string, unknown>;
  onOpenVaultModal: (platform: PlatformSlug) => void;
  onAcknowledgeSandbox?: (ackText: string) => void;
}

const PLATFORM_LABELS: Record<string, string> = {
  twitter: "Twitter (X)",
  instagram: "Instagram",
  facebook: "Facebook",
  reddit: "Reddit",
};

export const SecureEntryCard: React.FC<SecureEntryCardProps> = ({
  payload,
  onOpenVaultModal,
  onAcknowledgeSandbox,
}) => {
  const platform = String(payload.platform ?? "twitter") as PlatformSlug;
  const label = PLATFORM_LABELS[platform] ?? platform;
  const action = String(payload.action ?? "import_session");
  const isSandboxNotice = action === "sandbox_demo_notice";
  const isExpired = String(payload.vault_status ?? "") === "expired";

  if (isSandboxNotice) {
    const ackText = String(
      payload.sandbox_ack_text ?? `Use demo account (${platform} sandbox)`
    );
    const noticeMsg = String(
      payload.message ??
        `Simulation Sandbox Mode uses a simulated demo account for ${label}, not your real profile.`
    );
    return (
      <div className="ml-11 max-w-2xl rounded-xl border border-amber-500/40 bg-amber-950/20 p-4">
        <div className="flex items-start gap-3">
          <div className="rounded-lg bg-amber-500/20 p-2 text-amber-300">
            <ShieldAlert className="h-4 w-4" />
          </div>
          <div className="flex-1">
            <div className="flex items-center gap-2">
              <span className="text-sm font-semibold text-white">
                No Active {label} Session Connected
              </span>
              <span className="rounded bg-slate-900 px-2 py-0.5 text-[11px] font-medium text-amber-300">
                Simulation Sandbox
              </span>
            </div>
            <p className="mt-1 text-xs text-slate-300">{noticeMsg}</p>
            <div className="mt-3 flex flex-wrap gap-2">
              <button
                type="button"
                onClick={() => onOpenVaultModal(platform)}
                className="rounded-lg bg-indigo-600 px-3.5 py-1.5 text-xs font-semibold text-white transition hover:bg-indigo-500"
              >
                Connect Real {label} Session
              </button>
              {onAcknowledgeSandbox && (
                <button
                  type="button"
                  onClick={() => onAcknowledgeSandbox(ackText)}
                  className="rounded-lg border border-amber-500/50 bg-slate-900 px-3.5 py-1.5 text-xs font-semibold text-amber-200 transition hover:bg-slate-800"
                >
                  Use Demo Account (Sandbox)
                </button>
              )}
            </div>
          </div>
        </div>
      </div>
    );
  }

  return (
    <div className="ml-11 max-w-2xl rounded-xl border border-indigo-500/40 bg-indigo-950/30 p-4">
      <div className="flex items-start justify-between gap-4">
        <div className="flex items-start gap-3">
          <div className="rounded-lg bg-indigo-500/20 p-2 text-indigo-300">
            <KeyRound className="h-4 w-4" />
          </div>
          <div>
            <div className="flex items-center gap-2">
              <span className="text-sm font-semibold text-white">
                {isExpired
                  ? `Reconnect ${label} Session`
                  : `Connect ${label} in Guided Browser`}
              </span>
              <span className="inline-flex items-center gap-1 rounded bg-slate-900 px-2 py-0.5 text-[11px] font-medium text-indigo-300">
                <Lock className="h-3 w-3" /> Isolated 0700 Session
              </span>
            </div>
            <p className="mt-1 text-xs text-slate-300">
              Complete sign-in directly inside an isolated browser window on this machine. No
              DevTools, no cookie copying, and no social passwords ever enter Terminator.
            </p>
          </div>
        </div>
        <button
          type="button"
          onClick={() => onOpenVaultModal(platform)}
          className="shrink-0 rounded-lg bg-indigo-600 px-3.5 py-2 text-xs font-semibold text-white transition hover:bg-indigo-500"
        >
          Open Guided Login
        </button>
      </div>
    </div>
  );
};
