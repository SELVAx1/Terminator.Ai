---
platform: instagram
document_type: privacy_policy
title: Instagram Privacy Policy & Content Deletion Procedures
source_url: https://privacycenter.instagram.com/policy
is_official: true
jurisdiction: global
effective_date: 2024-12-01
last_verified_at: 2026-12-01T00:00:00Z
document_version: "2024.12"
---

# Instagram Content Removal & Account Deletion

1. **Feed Media & Posts:** Official Instagram Graph APIs do not provide an endpoint for third-party applications to delete user feed posts, reels, or stories. Users must delete or archive posts manually inside the Instagram app or web interface (`GUIDED_USER_ACTION`).
2. **Comments:** Comment hiding/deletion via API (`instagram_manage_comments`) is restricted to Professional (Business/Creator) accounts on owned media.
3. **Account Deletion:** Permanent Instagram account deletion is performed by the user through Meta Accounts Center or `https://www.instagram.com/accounts/remove/request/permanent/`.
4. **Public Access Verification:** Public Instagram URLs frequently redirect unauthenticated requests to `/accounts/login/`. A login wall or HTTP 404 without authenticated Graph API confirmation must be treated as inconclusive or publicly inaccessible, not confirmed deletion.
