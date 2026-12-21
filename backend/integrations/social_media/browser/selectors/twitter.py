"""Priority 1: Twitter (X) browser selector configuration."""

from backend.integrations.social_media.browser.selectors.base import PlatformSelectorConfig
from backend.schemas.domain import PlatformSlug

TWITTER_SELECTORS = PlatformSelectorConfig(
    platform_slug=PlatformSlug.TWITTER,
    display_name="Twitter (X)",
    priority_order=1,
    login_url="https://x.com/i/flow/login",
    home_url="https://x.com/home",
    username_input='input[autocomplete="username"]',
    password_input='input[name="password"]',
    submit_button='[data-testid="LoginForm_Login_Button"]',
    authenticated_indicator='[data-testid="SideNav_AccountSwitcher_Button"]',
    logged_out_indicators=('a[href="/login"]', '[data-testid="loginButton"]'),
    challenge_indicators={
        'input[data-testid="ocfEnterTextTextInput"]': "otp",
        '[data-testid="arkoseChallenge"]': "captcha",
        'text="Check your email"': "email_verification",
        'text="Suspicious login"': "suspicious_login",
        'text="Enter your verification code"': "totp",
    },
    block_indicators=('text="Try again later"', 'text="Action blocked"', 'text="Rate limit exceeded"'),
    bad_credential_indicators=('text="Wrong password"', 'text="Sorry, we could not find your account"'),
    challenge_code_input='input[data-testid="ocfEnterTextTextInput"]',
    challenge_submit_button='[data-testid="ocfEnterTextNextButton"]',
    feed_item_selector='article[data-testid="tweet"]',
    menu_button='[data-testid="caret"]',
    delete_menu_item='[role="menuitem"]:has-text("Delete")',
    confirm_delete_button='[data-testid="confirmationSheetConfirm"]',
    deletion_confirmed_indicator='text="Your post was deleted"',
    confirms_before_deleting=True,
    authenticated_handle_selector='a[data-testid="AppTabBar_Profile_Link"]',
    profile_url_template="https://x.com/{handle}",
)
