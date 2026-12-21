"""Priority 2: Instagram browser selector configuration."""

from backend.integrations.social_media.browser.selectors.base import PlatformSelectorConfig
from backend.schemas.domain import PlatformSlug

INSTAGRAM_SELECTORS = PlatformSelectorConfig(
    platform_slug=PlatformSlug.INSTAGRAM,
    display_name="Instagram",
    priority_order=2,
    login_url="https://www.instagram.com/accounts/login/",
    home_url="https://www.instagram.com/",
    username_input='input[name="username"], input[name="email"], input[autocomplete="username"], input[type="text"]',
    password_input='input[name="password"], input[name="pass"], input[type="password"]',
    submit_button='button[type="submit"], [role="button"]:has-text("Log in")',
    authenticated_indicator='svg[aria-label="Home"], svg[aria-label="New post"], a[href="/accounts/activity/"]',
    logged_out_indicators=('input[name="username"]', 'a[href="/accounts/login/"]'),
    challenge_indicators={
        'input[name="verificationCode"], input[name="security_code"], input[autocomplete="one-time-code"]': "totp",
        'text="Enter security code"': "otp",
        'text="Enter the confirmation code"': "otp",
        'text="We detected an unusual login attempt"': "suspicious_login",
        'text="Help us confirm it\'s you"': "bot_verification",
        'text="Confirm it\'s you"': "checkpoint",
        'text="Confirm you\'re not a robot"': "captcha",
        '[data-testid="challenge_container"]': "checkpoint",
        'iframe[title*="reCAPTCHA" i], iframe[src*="captcha" i], iframe[src*="arkose" i]': "captcha",
    },
    block_indicators=('text="Try Again Later"', 'text="Action Blocked"', 'text="Please wait a few minutes"'),
    bad_credential_indicators=('text="Sorry, your password was incorrect"',),
    challenge_code_input='input[name="verificationCode"]',
    challenge_submit_button='button[type="button"]:has-text("Confirm")',
    feed_item_selector="article",
    menu_button='svg[aria-label="More options"]',
    delete_menu_item='[role="menu"] button:has-text("Delete"), [role="dialog"] button[tabindex="0"]:has-text("Delete")',
    confirm_delete_button='[role="alertdialog"] button:has-text("Delete"), [aria-modal="true"] button:has-text("Delete")',
    deletion_confirmed_indicator='text="Post deleted"',
    confirms_before_deleting=True,
    authenticated_handle_selector='nav a[href^="/"]:has(img[alt*="profile picture" i]), header a[href^="/"]:has(img), a[href^="/"]:has(img[alt*="profile picture" i])',
    profile_url_template="https://www.instagram.com/{handle}/",
)
