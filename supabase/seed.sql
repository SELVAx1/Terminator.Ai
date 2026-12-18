-- Terminator Seed Data: Supported Social Media Platforms (Browser-Session Access Layer)

INSERT INTO public.social_platforms (slug, display_name, priority_order, category, capabilities_json, is_enabled)
VALUES
(
    'twitter',
    'Twitter (X)',
    1,
    'social_media',
    '{
        "access_mode": "browser_session",
        "operations": {
            "profile_lookup": "BROWSER_SESSION",
            "own_post_discovery": "BROWSER_SESSION",
            "own_post_deletion": "BROWSER_SESSION",
            "account_deletion": "GUIDED_USER_ACTION"
        },
        "session_max_actions": 40,
        "notes": "Authenticated browser session with 3-step UI deletion (open permalink -> menu -> delete -> confirm) and dual-view verification."
    }'::jsonb,
    true
),
(
    'instagram',
    'Instagram',
    2,
    'social_media',
    '{
        "access_mode": "browser_session",
        "operations": {
            "profile_lookup": "BROWSER_SESSION",
            "own_post_discovery": "BROWSER_SESSION",
            "own_post_deletion": "BROWSER_SESSION",
            "account_deletion": "GUIDED_USER_ACTION"
        },
        "session_max_actions": 40,
        "notes": "Authenticated browser session with 3-step UI deletion, challenge queue for checkpoints/OTP, and dual-view verification."
    }'::jsonb,
    true
),
(
    'facebook',
    'Facebook',
    3,
    'social_media',
    '{
        "access_mode": "browser_session",
        "operations": {
            "profile_lookup": "BROWSER_SESSION",
            "own_post_discovery": "BROWSER_SESSION",
            "own_post_deletion": "BROWSER_SESSION",
            "account_deletion": "GUIDED_USER_ACTION"
        },
        "session_max_actions": 40,
        "notes": "Selector-configured browser session connector using unified SessionManager and CredentialProvider."
    }'::jsonb,
    true
),
(
    'reddit',
    'Reddit',
    4,
    'social_media',
    '{
        "access_mode": "browser_session",
        "operations": {
            "profile_lookup": "BROWSER_SESSION",
            "own_post_discovery": "BROWSER_SESSION",
            "own_post_deletion": "BROWSER_SESSION",
            "own_comment_deletion": "BROWSER_SESSION",
            "account_deletion": "GUIDED_USER_ACTION"
        },
        "session_max_actions": 40,
        "notes": "Selector-configured browser session connector using unified SessionManager and CredentialProvider."
    }'::jsonb,
    true
)
ON CONFLICT (slug) DO UPDATE SET
    display_name = EXCLUDED.display_name,
    priority_order = EXCLUDED.priority_order,
    capabilities_json = EXCLUDED.capabilities_json,
    is_enabled = EXCLUDED.is_enabled;
