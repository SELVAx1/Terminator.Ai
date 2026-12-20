# Terminator Chrome Extension (Manifest V3)

Connect your own social platform session directly from your real Chrome browser to Terminator using a short, single-use connect code — no CAPTCHA, no password sharing, and no manual cookie export.

## Privacy Guarantees

- **Strict destination only:** Cookies are **never** sent to any host other than the Terminator API base URL you configure in Settings (default: `http://localhost:8000`).
- **No analytics, no third-party calls, no remote code:** Everything runs locally inside this extension using the browser's `chrome.cookies` API and a single `fetch(..., { credentials: "omit" })` POST to your Terminator backend.
- **Minimal permissions:** Uses only `cookies`, `storage`, and `tabs`, with host permissions limited to `instagram.com`, `facebook.com`, `x.com`, `twitter.com`, `reddit.com`, and your configured Terminator API origin.
- **Single-use connect codes:** Each code expires after 5 minutes, is bound to one user and one platform, and cannot be reused.

## Install Locally (Chrome)

1. Open `chrome://extensions` in Google Chrome.
2. Toggle **Developer mode** on (top-right).
3. Click **Load unpacked** and select this `extension/` folder.
4. Copy the generated Extension ID (looks like `abcdefghijklmnopabcdefghijklmnop`) and add it to your backend `.env`:
   ```env
   EXTENSION_CORS_ORIGINS=chrome-extension://<your-extension-id>
   ```
5. Restart the Terminator backend so it picks up `EXTENSION_CORS_ORIGINS`.

## Connect a Platform Account

1. Sign into Twitter (X), Instagram, Facebook, or Reddit normally in Chrome.
2. In Terminator, open **Platform Session Vault**, select the platform, and generate a connect code.
3. Click the **Terminator Connector** extension icon, paste the code, and click that platform button.
4. Terminator validates the cookies, runs the isolated health probe, encrypts the session with Fernet, and stores it in your Vault.

## Deploying to a Remote Backend

Open the extension's **Settings** page (Options), enter your deployed Terminator API origin (e.g. `https://api.example.com`), and save. Chrome will prompt you once to grant host permission for that origin only.
