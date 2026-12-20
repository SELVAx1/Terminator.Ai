const DEFAULT_API_BASE_URL = "http://localhost:8000";

// Exact domain allowlists matching backend/security/vault.py PLATFORM_SESSION_SPECS.
const PLATFORM_CONFIG = {
  twitter: {
    label: "Twitter (X)",
    queryDomains: ["x.com", "twitter.com"],
    allowedDomains: new Set([
      "x.com",
      ".x.com",
      "www.x.com",
      "api.x.com",
      "twitter.com",
      ".twitter.com",
    ]),
  },
  instagram: {
    label: "Instagram",
    queryDomains: ["instagram.com"],
    allowedDomains: new Set(["instagram.com", ".instagram.com", "www.instagram.com"]),
  },
  facebook: {
    label: "Facebook",
    queryDomains: ["facebook.com"],
    allowedDomains: new Set([
      "facebook.com",
      ".facebook.com",
      "www.facebook.com",
      "web.facebook.com",
    ]),
  },
  reddit: {
    label: "Reddit",
    queryDomains: ["reddit.com"],
    allowedDomains: new Set([
      "reddit.com",
      ".reddit.com",
      "www.reddit.com",
      "old.reddit.com",
    ]),
  },
};

function mapSameSite(chromeSameSite) {
  switch (chromeSameSite) {
    case "strict":
      return "Strict";
    case "no_restriction":
      return "None";
    case "lax":
    case "unspecified":
    default:
      return "Lax";
  }
}

function normalizeApiBaseUrl(raw) {
  const trimmed = String(raw || DEFAULT_API_BASE_URL).trim().replace(/\/+$/, "");
  // Allow users to enter either http://localhost:8000 or http://localhost:8000/api/v1
  return trimmed.replace(/\/api\/v1$/i, "");
}

function toPlaywrightCookie(cookie) {
  const expires =
    typeof cookie.expirationDate === "number" && Number.isFinite(cookie.expirationDate)
      ? cookie.expirationDate
      : -1;
  return {
    name: cookie.name,
    value: cookie.value,
    domain: cookie.domain,
    path: cookie.path || "/",
    expires,
    httpOnly: Boolean(cookie.httpOnly),
    secure: Boolean(cookie.secure),
    sameSite: mapSameSite(cookie.sameSite),
  };
}

function setStatus(kind, message) {
  const el = document.getElementById("status");
  el.className = `status ${kind}`;
  el.textContent = message;
}

function setButtonsDisabled(disabled) {
  document.querySelectorAll("button[data-platform]").forEach((btn) => {
    btn.disabled = disabled;
  });
}

async function getApiBaseUrl() {
  const stored = await chrome.storage.sync.get({ apiBaseUrl: DEFAULT_API_BASE_URL });
  return normalizeApiBaseUrl(stored.apiBaseUrl);
}

async function readPlatformCookies(platform) {
  const config = PLATFORM_CONFIG[platform];
  const seen = new Set();
  const cookies = [];

  for (const domain of config.queryDomains) {
    const found = await chrome.cookies.getAll({ domain });
    for (const c of found) {
      const normDomain = String(c.domain || "").trim().toLowerCase();
      if (!config.allowedDomains.has(normDomain)) continue;
      const dedupeKey = `${c.name}\0${normDomain}\0${c.path || "/"}`;
      if (seen.has(dedupeKey)) continue;
      seen.add(dedupeKey);
      cookies.push(toPlaywrightCookie(c));
    }
  }
  return cookies;
}

async function connectPlatform(platform) {
  const codeInput = document.getElementById("connectCode");
  const code = codeInput.value.trim();
  const config = PLATFORM_CONFIG[platform];

  if (!code) {
    setStatus("err", "Paste the single-use connect code from Terminator first.");
    codeInput.focus();
    return;
  }

  setButtonsDisabled(true);
  setStatus("info", `Reading your ${config.label} cookies and sending to Terminator...`);

  try {
    const apiBaseUrl = await getApiBaseUrl();
    const cookies = await readPlatformCookies(platform);
    if (cookies.length === 0) {
      setStatus(
        "err",
        `No ${config.label} cookies found in this browser. Sign into ${config.label} first.`
      );
      return;
    }

    const endpoint = `${apiBaseUrl}/api/v1/accounts/vault/${encodeURIComponent(platform)}/import-from-extension`;
    const response = await fetch(endpoint, {
      method: "POST",
      credentials: "omit",
      headers: {
        "Content-Type": "application/json",
      },
      body: JSON.stringify({
        code,
        storage_state: {
          cookies,
          origins: [],
        },
      }),
    });

    let body = null;
    try {
      body = await response.json();
    } catch {
      body = null;
    }

    if (!response.ok) {
      const detail =
        (body && typeof body.detail === "string" && body.detail) ||
        `Connection failed (HTTP ${response.status}).`;
      setStatus("err", detail);
      return;
    }

    codeInput.value = "";
    setStatus(
      "ok",
      `${config.label} connected! You can return to Terminator and close this popup.`
    );
  } catch (err) {
    setStatus(
      "err",
      `Could not reach Terminator API. Check Settings and make sure the backend is running. (${err instanceof Error ? err.message : String(err)})`
    );
  } finally {
    setButtonsDisabled(false);
  }
}

document.addEventListener("DOMContentLoaded", async () => {
  const apiBaseUrl = await getApiBaseUrl();
  document.getElementById("apiTarget").textContent = `Target API: ${apiBaseUrl}`;

  document.getElementById("optionsLink").addEventListener("click", (e) => {
    e.preventDefault();
    chrome.runtime.openOptionsPage();
  });

  document.querySelectorAll("button[data-platform]").forEach((btn) => {
    btn.addEventListener("click", () => {
      void connectPlatform(btn.dataset.platform);
    });
  });
});
