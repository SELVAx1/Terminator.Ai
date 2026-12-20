"""Priority 4: Reddit browser selector configuration."""

from backend.integrations.social_media.browser.selectors.base import PlatformSelectorConfig
from backend.schemas.domain import PlatformSlug

REDDIT_SELECTORS = PlatformSelectorConfig(
    platform_slug=PlatformSlug.REDDIT,
    display_name="Reddit",
    priority_order=4,
    login_url="https://www.reddit.com/login/",
    home_url="https://www.reddit.com/",
    username_input='input[name="username"]',
    password_input='input[name="password"]',
    submit_button='button[type="submit"]',
    authenticated_indicator="#USER_DROPDOWN_ID",
    logged_out_indicators=('a[href*="/login"]', 'input[name="username"]'),
    challenge_indicators={
        'input[name="otp"]': "totp",
        'iframe[title*="reCAPTCHA"]': "captcha",
        'text="Verify your identity"': "email_verification",
    },
    block_indicators=('text="you are doing that too much"', 'text="Try again later"'),
    bad_credential_indicators=('text="Incorrect username or password"',),
    challenge_code_input='input[name="otp"]',
    challenge_submit_button='button[type="submit"]',
    feed_item_selector="shreddit-post",
    menu_button='button[aria-label="More options"]',
    delete_menu_item='[role="menuitem"]:has-text("Delete")',
    confirm_delete_button='button:has-text("Delete")',
    deletion_confirmed_indicator='text="Post deleted"',
    authenticated_handle_selector='a[href^="/user/"][slot="profile"], #USER_DROPDOWN_ID a[href^="/user/"]',
    profile_url_template="https://www.reddit.com/user/{handle}/",
)
