import React, { useCallback, useEffect, useRef, useState } from "react";
import {
  Activity,
  KeyRound,
  LogOut,
  MessageSquarePlus,
  Send,
  Shield,
  ShieldAlert,
} from "lucide-react";
import { useAuth } from "../context/AuthContext";
import { api } from "../services/api";
import {
  BrowserSessionStatus,
  Campaign,
  CampaignMessage,
  PlatformSlug,
  VaultAccountStatus,
} from "../types/terminator";
import { StatusBadge } from "../components/common/StatusBadge";
import { AgentQuestionBubble } from "../components/chat/AgentQuestionBubble";
import { UserAnswerBubble } from "../components/chat/UserAnswerBubble";
import { SecureEntryCard } from "../components/chat/SecureEntryCard";
import { DiscoveredItemCard } from "../components/chat/DiscoveredItemCard";
import { ChallengeCard } from "../components/chat/ChallengeCard";
import { ApprovalCard } from "../components/chat/ApprovalCard";
import { ProgressUpdateRow } from "../components/chat/ProgressUpdateRow";
import { VerificationResultCard } from "../components/chat/VerificationResultCard";
import { SecureVaultModal } from "../components/chat/SecureVaultModal";
import { LiveChallengeModal } from "../components/chat/LiveChallengeModal";
import { DetailDrawer, DetailTab } from "../components/chat/DetailDrawer";

const SECRET_INPUT_RE = /\b(?:password|passwd|pwd|otp|totp|2fa\s*code)\s*[:=]/i;

function inferPlatformsFromText(text: string): PlatformSlug[] {
  const lower = text.toLowerCase();
  const found: PlatformSlug[] = [];
  if (lower.includes("twitter") || lower.includes("tweet") || /\bx\b/.test(lower)) {
    found.push("twitter");
  }
  if (lower.includes("instagram") || /\b(?:ig|insta)\b/.test(lower)) {
    found.push("instagram");
  }
  if (lower.includes("facebook") || /\bfb\b/.test(lower)) {
    found.push("facebook");
  }
  if (lower.includes("reddit") || lower.includes("subreddit")) {
    found.push("reddit");
  }
  return found;
}

interface CampaignConversationPageProps {
  framework: string;
}

export const CampaignConversationPage: React.FC<CampaignConversationPageProps> = ({
  framework,
}) => {
  const { session, user, signOut } = useAuth();
  const token = session?.access_token ?? "local-dev-token";

  const [campaigns, setCampaigns] = useState<Campaign[]>([]);
  const [activeCampaignId, setActiveCampaignId] = useState<string>("");
  const [messages, setMessages] = useState<CampaignMessage[]>([]);
  const [vaultStatuses, setVaultStatuses] = useState<VaultAccountStatus[]>([]);
  const [sessionStatuses, setSessionStatuses] = useState<BrowserSessionStatus[]>([]);
  const [composerText, setComposerText] = useState("");
  const [sending, setSending] = useState(false);
  const [isSimulation, setIsSimulation] = useState(true);
  const [livePlatforms, setLivePlatforms] = useState<PlatformSlug[]>([]);
  const [errorBanner, setErrorBanner] = useState<string | null>(null);

  // Isolated modals & detail drawer
  const [vaultModalPlatform, setVaultModalPlatform] = useState<PlatformSlug | null>(null);
  const [challengeModal, setChallengeModal] = useState<{
    platform: PlatformSlug;
    reason: string;
    url?: string;
  } | null>(null);
  const [drawerTab, setDrawerTab] = useState<DetailTab | null>(null);

  const bottomRef = useRef<HTMLDivElement | null>(null);

  const mergeMessages = useCallback((incoming: CampaignMessage[]) => {
    setMessages((prev) => {
      const byId = new Map(prev.map((m) => [m.id, m]));
      for (const item of incoming) {
        byId.set(item.id, item);
      }
      return Array.from(byId.values()).sort((a, b) =>
        a.created_at.localeCompare(b.created_at)
      );
    });
  }, []);

  const refreshVaultState = useCallback(async () => {
    try {
      const [vaults, sessions] = await Promise.all([
        api.listVaultLogins(token),
        api.listSessions(token),
      ]);
      setVaultStatuses(vaults);
      setSessionStatuses(sessions);
    } catch {
      // Backend may be starting up
    }
  }, [token]);

  const refreshSidebar = useCallback(async () => {
    try {
      const [list, vaults, sessions] = await Promise.all([
        api.listCampaigns(token),
        api.listVaultLogins(token),
        api.listSessions(token),
      ]);
      setCampaigns(list);
      setVaultStatuses(vaults);
      setSessionStatuses(sessions);
      if (list.length > 0 && !activeCampaignId) {
        setActiveCampaignId(list[0].id);
      }
    } catch {
      // Backend may be starting up
    }
  }, [token, activeCampaignId]);

  useEffect(() => {
    void refreshSidebar();
  }, [refreshSidebar]);

  useEffect(() => {
    if (!activeCampaignId) {
      setMessages([]);
      return;
    }
    let cancelled = false;
    api
      .listMessages(token, activeCampaignId)
      .then((loaded) => {
        if (!cancelled) setMessages(loaded);
      })
      .catch(() => {});

    const unsubscribe = api.subscribeCampaignEvents(token, activeCampaignId, (msg) => {
      if (!cancelled) {
        mergeMessages([msg]);
        if (
          msg.message_type === "progress_update" &&
          msg.payload?.stage === "vault" &&
          msg.payload?.status === "completed"
        ) {
          void refreshVaultState();
        }
      }
    });

    return () => {
      cancelled = true;
      unsubscribe();
    };
  }, [token, activeCampaignId, mergeMessages, refreshVaultState]);

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages.length]);

  const syncCampaignMode = async (nextSim: boolean, nextLivePlatforms: PlatformSlug[]) => {
    if (!activeCampaignId) return;
    try {
      const updated = await api.updateCampaignMode(token, activeCampaignId, {
        is_simulation: nextSim,
        live_platforms: nextSim ? [] : nextLivePlatforms,
      });
      setCampaigns((prev) => prev.map((c) => (c.id === updated.id ? updated : c)));
    } catch {
      // Backend will also receive mode on next message submission
    }
  };

  const handleNewCampaign = async () => {
    setErrorBanner(null);
    const chosenLive = isSimulation ? [] : livePlatforms;
    try {
      const created = await api.createThread(token, {
        title: `Privacy Cleanup (${!isSimulation && chosenLive.length > 0 ? "Live Session" : "Simulation"})`,
        target_platforms: chosenLive.length > 0 ? chosenLive : ["twitter"],
        is_simulation: isSimulation,
        live_platforms: chosenLive,
      });
      setCampaigns((prev) => [created, ...prev]);
      setActiveCampaignId(created.id);
    } catch (err) {
      setErrorBanner(err instanceof Error ? err.message : "Unable to start thread");
    }
  };

  const toggleLivePlatform = (slug: PlatformSlug) => {
    const next = livePlatforms.includes(slug)
      ? livePlatforms.filter((p) => p !== slug)
      : [...livePlatforms, slug];
    setLivePlatforms(next);
    void syncCampaignMode(isSimulation, next);
  };

  const sendMessageText = async (rawText: string) => {
    const trimmed = rawText.trim();
    if (!trimmed || sending) return;

    if (SECRET_INPUT_RE.test(trimmed)) {
      setErrorBanner(
        "Never type passwords or OTP codes into chat. Use Encrypted Vault or a Live Challenge card instead."
      );
      return;
    }

    setSending(true);
    setErrorBanner(null);
    try {
      const chosenLive = isSimulation ? [] : livePlatforms;
      const inferredPlatforms = inferPlatformsFromText(trimmed);
      const threadPlatforms =
        inferredPlatforms.length > 0
          ? inferredPlatforms
          : chosenLive.length > 0
            ? chosenLive
            : (["twitter"] as PlatformSlug[]);
      let targetId = activeCampaignId;
      if (!targetId) {
        const created = await api.createThread(token, {
          title: trimmed.slice(0, 48),
          target_platforms: threadPlatforms,
          is_simulation: isSimulation,
          live_platforms: chosenLive,
        });
        setCampaigns((prev) => [created, ...prev]);
        setActiveCampaignId(created.id);
        targetId = created.id;
      }

      const returned = await api.postMessage(token, targetId, {
        text: trimmed,
        is_simulation: isSimulation,
        live_platforms: chosenLive,
      });
      mergeMessages(returned);
      setComposerText("");
      await refreshSidebar();
    } catch (err) {
      setErrorBanner(err instanceof Error ? err.message : "Failed to send message");
    } finally {
      setSending(false);
    }
  };

  const handleApproveCard = async (confirmToken: string, footprintIds: string[]) => {
    if (!activeCampaignId) return;
    const res = await api.approveCard(token, {
      campaign_id: activeCampaignId,
      confirm_token: confirmToken,
      footprint_ids: footprintIds,
    });
    if (res.result_message) {
      mergeMessages([res.result_message]);
    }
    if (res.job_id) {
      const deadline = Date.now() + 90_000;
      while (Date.now() < deadline) {
        try {
          const job = await api.getExecutionJob(token, res.job_id);
          if (job.status === "completed" || job.status === "paused" || job.status === "failed") {
            if (job.result_summary?.result_message) {
              mergeMessages([job.result_summary.result_message]);
            }
            if (job.status === "failed" && job.last_error) {
              setErrorBanner(`Execution job failed: ${job.last_error}`);
            }
            break;
          }
        } catch {
          break;
        }
        await new Promise((resolve) => window.setTimeout(resolve, 1000));
      }
    }
    const latest = await api.listMessages(token, activeCampaignId);
    setMessages(latest);
    await refreshSidebar();
  };

  const activeCampaign = campaigns.find((c) => c.id === activeCampaignId);
  const storedCampaignRunMode =
    activeCampaign?.summary_stats &&
    (activeCampaign.summary_stats.run_mode === "live" ||
      activeCampaign.summary_stats.run_mode === "simulated")
      ? (activeCampaign.summary_stats.run_mode as "live" | "simulated")
      : null;
  const latestRunModeMsg = [...messages]
    .reverse()
    .find(
      (m) =>
        m.payload &&
        (m.payload.execution_mode === "live" ||
          m.payload.execution_mode === "simulated" ||
          m.payload.execution_mode === "needs_setup")
    );
  const activeRunNeedsSetup =
    storedCampaignRunMode === null && latestRunModeMsg?.payload.execution_mode === "needs_setup";
  const activeRunIsLive = activeRunNeedsSetup
    ? false
    : storedCampaignRunMode !== null
    ? storedCampaignRunMode === "live"
    : latestRunModeMsg
    ? latestRunModeMsg.payload.execution_mode === "live"
    : !isSimulation && livePlatforms.length > 0;
  const secretWarning = SECRET_INPUT_RE.test(composerText);

  return (
    <div className="flex h-screen overflow-hidden bg-slate-950 text-slate-100">
      {/* Left Thread Rail */}
      <aside className="flex w-72 shrink-0 flex-col border-r border-slate-800 bg-slate-900">
        <div className="flex items-center gap-2.5 border-b border-slate-800 px-5 py-4">
          <Shield className="h-6 w-6 text-emerald-400" />
          <div>
            <div className="text-base font-bold tracking-tight text-white">Terminator</div>
            <div className="text-[11px] text-slate-400">
              {framework === "azure_foundry" ? "Azure AI Foundry" : "Google ADK"}
            </div>
          </div>
        </div>

        <div className="space-y-2 border-b border-slate-800 p-3">
          <button
            type="button"
            onClick={() => void handleNewCampaign()}
            className="flex w-full items-center justify-center gap-2 rounded-lg bg-emerald-600 px-3 py-2 text-xs font-semibold text-white transition hover:bg-emerald-500"
          >
            <MessageSquarePlus className="h-4 w-4" /> New Removal Campaign
          </button>
          <label className="flex cursor-pointer items-center justify-between rounded-lg border border-slate-800 bg-slate-950 px-3 py-1.5 text-[11px] text-slate-300">
            <span>Simulation Sandbox Mode</span>
            <input
              type="checkbox"
              checked={isSimulation}
              onChange={(e) => {
                const checked = e.target.checked;
                setIsSimulation(checked);
                const nextLive = checked ? [] : livePlatforms;
                if (checked) setLivePlatforms([]);
                void syncCampaignMode(checked, nextLive);
              }}
              className="rounded border-slate-700 bg-slate-900 text-emerald-500"
            />
          </label>
          {!isSimulation && (
            <div className="rounded-lg border border-amber-500/30 bg-amber-950/20 p-2 text-[10px] text-amber-200">
              <div className="mb-1 font-semibold">Live Mode Opt-In (per platform)</div>
              <div className="grid grid-cols-2 gap-1">
                {(["twitter", "instagram", "facebook", "reddit"] as PlatformSlug[]).map((slug) => (
                  <label key={slug} className="flex cursor-pointer items-center gap-1.5">
                    <input
                      type="checkbox"
                      checked={livePlatforms.includes(slug)}
                      onChange={() => toggleLivePlatform(slug)}
                      className="rounded border-slate-700 bg-slate-900 text-amber-500"
                    />
                    <span className="capitalize">{slug}</span>
                  </label>
                ))}
              </div>
            </div>
          )}
        </div>

        <div className="flex-1 space-y-1 overflow-y-auto p-3">
          <div className="px-2 pb-1 text-[10px] font-semibold uppercase tracking-wider text-slate-500">
            Campaign Threads
          </div>
          {campaigns.length === 0 ? (
            <p className="px-2 py-4 text-xs text-slate-500">
              No campaigns yet. Start a thread or type what you want scanned.
            </p>
          ) : (
            campaigns.map((camp) => (
              <button
                key={camp.id}
                type="button"
                onClick={() => setActiveCampaignId(camp.id)}
                className={`w-full rounded-lg border px-3 py-2.5 text-left transition ${
                  camp.id === activeCampaignId
                    ? "border-emerald-500/50 bg-emerald-500/10 text-white"
                    : "border-transparent text-slate-300 hover:bg-slate-800/70"
                }`}
              >
                <div className="truncate text-xs font-medium">{camp.title}</div>
                <div className="mt-1 flex items-center justify-between text-[11px] text-slate-400">
                  <span>{camp.target_platforms.join(", ")}</span>
                  <StatusBadge status={camp.status} />
                </div>
              </button>
            ))
          )}
        </div>

        <div className="space-y-2 border-t border-slate-800 p-3">
          <button
            type="button"
            onClick={() => setVaultModalPlatform("twitter")}
            className="flex w-full items-center justify-between rounded-lg border border-indigo-500/30 bg-indigo-500/10 px-3 py-2 text-xs font-medium text-indigo-200 transition hover:bg-indigo-500/20"
          >
            <span className="flex items-center gap-2">
              <KeyRound className="h-3.5 w-3.5 text-indigo-400" />
              Platform Session Vault
            </span>
            <span className="rounded bg-indigo-500/30 px-1.5 py-0.5 text-[10px]">
              {vaultStatuses.filter((v) => v.status === "active").length} active
            </span>
          </button>

          <div className="flex items-center justify-between px-1 pt-1">
            <span className="truncate text-[11px] text-slate-400">
              {user?.email ?? "local-sandbox"}
            </span>
            {user && (
              <button
                type="button"
                onClick={() => void signOut()}
                className="inline-flex items-center gap-1 text-[11px] text-slate-400 hover:text-white"
              >
                <LogOut className="h-3 w-3" /> Sign Out
              </button>
            )}
          </div>
        </div>
      </aside>

      {/* Main Conversational Canvas */}
      <main className="flex min-w-0 flex-1 flex-col">
        <header className="flex items-center justify-between border-b border-slate-800 bg-slate-900/60 px-6 py-3.5">
          <div>
            <div className="flex items-center gap-2.5">
              <h1 className="text-sm font-semibold text-white">
                {activeCampaign ? activeCampaign.title : "Digital Footprint Assistant"}
              </h1>
              {activeCampaign && <StatusBadge status={activeCampaign.status} />}
              {activeCampaign && (
                <span
                  className={`rounded-full px-2 py-0.5 text-[10px] font-medium ${
                    activeRunNeedsSetup
                      ? "bg-amber-500/20 text-amber-200 ring-1 ring-amber-500/40"
                      : activeRunIsLive
                      ? "bg-amber-500/15 text-amber-300"
                      : "bg-indigo-500/15 text-indigo-300"
                  }`}
                >
                  {activeRunNeedsSetup
                    ? "Setup Required"
                    : activeRunIsLive
                    ? "Live Browser"
                    : "Simulation Sandbox"}
                </span>
              )}
            </div>
            <p className="text-xs text-slate-400">
              Discover personal footprints, review matches, approve removals with one-shot
              consent, and verify results.
            </p>
          </div>
          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={() => setDrawerTab("footprints")}
              className="rounded-lg border border-slate-800 bg-slate-900 px-3 py-1.5 text-xs font-medium text-slate-300 hover:border-slate-700 hover:text-white"
            >
              Footprints
            </button>
            <button
              type="button"
              onClick={() => setDrawerTab("verification")}
              className="rounded-lg border border-slate-800 bg-slate-900 px-3 py-1.5 text-xs font-medium text-slate-300 hover:border-slate-700 hover:text-white"
            >
              Reports
            </button>
            <button
              type="button"
              onClick={() => setDrawerTab("activity")}
              className="inline-flex items-center gap-1.5 rounded-lg border border-indigo-500/30 bg-indigo-500/10 px-3 py-1.5 text-xs font-medium text-indigo-200 hover:border-indigo-400 hover:text-white"
            >
              <Activity className="h-3.5 w-3.5 text-indigo-400" /> Adapter Activity &amp; Logs
            </button>
          </div>
        </header>

        {/* Thread Messages */}
        <div className="flex-1 space-y-4 overflow-y-auto px-6 py-6">
          {messages.length === 0 ? (
            <div className="mx-auto mt-10 max-w-xl rounded-2xl border border-slate-800 bg-slate-900/70 p-6 text-center">
              <Shield className="mx-auto h-8 w-8 text-emerald-400" />
              <h2 className="mt-3 text-base font-semibold text-white">
                Start Your Privacy Removal Conversation
              </h2>
              <p className="mt-1.5 text-xs leading-relaxed text-slate-400">
                Tell the Orchestrator which platforms (@username or profile URLs) to scan.
                Live sessions are imported strictly via Encrypted Session Vault popups (zero passwords),
                and deletions always require an explicit Approval Card click.
              </p>
              <div className="mt-4 flex flex-wrap justify-center gap-2">
                {[
                  "Scan my Twitter (X) handle @demo_user",
                  "How does Terminator delete posts safely?",
                  "Scan Instagram and Reddit footprints",
                ].map((sample) => (
                  <button
                    key={sample}
                    type="button"
                    onClick={() => void sendMessageText(sample)}
                    className="rounded-full border border-slate-700 bg-slate-950 px-3.5 py-1.5 text-xs text-emerald-300 hover:border-emerald-500/60"
                  >
                    {sample}
                  </button>
                ))}
              </div>
            </div>
          ) : (
            messages.map((msg) => {
              switch (msg.message_type) {
                case "agent_question":
                  return (
                    <AgentQuestionBubble
                      key={msg.id}
                      payload={msg.payload}
                      disabled={sending}
                      onQuickReply={(txt) => void sendMessageText(txt)}
                    />
                  );
                case "user_answer":
                  return <UserAnswerBubble key={msg.id} payload={msg.payload} />;
                case "secure_entry_link":
                  return (
                    <SecureEntryCard
                      key={msg.id}
                      payload={msg.payload}
                      onOpenVaultModal={(plat) => setVaultModalPlatform(plat)}
                      onAcknowledgeSandbox={(ackText) => void sendMessageText(ackText)}
                    />
                  );
                case "discovered_item_card":
                  return (
                    <DiscoveredItemCard
                      key={msg.id}
                      payload={msg.payload}
                      onInspectDetails={() => setDrawerTab("footprints")}
                    />
                  );
                case "challenge_card":
                  return (
                    <ChallengeCard
                      key={msg.id}
                      payload={msg.payload}
                      onOpenChallengeModal={(plat, reason, url) =>
                        setChallengeModal({ platform: plat, reason, url })
                      }
                    />
                  );
                case "approval_card":
                  return (
                    <ApprovalCard
                      key={msg.id}
                      campaignId={msg.campaign_id}
                      payload={msg.payload}
                      onApprove={handleApproveCard}
                    />
                  );
                case "progress_update":
                  return (
                    <ProgressUpdateRow
                      key={msg.id}
                      payload={msg.payload}
                      onOpenActivity={() => setDrawerTab("activity")}
                    />
                  );
                case "result":
                  return (
                    <VerificationResultCard
                      key={msg.id}
                      payload={msg.payload}
                      onInspectReport={() => setDrawerTab("verification")}
                      onCompareFrameworks={() => setDrawerTab("activity")}
                    />
                  );
                default:
                  return null;
              }
            })
          )}
          <div ref={bottomRef} />
        </div>

        {/* Composer */}
        <footer className="border-t border-slate-800 bg-slate-900/70 px-6 py-4">
          {errorBanner && (
            <div className="mb-3 flex items-center justify-between gap-3 rounded-lg border border-red-500/40 bg-red-500/10 px-3 py-2 text-xs text-red-300">
              <span>{errorBanner}</span>
              {errorBanner.toLowerCase().includes("vault") ||
              errorBanner.toLowerCase().includes("password") ? (
                <button
                  type="button"
                  onClick={() => setVaultModalPlatform("twitter")}
                  className="shrink-0 font-semibold underline"
                >
                  Open Secure Vault
                </button>
              ) : (
                <button
                  type="button"
                  onClick={() => setErrorBanner(null)}
                  className="shrink-0 font-semibold underline"
                >
                  Dismiss
                </button>
              )}
            </div>
          )}
          {secretWarning && (
            <div className="mb-3 flex items-center gap-2 rounded-lg border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-xs text-amber-200">
              <ShieldAlert className="h-4 w-4 shrink-0 text-amber-400" />
              <span>
                Detected password or OTP syntax. Never enter credentials in chat — use the{" "}
                <button
                  type="button"
                  onClick={() => setVaultModalPlatform("twitter")}
                  className="font-semibold underline"
                >
                  Encrypted Vault modal
                </button>
                .
              </span>
            </div>
          )}
          <form
            onSubmit={(e) => {
              e.preventDefault();
              void sendMessageText(composerText);
            }}
            className="flex items-center gap-3"
          >
            <input
              type="text"
              value={composerText}
              onChange={(e) => setComposerText(e.target.value)}
              placeholder="Ask any privacy/platform question, or tell Terminator an @username or URL to scan..."
              className="flex-1 rounded-xl border border-slate-800 bg-slate-950 px-4 py-2.5 text-sm text-white placeholder-slate-500 outline-none focus:border-emerald-500"
            />
            <button
              type="submit"
              disabled={!composerText.trim() || sending || secretWarning}
              className="inline-flex items-center gap-2 rounded-xl bg-emerald-600 px-4 py-2.5 text-sm font-semibold text-white transition hover:bg-emerald-500 disabled:cursor-not-allowed disabled:opacity-50"
            >
              <Send className="h-4 w-4" />
              {sending ? "Working..." : "Send"}
            </button>
          </form>
        </footer>
      </main>

      {/* Isolated Modals & Detail Drawer */}
      <SecureVaultModal
        isOpen={vaultModalPlatform !== null}
        initialPlatform={vaultModalPlatform ?? "twitter"}
        campaignId={activeCampaignId || undefined}
        accessToken={token}
        vaultStatuses={vaultStatuses}
        sessionStatuses={sessionStatuses}
        onClose={() => setVaultModalPlatform(null)}
        onUpdated={refreshSidebar}
      />

      <LiveChallengeModal
        isOpen={challengeModal !== null}
        platform={challengeModal?.platform ?? "twitter"}
        reason={challengeModal?.reason ?? ""}
        sanitizedUrl={challengeModal?.url}
        campaignId={activeCampaignId || undefined}
        accessToken={token}
        onClose={() => setChallengeModal(null)}
        onResolved={refreshSidebar}
      />

      <DetailDrawer
        isOpen={drawerTab !== null}
        activeTab={drawerTab ?? "footprints"}
        framework={framework}
        campaignId={activeCampaignId || undefined}
        onTabChange={(tab) => setDrawerTab(tab)}
        onClose={() => setDrawerTab(null)}
      />
    </div>
  );
};
