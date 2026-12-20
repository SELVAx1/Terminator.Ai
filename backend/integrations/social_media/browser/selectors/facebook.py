"""Priority 3: Facebook browser selector configuration."""

from backend.integrations.social_media.browser.selectors.base import PlatformSelectorConfig
from backend.schemas.domain import PlatformSlug

FACEBOOK_SELECTORS = PlatformSelectorConfig(
    platform_slug=PlatformSlug.FACEBOOK,
    display_name="Facebook",
    priority_order=3,
    login_url="https://www.facebook.com/login",
    home_url="https://www.facebook.com/",
    username_input='input[name="email"]',
    password_input='input[name="pass"]',
    submit_button='button[name="login"]',
    authenticated_indicator='[aria-label="Your profile"]',
    logged_out_indicators=('input[name="email"]', 'form[action*="login"]'),
    challenge_indicators={
        'input[name="approvals_code"]': "totp",
        'text="Enter login code"': "otp",
        'text="Check your notifications"': "checkpoint",
        'text="We suspended your account"': "checkpoint",
        'iframe[title*="captcha"]': "captcha",
    },
    block_indicators=('text="You\'re Temporarily Blocked"', 'text="Try again later"'),
    bad_credential_indicators=('text="The password that you\'ve entered is incorrect"',),
    challenge_code_input='input[name="approvals_code"]',
    challenge_submit_button='button[id="checkpointSubmitButton"]',
    feed_item_selector='[role="article"]',
    menu_button='[aria-label="Actions for this post"]',
    delete_menu_item='[role="menuitem"]:has-text("Move to trash")',
    confirm_delete_button='[aria-label="Move"]',
    deletion_confirmed_indicator='text="Moved to trash"',
    authenticated_handle_selector='a[aria-label="Profile"], [aria-label="Your profile"]',
    profile_url_template="https://www.facebook.com/{handle}",
)
