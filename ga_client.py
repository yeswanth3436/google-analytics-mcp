#!/usr/bin/env python3
"""Shared infrastructure for the Google Analytics (GA4) MCP server.

Centralizes:
  * loading OAuth credentials from the local .env file,
  * building (and caching) the GA4 Data and Admin API clients,
  * property-id normalization,
  * actionable error formatting.

GA4 needs only an OAuth client + your login (no developer token), so the
credential surface is smaller than the Google Ads server.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, List, Optional

from dotenv import load_dotenv

# Load .env sitting next to this file, regardless of process CWD.
load_dotenv(Path(__file__).resolve().parent / ".env")

# Read-only scope is enough for reporting + admin reads.
SCOPES = [
    "https://www.googleapis.com/auth/analytics.readonly",  # run reports + read config
    "https://www.googleapis.com/auth/analytics.edit",  # create/update config (write tools)
    "https://www.googleapis.com/auth/analytics.manage.users.readonly",  # read access bindings
]
TOKEN_URI = "https://oauth2.googleapis.com/token"

# Environment variable names (single source of truth)
ENV_CLIENT_ID = "GOOGLE_ANALYTICS_CLIENT_ID"
ENV_CLIENT_SECRET = "GOOGLE_ANALYTICS_CLIENT_SECRET"
ENV_REFRESH_TOKEN = "GOOGLE_ANALYTICS_REFRESH_TOKEN"
ENV_DEFAULT_PROPERTY_ID = "GOOGLE_ANALYTICS_DEFAULT_PROPERTY_ID"

REQUIRED_VARS = (ENV_CLIENT_ID, ENV_CLIENT_SECRET, ENV_REFRESH_TOKEN)

# Module-level caches for the clients.
_DATA_CLIENT: Any = None
_ADMIN_CLIENT: Any = None
_ALPHA_DATA_CLIENT: Any = None
_ALPHA_ADMIN_CLIENT: Any = None


class ConfigError(Exception):
    """Raised when required credentials are missing or malformed."""


# ----------------------------------------------------------------------------
# Property id helpers
# ----------------------------------------------------------------------------
def normalize_property_id(property_id: Optional[str]) -> str:
    """Return a bare numeric GA4 property id.

    Accepts '123456789', 'properties/123456789', or with stray spaces.
    """
    if property_id is None:
        raise ConfigError(
            "No property_id provided and no GOOGLE_ANALYTICS_DEFAULT_PROPERTY_ID "
            "set. Pass property_id (the numeric GA4 property id, e.g. 123456789). "
            "Find it in GA4 under Admin -> Property Settings -> Property ID."
        )
    digits = "".join(ch for ch in str(property_id) if ch.isdigit())
    if not digits:
        raise ConfigError(
            f"Invalid property_id '{property_id}'. Expected a numeric GA4 "
            "property id like '123456789'."
        )
    return digits


def resolve_property_id(property_id: Optional[str]) -> str:
    """Use the supplied id, else fall back to the env default."""
    return normalize_property_id(
        property_id or os.environ.get(ENV_DEFAULT_PROPERTY_ID)
    )


def property_resource(property_id: Optional[str]) -> str:
    """Return 'properties/<id>' for API requests."""
    return f"properties/{resolve_property_id(property_id)}"


# ----------------------------------------------------------------------------
# Credentials + clients
# ----------------------------------------------------------------------------
def _build_credentials() -> Any:
    """Construct OAuth user credentials from environment variables."""
    missing = [name for name in REQUIRED_VARS if not os.environ.get(name)]
    if missing:
        raise ConfigError(
            "Missing Google Analytics credentials: "
            + ", ".join(missing)
            + ".\nSet them in the .env file next to the server. Get an OAuth "
            "client id/secret from Google Cloud Console, then a refresh token "
            "by running:  python get_refresh_token.py"
        )

    try:
        from google.oauth2.credentials import Credentials
    except ImportError as exc:  # pragma: no cover
        raise ConfigError(
            "The 'google-auth' package is not installed. Run: "
            "pip install -r requirements.txt"
        ) from exc

    return Credentials(
        token=None,
        refresh_token=os.environ[ENV_REFRESH_TOKEN],
        client_id=os.environ[ENV_CLIENT_ID],
        client_secret=os.environ[ENV_CLIENT_SECRET],
        token_uri=TOKEN_URI,
        scopes=SCOPES,
    )


def get_data_client(force_reload: bool = False) -> Any:
    """Return a cached GA4 Data API client (BetaAnalyticsDataClient)."""
    global _DATA_CLIENT
    if _DATA_CLIENT is not None and not force_reload:
        return _DATA_CLIENT
    try:
        from google.analytics.data_v1beta import BetaAnalyticsDataClient
    except ImportError as exc:  # pragma: no cover
        raise ConfigError(
            "The 'google-analytics-data' package is not installed. Run: "
            "pip install -r requirements.txt"
        ) from exc
    _DATA_CLIENT = BetaAnalyticsDataClient(credentials=_build_credentials())
    return _DATA_CLIENT


def get_admin_client(force_reload: bool = False) -> Any:
    """Return a cached GA4 Admin API client (AnalyticsAdminServiceClient)."""
    global _ADMIN_CLIENT
    if _ADMIN_CLIENT is not None and not force_reload:
        return _ADMIN_CLIENT
    try:
        from google.analytics.admin_v1beta import AnalyticsAdminServiceClient
    except ImportError as exc:  # pragma: no cover
        raise ConfigError(
            "The 'google-analytics-admin' package is not installed. Run: "
            "pip install -r requirements.txt"
        ) from exc
    _ADMIN_CLIENT = AnalyticsAdminServiceClient(credentials=_build_credentials())
    return _ADMIN_CLIENT


def get_alpha_data_client(force_reload: bool = False) -> Any:
    """Return a cached GA4 Data API *alpha* client (for funnel reports)."""
    global _ALPHA_DATA_CLIENT
    if _ALPHA_DATA_CLIENT is not None and not force_reload:
        return _ALPHA_DATA_CLIENT
    try:
        from google.analytics.data_v1alpha import AlphaAnalyticsDataClient
    except ImportError as exc:  # pragma: no cover
        raise ConfigError(
            "The 'google-analytics-data' package is not installed. Run: "
            "pip install -r requirements.txt"
        ) from exc
    _ALPHA_DATA_CLIENT = AlphaAnalyticsDataClient(credentials=_build_credentials())
    return _ALPHA_DATA_CLIENT


def get_alpha_admin_client(force_reload: bool = False) -> Any:
    """Return a cached GA4 Admin API *alpha* client (for audiences)."""
    global _ALPHA_ADMIN_CLIENT
    if _ALPHA_ADMIN_CLIENT is not None and not force_reload:
        return _ALPHA_ADMIN_CLIENT
    try:
        from google.analytics.admin_v1alpha import AnalyticsAdminServiceClient
    except ImportError as exc:  # pragma: no cover
        raise ConfigError(
            "The 'google-analytics-admin' package is not installed. Run: "
            "pip install -r requirements.txt"
        ) from exc
    _ALPHA_ADMIN_CLIENT = AnalyticsAdminServiceClient(credentials=_build_credentials())
    return _ALPHA_ADMIN_CLIENT


# ----------------------------------------------------------------------------
# Error formatting
# ----------------------------------------------------------------------------
def format_ga_error(exc: Exception) -> str:
    """Turn any exception into a concise, actionable error string."""
    if isinstance(exc, ConfigError):
        return f"Configuration error: {exc}"

    name = type(exc).__name__
    text = str(exc)

    # Bad/expired refresh token surfaces from the google-auth layer.
    if "invalid_grant" in text or name == "RefreshError":
        return (
            "Authentication failed (invalid_grant). Your refresh token is "
            "missing, expired, or revoked. Re-run: python get_refresh_token.py"
        )

    # google.api_core.exceptions carry a gRPC/HTTP status + message.
    try:
        from google.api_core import exceptions as gexc

        if isinstance(exc, gexc.PermissionDenied):
            return (
                "Permission denied: the logged-in Google account does not have "
                "access to this GA4 property, or the Analytics APIs are not "
                "enabled for your Cloud project. "
                f"Details: {text}"
            )
        if isinstance(exc, gexc.NotFound):
            return f"Not found: check the property_id is correct. Details: {text}"
        if isinstance(exc, gexc.InvalidArgument):
            return (
                "Invalid request: check your dimension/metric names and date "
                f"formats (use 'YYYY-MM-DD' or 'NdaysAgo'). Details: {text}"
            )
        if isinstance(exc, gexc.Unauthenticated):
            return (
                "Unauthenticated: credentials were rejected. Re-run "
                "python get_refresh_token.py to refresh your login."
            )
        if isinstance(exc, gexc.ResourceExhausted):
            return "Rate limit / quota exceeded. Wait and try again."
        if isinstance(exc, gexc.GoogleAPICallError):
            return f"Google Analytics API error: {text}"
    except ImportError:
        pass

    return f"Error: {name}: {text}"


# Convenience used by tools to coerce protobuf string-enums etc. to plain values.
def _value_list(values: Any) -> List[str]:
    """Extract .value from a repeated DimensionValue/MetricValue field."""
    return [getattr(v, "value", "") for v in values]
