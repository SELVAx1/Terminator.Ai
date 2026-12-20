const DEFAULT_API_BASE_URL = "http://localhost:8000";

function normalizeApiBaseUrl(raw) {
  const trimmed = String(raw || "").trim().replace(/\/+$/, "");
  return trimmed.replace(/\/api\/v1$/i, "");
}

function setStatus(kind, message) {
  const el = document.getElementById("status");
  el.className = `status ${kind}`;
  el.textContent = message;
}

document.addEventListener("DOMContentLoaded", async () => {
  const input = document.getElementById("apiBaseUrl");
  const stored = await chrome.storage.sync.get({ apiBaseUrl: DEFAULT_API_BASE_URL });
  input.value = stored.apiBaseUrl || DEFAULT_API_BASE_URL;

  document.getElementById("settingsForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const normalized = normalizeApiBaseUrl(input.value);
    let parsed;
    try {
      parsed = new URL(normalized);
      if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
        throw new Error("URL must start with http:// or https://");
      }
    } catch {
      setStatus("err", "Enter a valid http:// or https:// API base URL.");
      return;
    }

    const originPattern = `${parsed.origin}/*`;
    if (originPattern !== "http://localhost:8000/*") {
      try {
        const granted = await chrome.permissions.request({ origins: [originPattern] });
        if (!granted) {
          setStatus(
            "err",
            `Host permission for ${parsed.origin} was denied. Extension cannot POST there.`
          );
          return;
        }
      } catch (err) {
        setStatus(
          "err",
          `Could not request permission for ${parsed.origin}: ${err instanceof Error ? err.message : String(err)}`
        );
        return;
      }
    }

    await chrome.storage.sync.set({ apiBaseUrl: normalized });
    input.value = normalized;
    setStatus("ok", `Saved. Cookies will only be sent to ${parsed.origin}.`);
  });
});
