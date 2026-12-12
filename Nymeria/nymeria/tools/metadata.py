"""Tool metadata and categorization for per-user tool customization.

Built-in metadata is generated from the registered LangChain tool objects so
tool descriptions stay tied to the tool docstrings. This module still owns the
policy metadata that cannot be inferred from a docstring: category, security
level, default-enabled state, and tool-specific config schemas.
"""

from dataclasses import dataclass
from enum import Enum
from typing import Any, Dict, Iterable, List, Mapping, Optional, Set

# Thin re-export so callers reach the integration taxonomy through metadata.py
# rather than importing the generated data module directly. The taxonomy module
# imports nothing from this package, so this top-level import cannot cycle.
from .integration_taxonomy import get_integration_grouping  # noqa: F401


class ToolCategory(str, Enum):
    """Categories for grouping related tools."""

    GENERAL = "general"
    PROFILE = "profile"
    NOTEPAD = "notepad"
    SELF_MODIFY = "self_modify"
    TODO = "todo"
    AUTONOMY = "autonomy"
    AUTH = "auth"
    THREAD_SPAWN = "thread_spawn"
    TRIGGER = "trigger"
    EMAIL = "email"
    BROWSER = "browser"
    IMAGE = "image"
    CALENDAR = "calendar"
    GOOGLE_DOCS = "google_docs"
    TWITCH = "twitch"
    YOUTUBE_LIVE = "youtube_live"
    # Not "youtube_seo": that is a taxonomy service key, and the key spaces
    # must stay disjoint (tests/test_tool_listing.py).
    YOUTUBE_CREATOR = "youtube_creator"
    SKILLS = "skills"
    INTEGRATIONS = "integrations"
    CUSTOM = "custom"
    MCP_SERVER = "mcp_server"


class SecurityLevel(str, Enum):
    """Security level determines default enabled state and opt-in requirements."""

    SAFE = "safe"
    MODERATE = "moderate"
    SENSITIVE = "sensitive"


@dataclass
class ToolMetadata:
    """Metadata for a single tool."""

    name: str
    category: ToolCategory
    security_level: SecurityLevel
    description: str
    default_enabled: bool = True
    config_schema: Optional[Dict[str, Any]] = None
    live: bool = True
    enabled: bool = True
    metadata: Optional[Dict[str, Any]] = None

    def __post_init__(self) -> None:
        if self.security_level == SecurityLevel.SENSITIVE:
            self.default_enabled = False


_REFRESHING_BUILTIN_METADATA = False
_BUILTIN_METADATA_LOADED = False


class _BuiltinToolMetadataRegistry(dict):
    """Dict-compatible lazy view over generated built-in tool metadata."""

    def _ensure_loaded(self) -> None:
        if not _REFRESHING_BUILTIN_METADATA:
            ensure_builtin_tool_metadata()

    def __contains__(self, key: object) -> bool:
        self._ensure_loaded()
        return dict.__contains__(self, key)

    def __getitem__(self, key: str) -> ToolMetadata:
        self._ensure_loaded()
        return dict.__getitem__(self, key)

    def __iter__(self):
        self._ensure_loaded()
        return dict.__iter__(self)

    def __len__(self) -> int:
        self._ensure_loaded()
        return dict.__len__(self)

    def get(self, key, default=None):  # type: ignore[override]
        self._ensure_loaded()
        return dict.get(self, key, default)

    def items(self):
        self._ensure_loaded()
        return dict.items(self)

    def keys(self):
        self._ensure_loaded()
        return dict.keys(self)

    def values(self):
        self._ensure_loaded()
        return dict.values(self)

    def copy(self) -> Dict[str, ToolMetadata]:
        self._ensure_loaded()
        return dict.copy(self)


TOOL_METADATA: Dict[str, ToolMetadata] = _BuiltinToolMetadataRegistry()


_CATEGORY_GROUPS: tuple[tuple[ToolCategory, tuple[str, ...]], ...] = (
    (ToolCategory.PROFILE, ("MEMORY_TOOLS",)),
    (ToolCategory.TODO, ("TODO_TOOLS",)),
    (ToolCategory.SELF_MODIFY, ("SELF_AGENT_TOOLS", "RUNTIME_ADMIN_TOOLS")),
    (ToolCategory.THREAD_SPAWN, ("SPAWN_THREAD_TOOLS",)),
    (ToolCategory.TRIGGER, ("TRIGGER_TOOLS",)),
    (ToolCategory.EMAIL, ("OUTLOOK_TOOLS", "OUTLOOK_ATTACHMENT_TOOLS")),
    (ToolCategory.BROWSER, ("BROWSER_TOOLS", "CHROME_BROWSER_TOOLS")),
    (ToolCategory.IMAGE, ("IMAGE_GEN_INTEGRATION_TOOLS",)),
    (ToolCategory.CALENDAR, ("CALENDAR_TOOLS",)),
    (
        ToolCategory.GOOGLE_DOCS,
        (
            "GOOGLE_DOCS_TOOLS",
            "GOOGLE_SHEETS_TOOLS",
            "GOOGLE_WORKSPACE_SERVICE_TOOLS",
            "GOOGLE_ANALYTICS_SERVICE_TOOLS",
        ),
    ),
    (ToolCategory.TWITCH, ("TWITCH_TOOLS",)),
    (ToolCategory.YOUTUBE_LIVE, ("YOUTUBE_LIVE_TOOLS",)),
    (ToolCategory.YOUTUBE_CREATOR, ("YOUTUBE_SEO_TOOLS", "YOUTUBE_STUDIO_TOOLS")),
    (ToolCategory.SKILLS, ("SEARCH_SKILLS_TOOLS",)),
    (
        ToolCategory.INTEGRATIONS,
        (
            "UTILITY_INTEGRATION_TOOLS",
            "TRANSFORM_UTILITY_TOOLS",
            "PUBLIC_INFO_TOOLS",
            "MEDIA_DISCOVERY_SERVICE_TOOLS",
            "COMMUNITY_PUBLISHING_SERVICE_TOOLS",
            "TIME_HR_SERVICE_TOOLS",
            "PERSONAL_DEVICE_SERVICE_TOOLS",
            "MARKETING_CONTACT_SERVICE_TOOLS",
            "DEVELOPER_PLATFORM_TOOLS",
            "BUILD_CI_SERVICE_TOOLS",
            "FILE_STORAGE_SERVICE_TOOLS",
            "AWS_SERVICE_TOOLS",
            "BUSINESS_SERVICE_TOOLS",
            "ENTERPRISE_BUSINESS_SERVICE_TOOLS",
            "EVENT_MEETING_SERVICE_TOOLS",
            "PRODUCTIVITY_SERVICE_TOOLS",
            "BOOKMARK_LINK_SERVICE_TOOLS",
            "WORK_TRACKING_SERVICE_TOOLS",
            "PROJECT_MANAGEMENT_SERVICE_TOOLS",
            "COLLABORATION_DATA_SERVICE_TOOLS",
            "CUSTOMER_ENGAGEMENT_SERVICE_TOOLS",
            "SUPPORT_SERVICE_TOOLS",
            "SALES_CRM_SERVICE_TOOLS",
            "RELATIONSHIP_CRM_SERVICE_TOOLS",
            "MESSAGING_DELIVERY_SERVICE_TOOLS",
            "COMMERCE_BILLING_SERVICE_TOOLS",
            "NOTIFICATION_SERVICE_TOOLS",
            "CONTENT_MANAGEMENT_SERVICE_TOOLS",
            "OPERATIONS_MONITORING_SERVICE_TOOLS",
            "ENRICHMENT_SECURITY_SERVICE_TOOLS",
            "LEAD_ENRICHMENT_SERVICE_TOOLS",
            "DATA_TABLE_SERVICE_TOOLS",
            "CHAT_PLATFORM_SERVICE_TOOLS",
            "MICROSOFT_GRAPH_SERVICE_TOOLS",
            "GOOGLE_BUSINESS_PROFILE_SERVICE_TOOLS",
            "SECURITY_LOG_TOOLS",
            "BINANCE_MARKET_TOOLS",
            "BINANCE_ACCOUNT_TOOLS",
            "BINANCE_SPOT_TOOLS",
        ),
    ),
    (ToolCategory.MCP_SERVER, ("SEARCH_MCP_TOOLS",)),
    (ToolCategory.AUTH, ("AUTH_MANAGER_TOOLS", "REQUEST_CREDENTIAL_TOOLS")),
    (ToolCategory.AUTONOMY, ("WATCHDOG_TOOLS",)),
    (ToolCategory.CUSTOM, ("TOOL_CREATE_TOOLS", "SKILL_CONFIG_TOOLS")),
)


_GENERAL_MODERATE_TOOL_NAMES = frozenset(
    {
        "bash_execute",
        "bash_job",
        "powershell_execute",
        # Read-only, but what it reads is the user's whole desktop: wider
        # than chrome_screenshot's one tab, which is rated safe.
        "screen_capture",
        "file_write",
        "file_edit",
        "harness_report",
        "notify",
        "slash_command",
        "http_request",
        "api_discover",
        "tool_manage",
        "team_manage",
        "manage_mcp",
        "skill_manage",
        "skill_write",
        "skill_edit",
    }
)

_EXPLICIT_CATEGORY_BY_TOOL_NAME: Dict[str, ToolCategory] = {
    # These profile-management tools are optional, so they intentionally live
    # outside MEMORY_TOOLS while still belonging to the profile category.
    "memory_clear_all": ToolCategory.PROFILE,
    "rag_settings": ToolCategory.PROFILE,
}

# Plugin-contributed tool category overrides. Plugins call
# ``register_plugin_tool_category`` at import time so their tool names map to
# the right ToolCategory without metadata.py having to know about each plugin.
# Reload-survivable (#277): plugins register from OUTSIDE this package, so a
# tools-package reload storm re-executing this module must not wipe entries
# nothing would re-register.
_PLUGIN_TOOL_CATEGORIES: Dict[str, ToolCategory] = (
    globals().get("_PLUGIN_TOOL_CATEGORIES", {})
)
_PLUGIN_TOOL_SECURITY_LEVELS: Dict[str, "SecurityLevel"] = (
    globals().get("_PLUGIN_TOOL_SECURITY_LEVELS", {})
)


# Tools whose absence silently breaks a cross-thread contract. Never
# force-bound (the developer's modularity rule); instead every disable
# surface (/tools disable, the unified REST endpoint, PUT /tools/defaults,
# PATCH /threads/{id}/config, tool_manage) appends the note so the user learns
# what stops working (backlog #357).
CAPABILITY_LOSS_NOTES: Dict[str, str] = {
    "reply_to_thread": (
        "without reply_to_thread this thread cannot answer requests other "
        "threads make to it (callable-thread calls and spawn_thread prompts "
        "get no reply; their receipts will say so)"
    ),
    "wait_for_reply": (
        "without wait_for_reply this thread cannot wait inline for, or check "
        "the progress of, a reply to a request it made (the wait_seconds "
        "argument on a callable tool still works; replies still arrive as "
        "prompts)"
    ),
}


def capability_loss_warning(tool_names) -> Optional[str]:
    """One warning line naming what stops working when ``tool_names`` are
    disabled, or None when none of them carries a note."""
    notes = [
        CAPABILITY_LOSS_NOTES[name]
        for name in sorted({str(n) for n in (tool_names or ())})
        if name in CAPABILITY_LOSS_NOTES
    ]
    if not notes:
        return None
    return "Capability lost: " + "; ".join(notes) + "."


def register_plugin_tool_category(
    tool_name: str,
    category: ToolCategory,
    *,
    security_level: Optional["SecurityLevel"] = None,
) -> None:
    """Let a plugin contribute a category (and optionally a security level)
    for one of its built-in tools, without metadata.py having to import the
    plugin or know about its tool names.
    """
    _PLUGIN_TOOL_CATEGORIES[tool_name] = category
    if security_level is not None:
        _PLUGIN_TOOL_SECURITY_LEVELS[tool_name] = security_level

_BROWSER_SAFE_TOOL_NAMES = frozenset(
    {
        "browser_get_content",
        "browser_screenshot",
        "browser_scroll",
        "browser_close",
        "browser_status",
        # chrome_* read-only half. The rest (navigate, act, batch, dialog)
        # drive the user's logged-in browser and stay MODERATE; chrome_cdp is
        # sensitive, below.
        "chrome_read_page",
        "chrome_read_text",
        "chrome_find",
        "chrome_screenshot",
        "chrome_console",
        "chrome_network",
        # Local state reads only, no attach, no side effects (#188).
        "chrome_health",
    }
)

_EMAIL_SAFE_TOOL_NAMES = frozenset(
    {
        "outlook_list_emails",
        "outlook_get_email",
        "outlook_get_conversation",
        "outlook_sync_changes",
        "outlook_search_emails",
        "outlook_mark_email",
        "outlook_get_attachments",
        "outlook_set_category",
        # Organisation reads and the label-shaped mutations (a flag is as
        # reversible as a category). Folder, category-list, rule, auto-reply,
        # Focused-override and unsubscribe changes stay MODERATE.
        "outlook_list_folders",
        "outlook_list_categories",
        "outlook_flag_email",
        "outlook_list_rules",
        "outlook_get_mailbox_settings",
    }
)

_CALENDAR_SAFE_TOOL_NAMES = frozenset(
    {
        "calendar_list_calendars",
        "calendar_list_events",
        "calendar_get_event",
        "calendar_search_events",
        "calendar_get_freebusy",
        "calendar_get_current_time",
        "calendar_list_colors",
    }
)

_GOOGLE_DOCS_SAFE_TOOL_NAMES = frozenset(
    {
        "google_docs_read",
        "google_docs_list",
        "google_docs_find_index",
        "google_sheets_search",
        "google_tasks_list_tasklists",
        "google_tasks_list_tasks",
        "google_tasks_get_task",
        "google_contacts_list_contacts",
        "google_contacts_get_contact",
        "google_drive_search_files",
        "google_drive_get_file",
        "google_drive_download_text",
        "google_slides_get_presentation",
        "google_slides_list_slides",
        "google_slides_get_page_thumbnail",
        "google_chat_list_spaces",
        "google_chat_get_space",
        "google_chat_list_members",
        "google_chat_get_member",
        "google_chat_list_messages",
        "google_chat_get_message",
        "google_analytics_list_account_summaries",
        "google_analytics_get_metadata",
        "google_analytics_run_report",
        "google_analytics_run_realtime_report",
    }
)

# Integration tools that can commit real money in one call. SENSITIVE makes
# binding them say so (tool_search's enable warning); it gates nothing.
_INTEGRATION_SENSITIVE_TOOL_NAMES = frozenset(
    {
        "binance_spot_order",
        "binance_modify_order",
    }
)

_INTEGRATION_SAFE_TOOL_NAMES = frozenset(
    {
        # Read-only security log tools (tools/security_logs.py).
        "security_signins",
        "security_directory_audits",
        "security_alert_detail",
        "security_device_lookup",
        "security_log_search",
        "security_incidents",
        "security_user_profile",
        "security_tenant_posture",
        "security_audit_search",
        "security_hunting_query",
        # Binance market data and account reads (tools/binance_market.py,
        # tools/binance_account.py). The trading tools are not here.
        "binance_ticker",
        "binance_klines",
        "binance_order_book",
        "binance_symbol_info",
        "binance_account",
        "binance_orders",
        "binance_trades",
        "calculator",
        "wikipedia_search",
        "wolfram_alpha_query",
        "coingecko_price",
        "coingecko_coin_markets",
        "hackernews_search",
        "hackernews_get_item",
        "hackernews_get_user",
        "npm_package_info",
        "npm_package_search",
        "open_thesaurus_synonyms",
        "nasa_apod",
        "openweathermap_current",
        "openweathermap_forecast",
        "quickchart_create_url",
        "datetime_current",
        "datetime_add",
        "datetime_subtract",
        "datetime_format",
        "datetime_between",
        "datetime_extract",
        "datetime_round",
        "crypto_hash_text",
        "crypto_generate_random",
        "jwt_decode_token",
        "compression_gzip_text",
        "compression_gunzip_text",
        "compression_zip_text_files",
        "compression_unzip_text_files",
        "google_books_search",
        "google_books_get_volume",
        "youtube_search",
        "youtube_get_videos",
        "youtube_get_channels",
        "youtube_list_playlist_items",
        "spotify_search",
        "spotify_get_track",
        "spotify_get_artist",
        "spotify_get_album",
        "spotify_get_playlist",
        "reddit_search_posts",
        "reddit_list_subreddit_posts",
        "reddit_get_post",
        "reddit_get_subreddit",
        "reddit_get_user",
        "discourse_search",
        "discourse_list_latest_topics",
        "discourse_get_topic",
        "discourse_get_post",
        "medium_get_me",
        "medium_list_publications",
        "twitter_get_me",
        "twitter_get_user",
        "twitter_search_recent",
        "linkedin_get_me",
        "facebook_graph_get_me",
        "facebook_graph_get_node",
        "facebook_page_list_accounts",
        "bamboohr_list_employees",
        "bamboohr_get_employee",
        "bamboohr_get_company_report",
        "beeminder_get_user",
        "beeminder_list_goals",
        "beeminder_get_goal",
        "beeminder_list_datapoints",
        "clockify_list_workspaces",
        "clockify_list_users",
        "clockify_list_projects",
        "clockify_list_time_entries",
        "harvest_get_me",
        "harvest_get_company",
        "harvest_list_clients",
        "harvest_list_projects",
        "harvest_list_tasks",
        "harvest_list_time_entries",
        "oura_get_profile",
        "oura_get_daily_activity",
        "oura_get_daily_readiness",
        "oura_get_daily_sleep",
        "strava_list_activities",
        "strava_get_activity",
        "strava_list_activity_comments",
        "strava_get_activity_streams",
        "homeassistant_get_config",
        "homeassistant_list_states",
        "homeassistant_get_state",
        "homeassistant_list_services",
        "homeassistant_list_events",
        "homeassistant_get_logbook",
        "philips_hue_list_lights",
        "philips_hue_get_light",
        "customerio_list_campaigns",
        "customerio_get_campaign",
        "iterable_list_lists",
        "iterable_get_user",
        "activecampaign_list_contacts",
        "activecampaign_get_contact",
        "activecampaign_list_lists",
        "activecampaign_list_tags",
        "convertkit_get_account",
        "convertkit_list_forms",
        "convertkit_list_tags",
        "convertkit_list_subscribers",
        "getresponse_list_campaigns",
        "getresponse_list_contacts",
        "getresponse_get_contact",
        "mailerlite_list_subscribers",
        "mailerlite_get_subscriber",
        "mailerlite_list_groups",
        "lemlist_list_campaigns",
        "lemlist_get_campaign_stats",
        "lemlist_list_activities",
        "lemlist_get_lead",
        "lemlist_get_team",
        "lemlist_get_team_credits",
        "lemlist_list_unsubscribes",
        "sendy_get_subscriber_status",
        "sendy_count_active_subscribers",
        "emelia_list_campaigns",
        "emelia_get_campaign",
        "emelia_list_contact_lists",
        "mautic_list_contacts",
        "mautic_get_contact",
        "mautic_list_companies",
        "mautic_get_company",
        "actionnetwork_list_records",
        "actionnetwork_get_record",
        "autopilot_list_contacts",
        "autopilot_get_contact",
        "autopilot_list_lists",
        "egoi_list_lists",
        "egoi_list_contacts",
        "egoi_get_contact",
        "github_get_repository",
        "github_search_repositories",
        "github_list_issues",
        "github_get_issue",
        "github_list_pull_requests",
        "github_list_releases",
        "github_get_release",
        "gitlab_get_project",
        "gitlab_search_projects",
        "gitlab_list_project_issues",
        "gitlab_get_project_issue",
        "gitlab_list_project_releases",
        "gitlab_get_project_release",
        "gitlab_list_user_projects",
        "circleci_list_pipelines",
        "circleci_get_pipeline",
        "travisci_list_builds",
        "travisci_get_build",
        "jenkins_get_instance",
        "jenkins_list_jobs",
        "jenkins_list_job_builds",
        "dropbox_get_current_account",
        "dropbox_get_metadata",
        "dropbox_list_folder",
        "dropbox_search",
        "dropbox_download_file",
        "nextcloud_list_folder",
        "nextcloud_download_file",
        "nextcloud_list_users",
        "nextcloud_get_user",
        "s3_list_buckets",
        "s3_list_objects",
        "s3_get_object_text",
        "aws_lambda_list_functions",
        "aws_sns_list_topics",
        "aws_ses_list_identities",
        "aws_ses_list_templates",
        "aws_ses_get_template",
        "aws_transcribe_get_job",
        "aws_transcribe_list_jobs",
        "bitly_get_bitlink",
        "brandfetch_get_brand",
        "brandfetch_get_brand_logos",
        "brandfetch_get_brand_colors",
        "marketstack_get_eod",
        "marketstack_get_ticker",
        "marketstack_get_exchange",
        "deepl_list_languages",
        "lingvanex_list_languages",
        "apitemplate_list_templates",
        "apitemplate_get_account",
        "dhl_track_shipment",
        "onfleet_test_auth",
        "onfleet_list_tasks",
        "onfleet_get_task",
        "onfleet_list_workers",
        "onfleet_get_worker",
        "onfleet_list_teams",
        "onfleet_get_team",
        "phantombuster_list_agents",
        "phantombuster_get_agent",
        "phantombuster_get_agent_output",
        "erpnext_get_logged_user",
        "erpnext_list_documents",
        "erpnext_get_document",
        "odoo_get_server_version",
        "odoo_list_records",
        "odoo_get_record",
        "invoiceninja_list_records",
        "invoiceninja_get_record",
        "demio_list_events",
        "demio_get_event",
        "demio_get_session_participants",
        "zoom_list_meetings",
        "zoom_get_meeting",
        "gotowebinar_list_webinars",
        "gotowebinar_get_webinar",
        "gotowebinar_list_sessions",
        "gotowebinar_get_session",
        "gotowebinar_list_registrants",
        "gotowebinar_get_registrant",
        "todoist_list_tasks",
        "todoist_get_task",
        "todoist_list_projects",
        "todoist_get_project",
        "trello_search",
        "trello_get_board",
        "trello_list_board_lists",
        "trello_list_cards",
        "trello_get_card",
        "raindrop_list_bookmarks",
        "raindrop_get_bookmark",
        "raindrop_list_collections",
        "raindrop_get_collection",
        "raindrop_list_tags",
        "raindrop_get_user",
        "yourls_expand_url",
        "yourls_get_url_stats",
        "yourls_get_db_stats",
        "asana_get_user",
        "asana_list_users",
        "asana_list_projects",
        "asana_get_project",
        "asana_list_tasks",
        "asana_search_tasks",
        "asana_get_task",
        "linear_list_teams",
        "linear_list_users",
        "linear_list_workflow_states",
        "linear_list_issues",
        "linear_get_issue",
        "jira_get_myself",
        "jira_list_projects",
        "jira_search_issues",
        "jira_get_issue",
        "jira_list_issue_transitions",
        "jira_list_users",
        "jira_list_issue_comments",
        "clickup_list_teams",
        "clickup_list_spaces",
        "clickup_list_folders",
        "clickup_list_lists",
        "clickup_get_task",
        "clickup_list_tasks",
        "clickup_list_task_comments",
        "monday_get_me",
        "monday_list_boards",
        "monday_get_board",
        "monday_list_board_columns",
        "monday_list_board_groups",
        "monday_list_items",
        "monday_get_item",
        "taiga_list_projects",
        "taiga_list_records",
        "taiga_get_record",
        "wekan_get_current_user",
        "wekan_list_users",
        "wekan_list_user_boards",
        "wekan_get_board",
        "wekan_list_lists",
        "wekan_list_cards",
        "wekan_get_card",
        "wekan_list_card_comments",
        "slack_list_channels",
        "slack_get_channel_history",
        "slack_search_messages",
        "slack_list_users",
        "slack_get_user",
        "notion_search",
        "notion_get_page",
        "notion_get_block_children",
        "notion_query_data_source",
        "airtable_list_bases",
        "airtable_get_base_schema",
        "airtable_list_records",
        "airtable_get_record",
        "hubspot_list_crm_objects",
        "hubspot_search_crm_objects",
        "hubspot_get_crm_object",
        "zendesk_search",
        "zendesk_get_ticket",
        "zendesk_list_tickets",
        "zendesk_get_user",
        "zendesk_search_users",
        "mailchimp_list_audiences",
        "mailchimp_list_members",
        "mailchimp_get_member",
        "mailchimp_list_campaigns",
        "freshdesk_list_tickets",
        "freshdesk_search_tickets",
        "freshdesk_get_ticket",
        "freshdesk_list_contacts",
        "freshdesk_get_contact",
        "freshservice_list_tickets",
        "freshservice_get_ticket",
        "freshservice_list_requesters",
        "freshservice_get_requester",
        "servicenow_list_records",
        "servicenow_get_record",
        "zammad_list_records",
        "zammad_get_record",
        "helpscout_list_mailboxes",
        "helpscout_get_mailbox",
        "helpscout_list_conversations",
        "helpscout_get_conversation",
        "helpscout_list_customers",
        "helpscout_get_customer",
        "intercom_list_contacts",
        "intercom_search_contacts",
        "intercom_get_contact",
        "intercom_list_conversations",
        "intercom_get_conversation",
        "drift_get_contact",
        "drift_list_contact_attributes",
        "salesforce_query_records",
        "salesforce_get_record",
        "zoho_crm_list_records",
        "zoho_crm_search_records",
        "zoho_crm_get_record",
        "freshworks_crm_list_records",
        "freshworks_crm_search_records",
        "freshworks_crm_get_record",
        "salesmate_list_users",
        "salesmate_search_records",
        "salesmate_get_record",
        "pipedrive_list_records",
        "pipedrive_search_records",
        "pipedrive_get_record",
        "pipedrive_list_users",
        "copper_list_records",
        "copper_get_record",
        "agilecrm_list_records",
        "agilecrm_get_record",
        "monica_list_records",
        "monica_get_record",
        "affinity_list_records",
        "affinity_get_record",
        "affinity_list_entries",
        "keap_list_records",
        "keap_get_record",
        "keap_list_contact_tags",
        "twilio_list_messages",
        "twilio_get_message",
        "sendgrid_list_contacts",
        "sendgrid_get_contact",
        "sendgrid_list_lists",
        "mailgun_list_events",
        "mailgun_get_domain",
        "brevo_list_contacts",
        "brevo_get_contact",
        "brevo_list_senders",
        "mailjet_list_contacts",
        "mailjet_get_contact",
        "messagebird_get_balance",
        "mocean_get_balance",
        "plivo_get_account",
        "vonage_get_balance",
        "seven_get_balance",
        "stripe_list_records",
        "stripe_search_records",
        "stripe_get_record",
        "stripe_get_balance",
        "shopify_list_records",
        "shopify_get_record",
        "woocommerce_list_records",
        "woocommerce_get_record",
        "chargebee_list_records",
        "chargebee_get_record",
        "paddle_list_products",
        "paddle_list_plans",
        "paddle_list_subscription_users",
        "paddle_list_payments",
        "paddle_get_order",
        "paddle_list_coupons",
        "profitwell_get_settings",
        "profitwell_get_metrics",
        "tapfiliate_list_affiliates",
        "tapfiliate_get_affiliate",
        "tapfiliate_list_program_affiliates",
        "tapfiliate_get_program_affiliate",
        "magento_list_records",
        "magento_get_record",
        "unleashed_list_sales_orders",
        "unleashed_list_stock_on_hand",
        "unleashed_get_stock_on_hand",
        "quickbooks_query",
        "quickbooks_list_records",
        "quickbooks_get_record",
        "xero_list_tenants",
        "xero_list_records",
        "xero_get_record",
        "pushbullet_list_pushes",
        "gotify_list_messages",
        "wordpress_list_records",
        "wordpress_get_record",
        "strapi_list_entries",
        "strapi_get_entry",
        "contentful_list_records",
        "contentful_get_record",
        "ghost_list_posts",
        "ghost_get_post",
        "storyblok_list_stories",
        "storyblok_get_story",
        "webflow_list_sites",
        "webflow_list_site_collections",
        "webflow_get_collection",
        "webflow_list_collection_items",
        "webflow_get_collection_item",
        "netlify_list_sites",
        "netlify_get_site",
        "netlify_list_deploys",
        "netlify_get_deploy",
        "uptimerobot_get_account",
        "uptimerobot_list_monitors",
        "uptimerobot_get_monitor",
        "pagerduty_list_incidents",
        "pagerduty_get_incident",
        "pagerduty_list_services",
        "pagerduty_get_user",
        "sentry_list_organizations",
        "sentry_list_projects",
        "sentry_list_project_issues",
        "sentry_get_issue",
        "sentry_list_project_events",
        "sentry_get_event",
        "cloudflare_list_zones",
        "cloudflare_list_dns_records",
        "cloudflare_list_origin_certificates",
        "cloudflare_get_origin_certificate",
        "grafana_search_dashboards",
        "grafana_get_dashboard",
        "grafana_list_teams",
        "metabase_list_questions",
        "metabase_get_question",
        "metabase_query_question",
        "metabase_list_dashboards",
        "metabase_get_dashboard",
        "elasticsearch_list_indices",
        "elasticsearch_search",
        "elasticsearch_get_document",
        "splunk_list_saved_searches",
        "splunk_get_search_job",
        "splunk_get_search_results",
        "rundeck_get_job_metadata",
        "urlscan_search_scans",
        "urlscan_get_result",
        "hunter_domain_search",
        "hunter_email_finder",
        "hunter_email_verifier",
        "mailcheck_check_email",
        "peekalink_preview_url",
        "peekalink_check_availability",
        "jina_reader_fetch_url",
        "jina_search_web",
        "misp_search_attributes",
        "misp_search_events",
        "misp_get_event",
        "misp_list_tags",
        "thehive_list_cases",
        "thehive_get_case",
        "thehive_list_alerts",
        "thehive_get_alert",
        "securityscorecard_get_company_scorecard",
        "securityscorecard_list_company_factors",
        "securityscorecard_get_company_history",
        "securityscorecard_list_portfolios",
        "okta_list_users",
        "okta_get_user",
        "elastic_security_list_cases",
        "elastic_security_get_case",
        "elastic_security_list_case_tags",
        "supabase_list_rows",
        "quickbase_list_fields",
        "quickbase_query_records",
        "seatable_get_metadata",
        "seatable_list_rows",
        "seatable_get_row",
        "stackby_list_rows",
        "stackby_get_row",
        "baserow_list_tables",
        "baserow_list_fields",
        "baserow_list_rows",
        "baserow_get_row",
        "nocodb_list_bases",
        "nocodb_get_base",
        "nocodb_list_records",
        "nocodb_get_record",
        "nocodb_count_records",
        "coda_list_docs",
        "coda_list_tables",
        "coda_list_table_rows",
        "coda_get_table_row",
        "coda_list_formulas",
        "coda_list_controls",
        "grist_list_orgs",
        "grist_list_workspaces",
        "grist_list_docs",
        "grist_list_tables",
        "grist_list_columns",
        "grist_list_records",
        "adalo_list_records",
        "adalo_get_record",
        "bubble_list_objects",
        "bubble_get_object",
        "cockpit_list_collections",
        "cockpit_list_collection_entries",
        "cockpit_list_singletons",
        "cockpit_get_singleton",
        "kobotoolbox_list_forms",
        "kobotoolbox_get_form",
        "kobotoolbox_list_submissions",
        "kobotoolbox_get_submission",
        "kobotoolbox_get_submission_validation",
        "kobotoolbox_list_hooks",
        "kobotoolbox_get_hook",
        "kobotoolbox_get_hook_logs",
        "kobotoolbox_list_files",
        "kobotoolbox_get_file",
        "telegram_get_me",
        "telegram_get_chat",
        "whatsapp_list_phone_numbers",
        "whatsapp_get_media_url",
        "discord_list_guild_channels",
        "discord_get_channel",
        "discord_get_channel_messages",
        "microsoft_todo_list_task_lists",
        "microsoft_todo_list_tasks",
        "microsoft_onedrive_list_children",
        "microsoft_onedrive_get_item",
        "microsoft_onedrive_search",
        "microsoft_teams_list_joined_teams",
        "microsoft_teams_list_channels",
        "microsoft_teams_list_channel_messages",
        "microsoft_sharepoint_search_sites",
        "microsoft_sharepoint_get_site",
        "microsoft_sharepoint_list_lists",
        "microsoft_sharepoint_list_items",
        "microsoft_sharepoint_get_item",
        "microsoft_excel_list_worksheets",
        "microsoft_excel_get_used_range",
        "microsoft_excel_read_range",
        "microsoft_excel_list_tables",
        "google_business_profile_list_profile_accounts",
        "google_business_profile_list_locations",
        "google_business_profile_list_reviews",
        "google_business_profile_get_review",
        "google_business_profile_list_posts",
        "google_business_profile_get_post",
    }
)

_TOOL_CONFIG_SCHEMAS: Mapping[str, Dict[str, Any]] = {
    "bash_execute": {
        "type": "object",
        "properties": {
            "timeout_seconds": {
                "type": "integer",
                "description": "Command timeout in seconds",
                "default": 120,
                "minimum": 1,
                "maximum": 600,
            }
        },
    },
    "powershell_execute": {
        "type": "object",
        "properties": {
            "timeout_seconds": {
                "type": "integer",
                "description": "Script timeout in seconds",
                "default": 120,
                "minimum": 1,
                "maximum": 600,
            }
        },
    },
}

_DESCRIPTION_STOP_MARKERS = (
    "\nArgs:",
    "\nArguments:",
    "\nParameters:",
    "\nReturns:",
    "\nRaises:",
    "\nSecurity:",
    "\nLimits:",
)


def _tool_names(tools: Iterable[Any]) -> Set[str]:
    names: Set[str] = set()
    for tool_obj in tools:
        name = getattr(tool_obj, "name", None)
        if name:
            names.add(str(name))
    return names


def _collection_tool_names(collection: Any) -> Set[str]:
    if collection is None:
        return set()
    if isinstance(collection, dict):
        return _tool_names(collection.values())
    return _tool_names(collection)


def _tools_package() -> Any:
    import importlib

    assert __package__ is not None  # always set inside a package
    return importlib.import_module(__package__)


def _registered_builtin_tools() -> tuple[Dict[str, Any], Set[str]]:
    tools_pkg = _tools_package()
    all_tools = tools_pkg.static_tool_catalog()
    return all_tools, set(tools_pkg.CATALOG_TOOLS)


def _category_by_tool_name() -> Dict[str, ToolCategory]:
    tools_pkg = _tools_package()
    categories: Dict[str, ToolCategory] = {}
    for category, attr_names in _CATEGORY_GROUPS:
        for attr_name in attr_names:
            for name in _collection_tool_names(getattr(tools_pkg, attr_name, None)):
                categories[name] = category
    return categories


def _description_from_tool(tool_obj: Any) -> str:
    """Return a compact one-line summary derived from a tool description."""
    raw = str(getattr(tool_obj, "description", "") or "").strip()
    for marker in _DESCRIPTION_STOP_MARKERS:
        before, sep, _ = raw.partition(marker)
        if sep:
            raw = before.strip()
    raw = raw.split("\n\n", 1)[0]
    description = " ".join(raw.split())
    if description:
        return description
    return f"Tool: {getattr(tool_obj, 'name', 'unknown')}"


def _infer_security_level(
    tool_name: str,
    category: ToolCategory,
) -> SecurityLevel:
    if category == ToolCategory.SELF_MODIFY:
        return SecurityLevel.SENSITIVE
    if tool_name in {"twitch_ban", "youtube_chat_ban"}:
        return SecurityLevel.SENSITIVE
    if category in {ToolCategory.PROFILE, ToolCategory.TODO}:
        return SecurityLevel.SAFE
    if category == ToolCategory.GENERAL:
        # claude_code drives a full coding agent (file + shell access) on the
        # host, so it is the most sensitive General tool, on par with self-modify.
        if tool_name == "claude_code":
            return SecurityLevel.SENSITIVE
        if tool_name in _GENERAL_MODERATE_TOOL_NAMES:
            return SecurityLevel.MODERATE
        return SecurityLevel.SAFE
    if category == ToolCategory.TRIGGER:
        return SecurityLevel.SAFE if tool_name == "trigger_info" else SecurityLevel.MODERATE
    if category == ToolCategory.EMAIL:
        return SecurityLevel.SAFE if tool_name in _EMAIL_SAFE_TOOL_NAMES else SecurityLevel.MODERATE
    if category == ToolCategory.BROWSER:
        # Raw CDP runs against the user's logged-in Chrome with none of the
        # typed tools' guardrails, and reaches every site they are signed in
        # to. Its method denylist (#167) closes the one-call credential and
        # script-execution routes; what remains is still the whole protocol
        # surface, so the rating stands.
        if tool_name == "chrome_cdp":
            return SecurityLevel.SENSITIVE
        return SecurityLevel.SAFE if tool_name in _BROWSER_SAFE_TOOL_NAMES else SecurityLevel.MODERATE
    if category == ToolCategory.IMAGE:
        return SecurityLevel.MODERATE
    if category == ToolCategory.CALENDAR:
        return SecurityLevel.SAFE if tool_name in _CALENDAR_SAFE_TOOL_NAMES else SecurityLevel.MODERATE
    if category == ToolCategory.GOOGLE_DOCS:
        return (
            SecurityLevel.SAFE
            if tool_name in _GOOGLE_DOCS_SAFE_TOOL_NAMES
            else SecurityLevel.MODERATE
        )
    if category == ToolCategory.TWITCH:
        return SecurityLevel.SAFE if tool_name.startswith(("twitch_read", "twitch_get")) else SecurityLevel.MODERATE
    if category == ToolCategory.YOUTUBE_LIVE:
        read_only = tool_name in {"youtube_chat_get_chatter_log", "youtube_chat_status"}
        return SecurityLevel.SAFE if read_only else SecurityLevel.MODERATE
    if category == ToolCategory.YOUTUBE_CREATOR:
        # Only these two write (title, description, tags on the creator's
        # own video, previewed and snapshotted); everything else reads.
        writes = tool_name in {"youtube_studio_update", "youtube_studio_revert"}
        return SecurityLevel.MODERATE if writes else SecurityLevel.SAFE
    if category == ToolCategory.SKILLS:
        return SecurityLevel.MODERATE if tool_name in {"install_skill", "skill_manage"} else SecurityLevel.SAFE
    if category == ToolCategory.INTEGRATIONS:
        if tool_name in _INTEGRATION_SENSITIVE_TOOL_NAMES:
            return SecurityLevel.SENSITIVE
        return SecurityLevel.SAFE if tool_name in _INTEGRATION_SAFE_TOOL_NAMES else SecurityLevel.MODERATE
    if category == ToolCategory.MCP_SERVER:
        return SecurityLevel.MODERATE if tool_name in {"install_mcp_server", "manage_mcp"} else SecurityLevel.SAFE
    if category == ToolCategory.AUTH:
        return SecurityLevel.MODERATE
    if category == ToolCategory.AUTONOMY:
        return SecurityLevel.MODERATE if tool_name == "watchdog_dispatch" else SecurityLevel.SAFE
    if category in {ToolCategory.THREAD_SPAWN, ToolCategory.CUSTOM}:
        return SecurityLevel.MODERATE
    return SecurityLevel.MODERATE


def _generate_builtin_tool_metadata() -> Dict[str, ToolMetadata]:
    registered_tools, optional_tool_names = _registered_builtin_tools()
    categories = _category_by_tool_name()
    generated: Dict[str, ToolMetadata] = {}
    for name, tool_obj in sorted(registered_tools.items()):
        category = (
            _EXPLICIT_CATEGORY_BY_TOOL_NAME.get(name)
            or _PLUGIN_TOOL_CATEGORIES.get(name)
            or categories.get(name)
            or ToolCategory.GENERAL
        )
        security_level = _PLUGIN_TOOL_SECURITY_LEVELS.get(name) or _infer_security_level(
            name, category
        )
        generated[name] = ToolMetadata(
            name=name,
            category=category,
            security_level=security_level,
            description=_description_from_tool(tool_obj),
            default_enabled=name not in optional_tool_names,
            config_schema=_TOOL_CONFIG_SCHEMAS.get(name),
        )
    return generated


def refresh_builtin_tool_metadata() -> Dict[str, ToolMetadata]:
    """Regenerate built-in metadata from the currently registered tools."""
    global _REFRESHING_BUILTIN_METADATA, _BUILTIN_METADATA_LOADED
    if _REFRESHING_BUILTIN_METADATA:
        return TOOL_METADATA

    _REFRESHING_BUILTIN_METADATA = True
    try:
        generated = _generate_builtin_tool_metadata()
    except (AttributeError, ImportError):
        return TOOL_METADATA
    finally:
        _REFRESHING_BUILTIN_METADATA = False

    dict.clear(TOOL_METADATA)
    dict.update(TOOL_METADATA, generated)
    _BUILTIN_METADATA_LOADED = True
    return TOOL_METADATA


def ensure_builtin_tool_metadata() -> Dict[str, ToolMetadata]:
    """Populate built-in metadata once, without forcing a full rebuild."""
    if _BUILTIN_METADATA_LOADED:
        return TOOL_METADATA
    return refresh_builtin_tool_metadata()


def get_tool_metadata(tool_name: str) -> Optional[ToolMetadata]:
    """Get built-in metadata for a tool by name."""
    ensure_builtin_tool_metadata()
    return dict.get(TOOL_METADATA, tool_name)


def get_tools_by_category(category: ToolCategory) -> List[str]:
    """Get all built-in tool names in a category."""
    ensure_builtin_tool_metadata()
    return [
        name
        for name, meta in dict.items(TOOL_METADATA)
        if meta.category == category
    ]


def get_sensitive_tools() -> List[str]:
    """Get all built-in tools that require explicit opt-in."""
    ensure_builtin_tool_metadata()
    return [
        name
        for name, meta in dict.items(TOOL_METADATA)
        if meta.security_level == SecurityLevel.SENSITIVE
    ]


def get_default_enabled_tools() -> Set[str]:
    """Get all built-in tools that are enabled by default."""
    ensure_builtin_tool_metadata()
    return {
        name
        for name, meta in dict.items(TOOL_METADATA)
        if meta.default_enabled
    }


def get_all_categories() -> List[str]:
    """Get all category names."""
    return [category.value for category in ToolCategory]


def get_category_tools_summary() -> Dict[str, List[str]]:
    """Get a summary of built-in tools by category."""
    by_category: Dict[str, List[str]] = {}
    ensure_builtin_tool_metadata()
    for name, meta in dict.items(TOOL_METADATA):
        by_category.setdefault(meta.category.value, []).append(name)
    return {
        category.value: by_category[category.value]
        for category in ToolCategory
        if category.value in by_category
    }


# MCP server tool metadata registry. Reload-survivable (#277): populated by
# core MCP loads, not by this package's own imports, so a tools-package
# reload storm must not empty it between the storm and the follow-up load.
MCP_SERVER_TOOL_METADATA: Dict[str, ToolMetadata] = (
    globals().get("MCP_SERVER_TOOL_METADATA", {})
)


def register_mcp_server_tool_metadata(
    tool_name: str,
    description: str,
    *,
    live: bool = True,
    enabled: bool = True,
    server_id: str = "",
    server_name: str = "",
    install_status: str = "",
) -> ToolMetadata:
    """Register metadata for an MCP server tool."""
    metadata = ToolMetadata(
        name=tool_name,
        category=ToolCategory.MCP_SERVER,
        security_level=SecurityLevel.MODERATE,
        description=description,
        default_enabled=False,
        live=live,
        enabled=enabled,
        metadata={
            "server_id": server_id,
            "server_name": server_name,
            "install_status": install_status,
        },
    )
    MCP_SERVER_TOOL_METADATA[tool_name] = metadata
    return metadata


def mcp_tool_surface_fields(tool_name: str) -> Dict[str, Any]:
    """Provenance + setup axis for a managed MCP tool, for REST/search surfaces.

    Returns ``server_id`` / ``server_name`` / ``display_name`` / ``auth_status``
    from the live MCP metadata registry so every surface (unified tools list,
    ``/tools/defaults``, tool search) badges MCP calls with their origin server
    the same way. ``auth_status`` maps the server's install status onto the
    shared credential-axis vocabulary; MCP tools have no credential provider, so
    callers leave ``auth_provider`` None. Returns ``{}`` for a non-MCP name.
    """
    from ..core.mcp_tool_names import (
        mcp_auth_status_for_install,
        mcp_tool_display_label,
        parse_mcp_tool_name,
    )

    meta = MCP_SERVER_TOOL_METADATA.get(tool_name)
    if meta is None:
        return {}
    extra = meta.metadata or {}
    server_id = str(extra.get("server_id") or "")
    server_name = str(extra.get("server_name") or "") or server_id
    install_status = str(extra.get("install_status") or "")
    parsed = parse_mcp_tool_name(tool_name)
    raw_tool = parsed[1] if parsed else tool_name
    return {
        "server_id": server_id,
        "server_name": server_name,
        "display_name": mcp_tool_display_label(
            server_id=server_id,
            server_name=server_name,
            tool_name=raw_tool,
        ),
        "auth_status": mcp_auth_status_for_install(install_status),
    }


def unregister_mcp_server_tool_metadata(tool_name: str) -> bool:
    """Unregister metadata for an MCP server tool."""
    if tool_name in MCP_SERVER_TOOL_METADATA:
        del MCP_SERVER_TOOL_METADATA[tool_name]
        return True
    return False


def clear_mcp_server_tool_metadata() -> None:
    """Clear all MCP server tool metadata."""
    MCP_SERVER_TOOL_METADATA.clear()


# Custom tool metadata registry (separate from built-ins). Reload-survivable
# (#277) for the same reason as the MCP registry above.
CUSTOM_TOOL_METADATA: Dict[str, ToolMetadata] = (
    globals().get("CUSTOM_TOOL_METADATA", {})
)


def register_custom_tool_metadata(
    tool_id: str,
    description: str,
    security_level: SecurityLevel = SecurityLevel.MODERATE,
) -> ToolMetadata:
    """
    Register metadata for a custom tool.

    Args:
        tool_id: Unique identifier for the custom tool
        description: Tool description
        security_level: Security level for the tool

    Returns:
        The created ToolMetadata
    """
    metadata = ToolMetadata(
        name=tool_id,
        category=ToolCategory.CUSTOM,
        security_level=security_level,
        description=description,
        default_enabled=False,
    )
    CUSTOM_TOOL_METADATA[tool_id] = metadata
    return metadata


def unregister_custom_tool_metadata(tool_id: str) -> bool:
    """
    Unregister metadata for a custom tool.

    Args:
        tool_id: The tool ID to unregister

    Returns:
        True if tool was unregistered, False if not found
    """
    if tool_id in CUSTOM_TOOL_METADATA:
        del CUSTOM_TOOL_METADATA[tool_id]
        return True
    return False


def clear_custom_tool_metadata() -> None:
    """Clear all custom tool metadata."""
    CUSTOM_TOOL_METADATA.clear()


def get_all_tool_metadata(tool_name: str) -> Optional[ToolMetadata]:
    """
    Get metadata for any tool (built-in, MCP server, or custom).

    Args:
        tool_name: Name/ID of the tool

    Returns:
        ToolMetadata if found, None otherwise
    """
    builtin = get_tool_metadata(tool_name)
    if builtin is not None:
        return builtin
    if tool_name in MCP_SERVER_TOOL_METADATA:
        return MCP_SERVER_TOOL_METADATA[tool_name]
    return CUSTOM_TOOL_METADATA.get(tool_name)


_EMPTY_INTEGRATION_GROUPING: Dict[str, Optional[str]] = {
    "group": None,
    "group_label": None,
    "service": None,
    "service_label": None,
}


def integration_grouping_fields(
    tool_name: str,
    category: "ToolCategory | str | None",
) -> Dict[str, Optional[str]]:
    """Two-level grouping fields for a UI tool payload.

    Returns ``{group, group_label, service, service_label}`` for an integration
    tool (so the tool menus can nest functional group -> service -> tool), or all
    ``None`` for every other category. Callers spread this into their payload
    dict beside ``category``; non-integration tools stay single-level.
    """
    cat = category.value if isinstance(category, ToolCategory) else category
    if cat != ToolCategory.INTEGRATIONS.value:
        return dict(_EMPTY_INTEGRATION_GROUPING)
    grouping = get_integration_grouping(tool_name)
    if not grouping:
        return dict(_EMPTY_INTEGRATION_GROUPING)
    return {
        "group": grouping["group"],
        "group_label": grouping["group_label"],
        "service": grouping["service"],
        "service_label": grouping["service_label"],
    }
