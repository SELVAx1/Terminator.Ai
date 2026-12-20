import React, { useState } from "react";
import {
  AlertTriangle,
  Check,
  CheckCircle2,
  Copy,
  ExternalLink,
  KeyRound,
  Loader2,
  Lock,
  Puzzle,
  Trash2,
  Upload,
  X,
  XCircle,
} from "lucide-react";
import { api } from "../../services/api";
import {
  BrowserSessionStatus,
  ConnectSessionPoll,
  ExtensionConnectCodeResponse,
  PlatformSlug,
  SessionExportInstructions,
  VaultAccountStatus,
} from "../../types/terminator";

interface SecureVaultModalProps {
  isOpen: boolean;
  initialPlatform: PlatformSlug;
  campaignId?: string;
  accessToken: string;
  vaultStatuses: VaultAccountStatus[];
  sessionStatuses?: BrowserSessionStatus[];
  onClose: () => void;
  onUpdated: () => Promise<void>;
}

const PLATFORMS: { slug: PlatformSlug; label: string }[] = [
  { slug: "twitter", label: "Twitter (X)" },
  { slug: "instagram", label: "Instagram" },
  { slug: "facebook", label: "Facebook" },
  { slug: "reddit", label: "Reddit" },
];

export const SecureVaultModal: React.FC<SecureVaultModalProps> = ({
  isOpen,
  initialPlatform,
  campaignId,
  accessToken,
  vaultStatuses,
  sessionStatuses = [],
  onClose,
  onUpdated,
}) => {
  const [platform, setPlatform] = useState<PlatformSlug>(initialPlatform);
  const [consentAccepted, setConsentAccepted] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  // Primary: Chrome extension single-use connect code state
  const [extCode, setExtCode] = useState<ExtensionConnectCodeResponse | null>(null);
  const [copiedCode, setCopiedCode] = useState(false);
  const extBaselineVerifiedRef = React.useRef<string | null>(null);

  // Third option: Guided browser login state (needs a local visible browser)
  const [activeFlow, setActiveFlow] = useState<ConnectSessionPoll | null>(null);

  // Secondary: Advanced fallback import state
  const [showAdvancedFallback, setShowAdvancedFallback] = useState(false);
  const [showGuidedLogin, setShowGuidedLogin] = useState(false);
  const [interactiveBrowserAvailable, setInteractiveBrowserAvailable] = useState(true);

  React.useEffect(() => {
    if (!isOpen) return;
    let active = true;
    api
      .health()
      .then((h) => {
        if (!active) return;
        const available = h.interactive_browser_available !== false;
        setInteractiveBrowserAvailable(available);
        if (!available) {
          setShowAdvancedFallback(true);
        }
      })
      .catch(() => {
        // Keep current UI state on transient health check error; backend 501 remains backstop.
      });
    return () => {
      active = false;
    };
  }, [isOpen]);
  const [storageStateJson, setStorageStateJson] = useState("");
  const [instructions, setInstructions] = useState<SessionExportInstructions | null>(null);

  React.useEffect(() => {
    setPlatform(initialPlatform);
    setError(null);
    setExtCode(null);
    setCopiedCode(false);
  }, [initialPlatform, isOpen]);

  // Fetch export instructions only when advanced fallback drawer is opened
  React.useEffect(() => {
    if (!isOpen || !showAdvancedFallback) return;
    let cancelled = false;
    api
      .getPlatformExportInstructions(accessToken, platform)
      .then((res) => {
        if (!cancelled) setInstructions(res);
      })
      .catch(() => {
        if (!cancelled) setInstructions(null);
      });
    return () => {
      cancelled = true;
    };
  }, [accessToken, platform, isOpen, showAdvancedFallback]);

  // Poll connect-session every 2 seconds while flow is awaiting_login or challenge_detected
  React.useEffect(() => {
    if (!isOpen || !activeFlow) return;
    if (activeFlow.status !== "awaiting_login" && activeFlow.status !== "challenge_detected") {
      return;
    }

    const flowId = activeFlow.flow_id;
    const flowPlatform = activeFlow.platform;
    let stopped = false;

    const timer = window.setInterval(async () => {
      if (stopped) return;
      try {
        const poll = await api.getConnectSessionStatus(accessToken, flowPlatform, flowId);
        if (stopped) return;
        setActiveFlow(poll);
        if (poll.status === "completed") {
          setConsentAccepted(false);
          await onUpdated();
        }
      } catch (err) {
        if (!stopped) {
          setError(err instanceof Error ? err.message : "Failed to poll login session");
        }
      }
    }, 2000);

    return () => {
      stopped = true;
      window.clearInterval(timer);
    };
  }, [accessToken, activeFlow, isOpen, onUpdated]);

  // Poll vault state every 2 seconds while waiting for the browser extension to redeem a code
  React.useEffect(() => {
    if (!isOpen || !extCode || extCode.platform !== platform) return;
    const expiryMs = new Date(extCode.expires_at).getTime();
    const targetPlatform = extCode.platform;
    let stopped = false;

    const timer = window.setInterval(async () => {
      if (stopped) return;
      if (Number.isFinite(expiryMs) && Date.now() >= expiryMs) {
        stopped = true;
        window.clearInterval(timer);
        return;
      }
      try {
        const freshVaults = await api.listVaultLogins(accessToken);
        if (stopped) return;
        const match = freshVaults.find((v) => v.platform_slug === targetPlatform);
        const baseline = extBaselineVerifiedRef.current;
        const imported =
          match &&
          match.status === "active" &&
          match.connection_state !== "expired" &&
          match.connection_state !== "corrupt_ciphertext" &&
          (baseline === null || (match.last_verified_at && match.last_verified_at !== baseline));
        if (imported) {
          stopped = true;
          window.clearInterval(timer);
          setExtCode(null);
          setCopiedCode(false);
          setConsentAccepted(false);
          await onUpdated();
        }
      } catch {
        // Ignore transient poll errors while awaiting external extension POST
      }
    }, 2000);

    return () => {
      stopped = true;
      window.clearInterval(timer);
    };
  }, [accessToken, extCode, isOpen, onUpdated, platform]);

  if (!isOpen) return null;

  const vaultMap = new Map(vaultStatuses.map((v) => [v.platform_slug, v]));
  const sessionMap = new Map(
    sessionStatuses
      .filter((s) => Boolean(s.platform_slug))
      .map((s) => [s.platform_slug as PlatformSlug, s])
  );
  const selectedVault = vaultMap.get(platform);
  const selectedSession = sessionMap.get(platform);
  const selectedLabel = PLATFORMS.find((p) => p.slug === platform)?.label ?? platform;
  const isBlocked =
    selectedSession?.session_status === "blocked" &&
    selectedSession.cooldown_until &&
    new Date(selectedSession.cooldown_until).getTime() > Date.now();

  const handleGenerateExtensionCode = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!consentAccepted) return;
    setSubmitting(true);
    setError(null);
    setCopiedCode(false);
    try {
      extBaselineVerifiedRef.current = selectedVault?.last_verified_at ?? null;
      const issued = await api.createExtensionConnectCode(
        accessToken,
        platform,
        { vault_consent_accepted: true },
        campaignId
      );
      setExtCode(issued);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to generate connect code");
    } finally {
      setSubmitting(false);
    }
  };

  const handleCopyCode = async () => {
    if (!extCode) return;
    try {
      await navigator.clipboard.writeText(extCode.code);
      setCopiedCode(true);
      window.setTimeout(() => setCopiedCode(false), 2000);
    } catch {
      setCopiedCode(false);
    }
  };

  const handleStartGuidedConnect = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!consentAccepted) return;
    setSubmitting(true);
    setError(null);
    try {
      const started = await api.startConnectSession(
        accessToken,
        platform,
        { vault_consent_accepted: true },
        campaignId
      );
      setActiveFlow({
        ...started,
        detail:
          started.detail ||
          `Browser window opened for ${selectedLabel}. Sign in to finish connecting.`,
      });
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to open login window");
    } finally {
      setSubmitting(false);
    }
  };

  const handleCancelFlow = async () => {
    if (!activeFlow) return;
    setSubmitting(true);
    try {
      await api.cancelConnectSession(accessToken, activeFlow.platform, activeFlow.flow_id);
      setActiveFlow(null);
      await onUpdated();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to cancel login window");
    } finally {
      setSubmitting(false);
    }
  };

  const handleCloseModal = () => {
    if (
      activeFlow &&
      (activeFlow.status === "awaiting_login" || activeFlow.status === "challenge_detected")
    ) {
      void api.cancelConnectSession(accessToken, activeFlow.platform, activeFlow.flow_id);
      setActiveFlow(null);
    }
    onClose();
  };

  const handleFileUpload = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    if (!file) return;
    const text = await file.text();
    setStorageStateJson(text);
    setError(null);
  };

  const handleFallbackImport = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!consentAccepted || !storageStateJson.trim()) return;
    setSubmitting(true);
    setError(null);
    try {
      let parsed: Record<string, unknown>;
      try {
        parsed = JSON.parse(storageStateJson) as Record<string, unknown>;
      } catch {
        throw new Error("Invalid JSON. Paste or upload a valid Playwright storageState JSON.");
      }
      await api.importSession(
        accessToken,
        platform,
        {
          storage_state: parsed,
          vault_consent_accepted: consentAccepted,
        },
        campaignId
      );
      setStorageStateJson("");
      setConsentAccepted(false);
      await onUpdated();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to verify and import session");
    } finally {
      setSubmitting(false);
    }
  };

  const handleDelete = async (slug: PlatformSlug) => {
    setSubmitting(true);
    setError(null);
    try {
      await api.deleteVaultLogin(accessToken, slug);
      setActiveFlow(null);
      await onUpdated();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to remove connected session");
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/75 p-4">
      <div className="max-h-[90vh] w-full max-w-xl overflow-y-auto rounded-2xl border border-slate-800 bg-slate-900 p-6 shadow-2xl">
        <div className="flex items-center justify-between border-b border-slate-800 pb-4">
          <div className="flex items-center gap-2.5">
            <KeyRound className="h-5 w-5 text-indigo-400" />
            <div>
              <h2 className="text-base font-semibold text-white">
                Platform Session Vault (No Passwords)
              </h2>
              <p className="text-xs text-slate-400">
                Sign in directly in an isolated 0700 browser window. Terminator never sees or
                stores your password.
              </p>
            </div>
          </div>
          <button
            type="button"
            onClick={handleCloseModal}
            className="rounded-lg p-1.5 text-slate-400 hover:bg-slate-800 hover:text-white"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        <div className="mt-4 grid grid-cols-2 gap-2">
          {PLATFORMS.map((p) => {
            const active = vaultMap.get(p.slug);
            const sess = sessionMap.get(p.slug);
            const selected = platform === p.slug;
            const sessBlocked = sess?.session_status === "blocked";
            const isCorrupt =
              active?.connection_state === "corrupt_ciphertext" ||
              active?.error_code === "vault_corrupt_ciphertext";
            const isExpired = active?.connection_state === "expired";
            return (
              <div
                key={p.slug}
                onClick={() => {
                  if (!activeFlow || activeFlow.status === "completed") {
                    setPlatform(p.slug);
                    setActiveFlow(null);
                    setExtCode(null);
                    setCopiedCode(false);
                  }
                }}
                className={`flex cursor-pointer items-center justify-between rounded-lg border px-3 py-2 text-xs transition ${
                  selected
                    ? "border-indigo-500 bg-indigo-500/15 text-white"
                    : "border-slate-800 bg-slate-950 text-slate-300 hover:border-slate-700"
                }`}
              >
                <div>
                  <div className="font-semibold">{p.label}</div>
                  <div
                    className={`text-[11px] ${
                      isCorrupt
                        ? "text-rose-300"
                        : sessBlocked || isExpired
                        ? "text-amber-300"
                        : "text-slate-400"
                    }`}
                  >
                    {isCorrupt
                      ? "Corrupt ciphertext · reconnect required"
                      : sessBlocked
                      ? `Blocked cooldown (${sess?.block_type ?? "platform_block"})`
                      : isExpired
                      ? "Session expired · reconnect required"
                      : active
                      ? `Connected · ${active.status}`
                      : "Not connected"}
                  </div>
                </div>
                {active && (
                  <button
                    type="button"
                    title={`Delete ${p.label} session & destroy 0700 profile`}
                    onClick={(ev) => {
                      ev.stopPropagation();
                      void handleDelete(p.slug);
                    }}
                    className="rounded p-1 text-red-400 hover:bg-red-500/15"
                  >
                    <Trash2 className="h-3.5 w-3.5" />
                  </button>
                )}
              </div>
            );
          })}
        </div>

        {isBlocked && selectedSession && (
          <div className="mt-4 rounded-xl border border-amber-500/40 bg-amber-500/10 p-3 text-xs text-amber-200">
            <div className="flex items-center gap-2 font-semibold">
              <AlertTriangle className="h-4 w-4 text-amber-400" />
              Account in Cooldown Window
            </div>
            <p className="mt-1 text-amber-100/90">
              Reason: <span className="font-mono">{selectedSession.block_type}</span>. No
              automated actions will run until{" "}
              <span className="font-mono">
                {new Date(selectedSession.cooldown_until ?? "").toLocaleString()}
              </span>
              .
            </p>
          </div>
        )}

        {selectedVault &&
          !activeFlow &&
          (selectedVault.connection_state === "corrupt_ciphertext" ||
            selectedVault.error_code === "vault_corrupt_ciphertext") && (
            <div className="mt-4 flex items-center gap-2 rounded-xl border border-rose-500/40 bg-rose-500/10 px-3.5 py-2.5 text-xs text-rose-200">
              <XCircle className="h-4 w-4 shrink-0 text-rose-400" />
              <div>
                <div className="font-semibold">{selectedLabel} session ciphertext is corrupt</div>
                <div className="text-[11px] text-rose-200/85">
                  Delete this vault entry and reconnect (the stored secret could not be decrypted
                  with the current Fernet key).
                </div>
              </div>
            </div>
          )}

        {selectedVault &&
          !activeFlow &&
          selectedVault.connection_state !== "corrupt_ciphertext" &&
          selectedVault.error_code !== "vault_corrupt_ciphertext" && (
          <div className="mt-4 flex items-center justify-between rounded-xl border border-emerald-500/30 bg-emerald-500/10 px-3.5 py-2.5 text-xs text-emerald-200">
            <div className="flex items-center gap-2">
              <CheckCircle2 className="h-4 w-4 text-emerald-400" />
              <div>
                <div className="font-semibold">{selectedLabel} (connected session)</div>
                {selectedVault.session_expires_at && (
                  <div className="text-[11px] text-emerald-200/80">
                    Expires {new Date(selectedVault.session_expires_at).toLocaleString()}
                  </div>
                )}
              </div>
            </div>
          </div>
        )}

        {/* Primary Path: Connect with browser extension */}
        <div className="mt-4 rounded-xl border border-indigo-500/40 bg-indigo-500/5 p-4 text-xs">
          <div className="flex items-center justify-between gap-2">
            <div className="flex items-center gap-2 font-semibold text-white">
              <Puzzle className="h-4 w-4 text-indigo-400" />
              Connect with browser extension
            </div>
            <span className="rounded-full bg-indigo-500/20 px-2 py-0.5 text-[10px] font-semibold text-indigo-200">
              Primary · No CAPTCHA
            </span>
          </div>

          <label className="mt-3 flex cursor-pointer items-start gap-2.5 rounded-lg border border-slate-800 bg-slate-950 p-3 text-xs text-slate-300">
            <input
              type="checkbox"
              checked={consentAccepted}
              onChange={(e) => setConsentAccepted(e.target.checked)}
              className="mt-0.5 rounded border-slate-700 bg-slate-900 text-indigo-500"
            />
            <span>
              I authorize importing and encrypting my authenticated {selectedLabel} session cookies
              from my own browser. No password is ever entered or stored.
            </span>
          </label>

          {extCode && extCode.platform === platform ? (
            <div className="mt-3 space-y-2.5 rounded-lg border border-slate-800 bg-slate-950 p-3">
              <div className="flex items-center justify-between gap-2">
                <code className="select-all font-mono text-sm font-bold tracking-wider text-emerald-300">
                  {extCode.code}
                </code>
                <button
                  type="button"
                  onClick={() => void handleCopyCode()}
                  className="inline-flex shrink-0 items-center gap-1 rounded-lg border border-slate-700 bg-slate-800 px-2.5 py-1.5 text-[11px] font-semibold text-slate-100 hover:bg-slate-700"
                >
                  {copiedCode ? (
                    <>
                      <Check className="h-3.5 w-3.5 text-emerald-400" /> Copied
                    </>
                  ) : (
                    <>
                      <Copy className="h-3.5 w-3.5" /> Copy
                    </>
                  )}
                </button>
              </div>
              <div className="space-y-1 text-[11px] text-slate-300">
                <p>1. Install the Chrome extension once from the extension/ folder.</p>
                <p>2. Click {selectedLabel} in the extension popup and paste this code.</p>
              </div>
              <div className="flex items-center justify-between text-[11px] text-slate-400">
                <span>Single-use · Expires {new Date(extCode.expires_at).toLocaleTimeString()}</span>
                <button
                  type="button"
                  onClick={() => void onUpdated()}
                  className="font-medium text-indigo-300 hover:text-indigo-200"
                >
                  Refresh Status
                </button>
              </div>
            </div>
          ) : (
            <form onSubmit={(e) => void handleGenerateExtensionCode(e)} className="mt-3">
              <div className="flex items-center justify-between gap-2">
                <span className="inline-flex items-center gap-1 text-[11px] text-slate-400">
                  <Lock className="h-3 w-3" /> Fernet-encrypted · 5-min single-use code
                </span>
                <div className="flex gap-2">
                  <button
                    type="button"
                    onClick={handleCloseModal}
                    className="rounded-lg border border-slate-700 px-3 py-1.5 text-xs font-medium text-slate-300 hover:bg-slate-800"
                  >
                    Close
                  </button>
                  <button
                    type="submit"
                    disabled={!consentAccepted || submitting}
                    className="rounded-lg bg-indigo-600 px-3.5 py-1.5 text-xs font-semibold text-white transition hover:bg-indigo-500 disabled:opacity-50"
                  >
                    {submitting ? "Generating..." : `Get ${selectedLabel} Code`}
                  </button>
                </div>
              </div>
            </form>
          )}

          {error && (
            <div className="mt-3 rounded-lg border border-red-500/40 bg-red-500/10 px-3 py-2 text-xs text-red-300">
              {error}
            </div>
          )}
        </div>

        {/* Secondary Fallback: Manual storageState JSON import */}
        <details
          className="mt-4 rounded-xl border border-slate-800 bg-slate-950/60 p-3 text-xs"
          open={showAdvancedFallback}
          onToggle={(e) => setShowAdvancedFallback((e.target as HTMLDetailsElement).open)}
        >
          <summary className="cursor-pointer font-medium text-slate-300 hover:text-white">
            Advanced: import storageState JSON
          </summary>

          {instructions && (
            <div className="mt-3 rounded-lg border border-slate-800 bg-slate-950 p-3">
              <div className="font-semibold text-indigo-300">
                Fallback instructions for {instructions.display_name}
              </div>
              <ol className="mt-1.5 list-decimal space-y-1 pl-4 text-slate-300">
                {instructions.steps.map((step, idx) => (
                  <li key={idx}>{step}</li>
                ))}
              </ol>
              <div className="mt-2 flex flex-wrap gap-1.5 text-[11px] text-slate-400">
                <span>Required cookies:</span>
                {instructions.required_cookies.map((c) => (
                  <code key={c} className="rounded bg-slate-900 px-1.5 py-0.5 text-emerald-300">
                    {c}
                  </code>
                ))}
              </div>
            </div>
          )}

          <form onSubmit={(e) => void handleFallbackImport(e)} className="mt-3 space-y-2.5">
            <div className="flex items-center justify-between">
              <span className="text-[11px] text-slate-400">
                Paste or upload exported storageState JSON (fallback only)
              </span>
              <label className="inline-flex cursor-pointer items-center gap-1 rounded border border-slate-700 px-2 py-1 text-[11px] text-slate-300 hover:bg-slate-800">
                <Upload className="h-3 w-3" /> Upload .json
                <input
                  type="file"
                  accept=".json,application/json"
                  onChange={(e) => void handleFileUpload(e)}
                  className="hidden"
                />
              </label>
            </div>
            <textarea
              rows={3}
              value={storageStateJson}
              onChange={(e) => setStorageStateJson(e.target.value)}
              placeholder='{"cookies": [...], "origins": []}'
              className="w-full rounded-lg border border-slate-800 bg-slate-950 px-3 py-2 font-mono text-xs text-white outline-none focus:border-indigo-500"
            />
            <div className="flex justify-end">
              <button
                type="submit"
                disabled={!consentAccepted || !storageStateJson.trim() || submitting}
                className="rounded-lg border border-slate-700 bg-slate-800 px-3 py-1.5 text-xs font-medium text-slate-200 hover:bg-slate-700 disabled:opacity-50"
              >
                Import Fallback JSON
              </button>
            </div>
          </form>
        </details>

        {/* Third Option: Guided browser login (requires local visible browser) */}
        <details
          className="mt-3 rounded-xl border border-slate-800 bg-slate-950/60 p-3 text-xs"
          open={showGuidedLogin || Boolean(activeFlow)}
          onToggle={(e) => setShowGuidedLogin((e.target as HTMLDetailsElement).open)}
        >
          <summary className="cursor-pointer font-medium text-slate-400 hover:text-slate-200">
            Guided browser login (needs a local visible browser)
          </summary>

          {activeFlow ? (
            <div className="mt-3 rounded-xl border border-indigo-500/40 bg-slate-950 p-4 text-xs">
              <div className="flex items-start justify-between gap-3">
                <div className="flex items-start gap-2.5">
                  {activeFlow.status === "completed" ? (
                    <CheckCircle2 className="mt-0.5 h-4 w-4 shrink-0 text-emerald-400" />
                  ) : activeFlow.status === "failed" || activeFlow.status === "expired" ? (
                    <XCircle className="mt-0.5 h-4 w-4 shrink-0 text-rose-400" />
                  ) : (
                    <Loader2 className="mt-0.5 h-4 w-4 shrink-0 animate-spin text-indigo-400" />
                  )}
                  <div>
                    <div className="font-semibold text-white">
                      {activeFlow.status === "completed"
                        ? activeFlow.account_label ?? `${selectedLabel} connected`
                        : activeFlow.status === "challenge_detected"
                        ? `Verification challenge open for ${selectedLabel}`
                        : activeFlow.status === "expired"
                        ? "Browser login timed out"
                        : activeFlow.status === "failed"
                        ? "Connection failed"
                        : `Browser login window opened for ${selectedLabel}`}
                    </div>
                    <p className="mt-1 text-slate-300">{activeFlow.detail}</p>
                    {activeFlow.status === "completed" && activeFlow.session_expires_at && (
                      <p className="mt-1 text-emerald-300">
                        Session expires:{" "}
                        {new Date(activeFlow.session_expires_at).toLocaleString()}
                      </p>
                    )}
                    {(activeFlow.status === "awaiting_login" ||
                      activeFlow.status === "challenge_detected") && (
                      <p className="mt-1 text-[11px] text-slate-400">
                        Status:{" "}
                        <span className="font-mono text-indigo-300">{activeFlow.status}</span> ·
                        Timeout {new Date(activeFlow.expires_at).toLocaleTimeString()}
                      </p>
                    )}
                  </div>
                </div>
                <a
                  href={activeFlow.login_url}
                  target="_blank"
                  rel="noreferrer"
                  className="inline-flex shrink-0 items-center gap-1 text-[11px] text-slate-400 hover:text-slate-200"
                >
                  {selectedLabel} <ExternalLink className="h-3 w-3" />
                </a>
              </div>

              <div className="mt-3 flex justify-end gap-2">
                {activeFlow.status === "awaiting_login" ||
                activeFlow.status === "challenge_detected" ? (
                  <button
                    type="button"
                    disabled={submitting}
                    onClick={() => void handleCancelFlow()}
                    className="rounded-lg border border-rose-500/40 bg-rose-500/10 px-3.5 py-1.5 font-semibold text-rose-200 hover:bg-rose-500/20 disabled:opacity-50"
                  >
                    Cancel
                  </button>
                ) : (
                  <button
                    type="button"
                    onClick={() => setActiveFlow(null)}
                    className="rounded-lg border border-slate-700 px-3.5 py-1.5 font-medium text-slate-200 hover:bg-slate-800"
                  >
                    Done
                  </button>
                )}
              </div>
            </div>
          ) : !interactiveBrowserAvailable ? (
            <div className="mt-3 rounded-xl border border-amber-500/40 bg-amber-500/10 p-3.5 text-xs text-amber-200">
              Guided browser login is not available on this headless server. Use the browser
              extension above or import a <span className="font-mono">storageState</span> JSON.
            </div>
          ) : (
            <form onSubmit={(e) => void handleStartGuidedConnect(e)} className="mt-3 space-y-2.5">
              <p className="text-[11px] text-slate-400">
                Opens an isolated visible Chrome window on this machine. Requires a local desktop
                display and may encounter platform verification challenges.
              </p>
              <div className="flex justify-end">
                <button
                  type="submit"
                  disabled={!consentAccepted || submitting}
                  className="rounded-lg border border-slate-700 bg-slate-800 px-3.5 py-1.5 text-xs font-medium text-slate-200 hover:bg-slate-700 disabled:opacity-50"
                >
                  {submitting ? "Opening Browser..." : `Open Local Browser for ${selectedLabel}`}
                </button>
              </div>
            </form>
          )}
        </details>
      </div>
    </div>
  );
};
