import {
  BlockedAccountInfo,
  BrowserSessionStatus,
  Campaign,
  CampaignMessage,
  ConnectSessionPoll,
  ConnectSessionStart,
  ExtensionConnectCodeResponse,
  FailedItemInfo,
  Footprint,
  FrameworkComparisonReport,
  HealthResponse,
  IdentityProfile,
  PlatformSlug,
  SessionExportInstructions,
  SocialPlatform,
  VaultAccountStatus,
} from "../types/terminator";

const API_BASE =
  (import.meta.env.VITE_API_BASE_URL as string | undefined) || "http://localhost:8000/api/v1";

async function request<T>(path: string, token?: string, init?: RequestInit): Promise<T> {
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
    ...(token ? { Authorization: `Bearer ${token}` } : {}),
  };
  const res = await fetch(`${API_BASE}${path}`, { ...init, headers });
  if (!res.ok) {
    const body = await res.text();
    throw new Error(body || `Request failed with status ${res.status}`);
  }
  if (res.status === 204) {
    return undefined as T;
  }
  return res.json() as Promise<T>;
}

export const api = {
  health: () => request<HealthResponse>("/health"),
  listPlatforms: () => request<SocialPlatform[]>("/platforms"),
  listProfiles: (token: string) => request<IdentityProfile[]>("/profiles", token),
  createProfile: (
    token: string,
    payload: {
      profile_label: string;
      full_name?: string;
      known_usernames: string[];
      known_profile_urls: string[];
      emails: string[];
      location_hints: string[];
      bio_keywords: string[];
    }
  ) =>
    request<IdentityProfile>("/profiles", token, {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  deleteProfile: (token: string, id: string) =>
    request<void>(`/profiles/${id}`, token, { method: "DELETE" }),

  // Session Vault & Guided Browser Connect (Zero Passwords, Zero DevTools)
  listVaultLogins: (token: string) =>
    request<VaultAccountStatus[]>("/accounts/vault", token, { cache: "no-store" }),
  startConnectSession: (
    token: string,
    platform: PlatformSlug,
    payload: { vault_consent_accepted: boolean; consent_text_version?: string },
    campaignId?: string
  ) => {
    const qs = campaignId ? `?campaign_id=${encodeURIComponent(campaignId)}` : "";
    return request<ConnectSessionStart>(`/accounts/vault/${platform}/connect-session${qs}`, token, {
      method: "POST",
      body: JSON.stringify(payload),
    });
  },
  getConnectSessionStatus: (token: string, platform: PlatformSlug, flowId: string) =>
    request<ConnectSessionPoll>(`/accounts/vault/${platform}/connect-session/${flowId}`, token),
  cancelConnectSession: (token: string, platform: PlatformSlug, flowId: string) =>
    request<{ flow_id: string; platform: string; status: string }>(
      `/accounts/vault/${platform}/connect-session/${flowId}`,
      token,
      { method: "DELETE" }
    ),
  getExportInstructions: (token: string) =>
    request<SessionExportInstructions[]>("/accounts/vault/export-instructions", token),
  getPlatformExportInstructions: (token: string, platform: PlatformSlug) =>
    request<SessionExportInstructions>(`/accounts/vault/export-instructions/${platform}`, token),
  createExtensionConnectCode: (
    token: string,
    platform: PlatformSlug,
    payload: { vault_consent_accepted: boolean; consent_text_version?: string },
    campaignId?: string
  ) => {
    const qs = campaignId ? `?campaign_id=${encodeURIComponent(campaignId)}` : "";
    return request<ExtensionConnectCodeResponse>(
      `/accounts/vault/${platform}/connect-code${qs}`,
      token,
      {
        method: "POST",
        body: JSON.stringify(payload),
      }
    );
  },
  importSession: (
    token: string,
    platform: PlatformSlug,
    payload: {
      storage_state: Record<string, unknown>;
      vault_consent_accepted: boolean;
      consent_text_version?: string;
    },
    campaignId?: string
  ) => {
    const qs = campaignId ? `?campaign_id=${encodeURIComponent(campaignId)}` : "";
    return request<VaultAccountStatus>(`/accounts/vault/${platform}/import-session${qs}`, token, {
      method: "POST",
      body: JSON.stringify(payload),
    });
  },
  deleteVaultLogin: (token: string, platform: PlatformSlug) =>
    request<{ status: string; platform: string; profile_destroyed: boolean }>(
      `/accounts/vault/${platform}`,
      token,
      { method: "DELETE" }
    ),
  listSessions: (token: string) =>
    request<BrowserSessionStatus[]>("/sessions", token, { cache: "no-store" }),
  resolveChallenge: (
    token: string,
    platform: PlatformSlug,
    payload: { code?: string; challenge_completed?: boolean },
    campaignId?: string
  ) => {
    const qs = campaignId ? `?campaign_id=${encodeURIComponent(campaignId)}` : "";
    return request<{ platform: string; outcome: string; reason?: string }>(
      `/sessions/${platform}/challenge${qs}`,
      token,
      { method: "POST", body: JSON.stringify(payload) }
    );
  },

  // Conversational Threads, SSE Events & Approval Cards
  createThread: (
    token: string,
    payload: {
      title?: string;
      target_platforms?: PlatformSlug[];
      initial_message?: string;
      is_simulation?: boolean;
      live_platforms?: PlatformSlug[];
    }
  ) =>
    request<Campaign>("/campaigns/threads", token, {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  listMessages: (token: string, campaignId: string) =>
    request<CampaignMessage[]>(`/campaigns/${campaignId}/messages`, token),
  postMessage: (
    token: string,
    campaignId: string,
    payload: {
      text: string;
      client_message_id?: string;
      is_simulation?: boolean;
      live_platforms?: PlatformSlug[];
    }
  ) =>
    request<CampaignMessage[]>(`/campaigns/${campaignId}/messages`, token, {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  updateCampaignMode: (
    token: string,
    campaignId: string,
    payload: { is_simulation: boolean; live_platforms: PlatformSlug[] }
  ) =>
    request<Campaign>(`/campaigns/${campaignId}/mode`, token, {
      method: "PATCH",
      body: JSON.stringify(payload),
    }),
  approveCard: (
    token: string,
    payload: {
      campaign_id: string;
      confirm_token: string;
      footprint_ids: string[];
      consent_text_version?: string;
    }
  ) =>
    request<{
      job_id: string;
      status: string;
      consent_id: string;
      total_items: number;
      result_message?: CampaignMessage | null;
    }>("/consents/approve-card", token, {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  getExecutionJob: (token: string, jobId: string) =>
    request<{
      id: string;
      status: string;
      total_items: number;
      processed_items: number;
      attempt_count: number;
      last_error?: string | null;
      pause_reason?: string | null;
      result_summary?: {
        executed_count?: number;
        aborted?: boolean;
        result_message?: CampaignMessage | null;
      } | null;
    }>(`/consents/jobs/${jobId}`, token),
  subscribeCampaignEvents: (
    token: string,
    campaignId: string,
    onMessage: (msg: CampaignMessage) => void,
    onError?: () => void
  ): (() => void) => {
    const controller = new AbortController();
    let lastEventId = 0;
    let attempt = 0;
    const maxRetries = 5;
    const eventTypes = new Set<string>([
      "agent_question",
      "user_answer",
      "secure_entry_link",
      "discovered_item_card",
      "challenge_card",
      "approval_card",
      "progress_update",
      "result",
    ]);

    const sleep = (ms: number) =>
      new Promise<void>((resolve) => {
        const timer = window.setTimeout(resolve, ms);
        controller.signal.addEventListener(
          "abort",
          () => {
            window.clearTimeout(timer);
            resolve();
          },
          { once: true }
        );
      });

    void (async () => {
      while (!controller.signal.aborted) {
        try {
          const qs = lastEventId > 0 ? `?since_id=${lastEventId}` : "";
          const url = `${API_BASE}/campaigns/${campaignId}/events${qs}`;
          const headers: Record<string, string> = {
            Authorization: `Bearer ${token}`,
            Accept: "text/event-stream",
          };
          if (lastEventId > 0) {
            headers["Last-Event-ID"] = String(lastEventId);
          }
          const res = await fetch(url, {
            headers,
            signal: controller.signal,
          });
          if (!res.ok || !res.body) {
            throw new Error(`SSE HTTP ${res.status}`);
          }
          attempt = 0;
          const reader = res.body.getReader();
          const decoder = new TextDecoder();
          let buffer = "";
          while (true) {
            const { done, value } = await reader.read();
            if (done) break;
            buffer += decoder.decode(value, { stream: true });
            let sepIdx: number;
            while ((sepIdx = buffer.indexOf("\n\n")) !== -1) {
              const rawBlock = buffer.slice(0, sepIdx);
              buffer = buffer.slice(sepIdx + 2);
              let eventName = "";
              let dataText = "";
              let blockId = "";
              for (const line of rawBlock.split("\n")) {
                if (line.startsWith("id:")) blockId = line.slice(3).trim();
                else if (line.startsWith("event:")) eventName = line.slice(6).trim();
                else if (line.startsWith("data:")) dataText += line.slice(5).trim();
              }
              if (blockId && /^\d+$/.test(blockId)) {
                lastEventId = Math.max(lastEventId, Number(blockId));
              }
              if (eventTypes.has(eventName) && dataText) {
                try {
                  onMessage(JSON.parse(dataText) as CampaignMessage);
                } catch {
                  // Ignore malformed SSE payload
                }
              }
            }
          }
        } catch {
          if (controller.signal.aborted) break;
          onError?.();
        }
        if (controller.signal.aborted) break;
        attempt += 1;
        if (attempt > maxRetries) break;
        const delayMs = Math.min(15000, 1000 * 2 ** (attempt - 1));
        await sleep(delayMs);
      }
    })();

    return () => {
      controller.abort();
    };
  },

  // Campaigns, Consents, Reports & Footprints
  listCampaigns: (token: string) => request<Campaign[]>("/campaigns", token),
  createCampaign: (
    token: string,
    payload: {
      title: string;
      target_platforms: PlatformSlug[];
      is_simulation?: boolean;
      live_platforms?: PlatformSlug[];
    }
  ) =>
    request<Campaign>("/campaigns", token, {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  runCampaign: (token: string, campaignId: string) =>
    request<{ framework: string; status: string; summary: string }>(
      `/campaigns/${campaignId}/run`,
      token,
      { method: "POST" }
    ),
  grantContentConsent: (token: string, campaignId: string, footprintIds: string[]) =>
    request<{ id: string }>("/consents", token, {
      method: "POST",
      body: JSON.stringify({
        campaign_id: campaignId,
        action_type: "content_removal",
        footprint_ids: footprintIds,
      }),
    }),
  getCampaignReport: (token: string, campaignId: string) =>
    request<{
      campaign: Campaign;
      execution_mode?: "live" | "simulated";
      counts: Record<string, number>;
      blocked_accounts?: BlockedAccountInfo[];
      failed_items?: FailedItemInfo[];
      footprints: Footprint[];
      deletion_requests: Array<{
        id: string;
        operation_type: string;
        execution_mode: string;
        status: string;
      }>;
      verifications: Array<{
        id: string;
        outcome: string;
        check_method: string;
        http_status?: number;
        notes: string;
        checked_at: string;
      }>;
      agent_tasks: Array<{
        id: string;
        agent_name: string;
        framework: string;
        model_name: string;
        status: string;
        latency_ms: number;
        tool_calls_summary: Array<Record<string, unknown>>;
      }>;
    }>(`/campaigns/${campaignId}/report`, token),
  listAuditLogs: (token: string) =>
    request<
      Array<{
        id: string;
        actor_type: string;
        action: string;
        decision: string;
        reason: string;
        created_at: string;
      }>
    >("/campaigns/audit/logs", token),
  listFootprints: (token: string, campaignId?: string) =>
    request<Footprint[]>(
      campaignId ? `/footprints?campaign_id=${encodeURIComponent(campaignId)}` : "/footprints",
      token
    ),
  compareFrameworks: (token: string, campaignId?: string) =>
    request<FrameworkComparisonReport>(
      campaignId
        ? `/campaigns/frameworks/compare?campaign_id=${encodeURIComponent(campaignId)}`
        : "/campaigns/frameworks/compare",
      token
    ),
};
