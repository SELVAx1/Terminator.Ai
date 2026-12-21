"""Declarative browser selector configuration schema for social media platforms."""

from dataclasses import dataclass, field

from backend.schemas.domain import PlatformSlug

# Fixed client-side rate limit between destructive mutations (with MAX_DESTRUCTIVE_ACTIONS_PER_SESSION).
# This is a rate limit, not a timing heuristic or human-mimicry delay.
MUTATION_RATE_LIMIT_INTERVAL_SECONDS: float = 30.0


@dataclass(frozen=True)
class PlatformSelectorConfig:
    platform_slug: PlatformSlug
    display_name: str
    priority_order: int
    login_url: str
    home_url: str
    username_input: str
    password_input: str
    submit_button: str
    authenticated_indicator: str
    logged_out_indicators: tuple[str, ...]
    challenge_indicators: dict[str, str]  # {selector_or_marker: reason}
    block_indicators: tuple[str, ...]
    bad_credential_indicators: tuple[str, ...]
    challenge_code_input: str
    challenge_submit_button: str
    feed_item_selector: str
    menu_button: str
    delete_menu_item: str
    confirm_delete_button: str
    deletion_confirmed_indicator: str
    unavailable_markers: tuple[str, ...] = field(
        default=(
            "post unavailable",
            "this post has been deleted",
            "this post is no longer available",
            "sorry, this page isn't available",
            "content isn't available",
            "hmm...this page doesn't exist",
            "this account doesn't exist",
            "deleted by user",
            "removed by reddit",
            "page not found",
        )
    )
    login_wall_body_markers: tuple[str, ...] = field(
        default=(
            "log in to continue",
            "please log in to continue",
            "sign in to view",
            "you must log in",
            "log in to instagram",
            "log in to x",
        )
    )
    login_wall_url_markers: tuple[str, ...] = field(
        default=("/login", "/i/flow/login", "/accounts/login", "/checkpoint")
    )
    challenge_url_markers: tuple[str, ...] = field(
        default=(
            "/challenge",
            "/two_factor",
            "/checkpoint",
            "/suspended",
            "login_challenge",
            "account/access",
        )
    )
    # Fixed client-side rate limit between destructive mutations; not a timing heuristic.
    rate_limit_interval_seconds: float = MUTATION_RATE_LIMIT_INTERVAL_SECONDS
    # True when the platform always shows a confirmation dialog before deleting.
    # Allows click() to open the options menu (the menu item only opens the dialog; it
    # does not delete). False keeps the original strict refusal for every destructive-
    # labelled element so the agent must route everything through commit_deletion.
    confirms_before_deleting: bool = False
    authenticated_handle_selector: str = ""
    profile_url_template: str = ""
