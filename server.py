#!/usr/bin/env python3
"""Google Analytics (GA4) MCP server.

Exposes the GA4 Data API (reports, realtime, metadata) and the GA4 Admin API
(accounts, properties, data streams) to MCP clients as read-only tools.
Authentication is OAuth2 loaded from the local .env file; once you log in via
get_refresh_token.py and fill in .env, every tool works against the GA4
properties your Google login can access.

Run locally over stdio:
    python server.py

The google-analytics clients are synchronous (gRPC), so each tool runs the
blocking call in a worker thread via asyncio.to_thread.
"""

from __future__ import annotations

import asyncio
import json
from enum import Enum
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, ConfigDict, Field
from mcp.server.fastmcp import FastMCP

from ga_client import (
    ConfigError,
    format_ga_error,
    get_admin_client,
    get_alpha_admin_client,
    get_alpha_data_client,
    get_data_client,
    property_resource,
    resolve_property_id,
)
from ga_helpers import (
    FilterCondition,
    build_filter_expression,
    chart_to_png,
    export_rows,
)

mcp = FastMCP("google_analytics_mcp")


# ---------------------------------------------------------------------------
# Shared enums / formatting helpers
# ---------------------------------------------------------------------------
class ResponseFormat(str, Enum):
    MARKDOWN = "markdown"
    JSON = "json"


class FilterLogic(str, Enum):
    AND = "AND"
    OR = "OR"


def _json(obj: Any) -> str:
    return json.dumps(obj, indent=2, default=str)


def _records_md(records: List[Dict[str, Any]], title: str) -> str:
    """Render a list of flat-ish dicts as a compact Markdown list."""
    if not records:
        return f"# {title}\n\nNo results."
    lines = [f"# {title}", "", f"{len(records)} result(s).", ""]
    for i, rec in enumerate(records, 1):
        lines.append(f"## {i}")
        for key, value in rec.items():
            lines.append(f"- **{key}**: {value}")
        lines.append("")
    return "\n".join(lines)


def _rows_md_table(rows: List[Dict[str, Any]], headers: List[str], title: str) -> str:
    """Render report rows as a Markdown table."""
    if not rows:
        return f"# {title}\n\nNo rows for the selected range / query."
    lines = [
        f"# {title}",
        "",
        "| " + " | ".join(headers) + " |",
        "|" + "|".join(["---"] * len(headers)) + "|",
    ]
    for row in rows:
        lines.append("| " + " | ".join(str(row.get(h, "")) for h in headers) + " |")
    return "\n".join(lines)


def _report_to_rows(response: Any) -> tuple[List[Dict[str, Any]], List[str]]:
    """Convert a (realtime) report response into flat rows + ordered headers."""
    dim_headers = [h.name for h in response.dimension_headers]
    met_headers = [h.name for h in response.metric_headers]
    headers = dim_headers + met_headers
    rows: List[Dict[str, Any]] = []
    for r in response.rows:
        row: Dict[str, Any] = {}
        for name, dv in zip(dim_headers, r.dimension_values):
            row[name] = dv.value
        for name, mv in zip(met_headers, r.metric_values):
            row[name] = mv.value
        rows.append(row)
    return rows, headers


def _response_metadata(response: Any) -> Dict[str, Any]:
    """Extract useful metadata (currency, timezone, sampling) from a response."""
    md = getattr(response, "metadata", None)
    if md is None:
        return {}
    return {
        "currency_code": getattr(md, "currency_code", "") or None,
        "time_zone": getattr(md, "time_zone", "") or None,
        "data_loss_from_other_row": bool(getattr(md, "data_loss_from_other_row", False)),
        "subject_to_thresholding": bool(getattr(md, "subject_to_thresholding", False)),
        "sampled": bool(getattr(md, "sampling_metadatas", [])),
    }


def _core_run_report(
    *,
    property_id: Optional[str],
    metrics: List[str],
    dimensions: List[str],
    start_date: str,
    end_date: str,
    dim_filters: Optional[List[FilterCondition]] = None,
    met_filters: Optional[List[FilterCondition]] = None,
    order_by_metric: Optional[str] = None,
    order_by_dimension: Optional[str] = None,
    order_desc: bool = True,
    filter_logic: str = "AND",
    include_totals: bool = False,
    limit: int = 50,
    offset: int = 0,
) -> Dict[str, Any]:
    """Build + run a core RunReportRequest. Shared by run_report and presets.

    Runs synchronously; callers wrap it in asyncio.to_thread.
    """
    from google.analytics.data_v1beta.types import (
        DateRange,
        Dimension,
        Metric,
        MetricAggregation,
        OrderBy,
        RunReportRequest,
    )

    request = RunReportRequest(
        property=property_resource(property_id),
        dimensions=[Dimension(name=d) for d in dimensions],
        metrics=[Metric(name=m) for m in metrics],
        date_ranges=[DateRange(start_date=start_date, end_date=end_date)],
        limit=limit,
        offset=offset,
    )
    dim_expr = build_filter_expression(dim_filters, combine=filter_logic)
    if dim_expr is not None:
        request.dimension_filter = dim_expr
    met_expr = build_filter_expression(met_filters, combine=filter_logic)
    if met_expr is not None:
        request.metric_filter = met_expr
    if order_by_metric:
        request.order_bys = [
            OrderBy(
                metric=OrderBy.MetricOrderBy(metric_name=order_by_metric),
                desc=order_desc,
            )
        ]
    elif order_by_dimension:
        request.order_bys = [
            OrderBy(
                dimension=OrderBy.DimensionOrderBy(dimension_name=order_by_dimension),
                desc=order_desc,
            )
        ]
    if include_totals:
        request.metric_aggregations = [
            MetricAggregation.TOTAL,
            MetricAggregation.MINIMUM,
            MetricAggregation.MAXIMUM,
        ]

    response = get_data_client().run_report(request)
    rows, headers = _report_to_rows(response)

    if include_totals and getattr(response, "totals", None):
        dim_headers = [h.name for h in response.dimension_headers]
        met_headers = [h.name for h in response.metric_headers]
        totals_row = {h: "" for h in dim_headers}
        if dim_headers:
            totals_row[dim_headers[0]] = "— TOTAL —"
        for name, mv in zip(met_headers, response.totals[0].metric_values):
            totals_row[name] = mv.value
        rows.append(totals_row)

    return {
        "rows": rows,
        "headers": headers,
        "row_count": getattr(response, "row_count", len(rows)),
        "metadata": _response_metadata(response),
    }


# ===========================================================================
# ADMIN TOOLS (read)
# ===========================================================================
class AccountSummariesInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    response_format: ResponseFormat = Field(default=ResponseFormat.MARKDOWN)


@mcp.tool(
    name="ga4_list_account_summaries",
    annotations={
        "title": "List GA4 accounts & properties",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def ga4_list_account_summaries(params: AccountSummariesInput) -> str:
    """List all GA4 accounts the login can access, each with its properties.

    Call this first to discover property IDs (used as 'property_id' elsewhere).

    Args:
        params (AccountSummariesInput): response_format only.

    Returns:
        str: One entry per account with 'account' (accounts/<id>),
             'account_display_name', and a 'properties' list where each item has
             'property_id' (numeric), 'property' (properties/<id>) and
             'display_name'.
    """
    def _call() -> List[Dict[str, Any]]:
        admin = get_admin_client()
        out: List[Dict[str, Any]] = []
        for summary in admin.list_account_summaries():
            props = [
                {
                    "property_id": p.property.split("/")[-1],
                    "property": p.property,
                    "display_name": p.display_name,
                }
                for p in summary.property_summaries
            ]
            out.append(
                {
                    "account": summary.account,
                    "account_display_name": summary.display_name,
                    "properties": props,
                }
            )
        return out

    try:
        data = await asyncio.to_thread(_call)
        if params.response_format == ResponseFormat.JSON:
            return _json({"count": len(data), "accounts": data})
        if not data:
            return "# GA4 accounts\n\nNo accounts accessible to this login."
        lines = ["# GA4 accounts & properties", ""]
        for acct in data:
            lines.append(f"## {acct['account_display_name']} ({acct['account']})")
            if not acct["properties"]:
                lines.append("- (no properties)")
            for p in acct["properties"]:
                lines.append(
                    f"- {p['display_name']} — property_id **{p['property_id']}**"
                )
            lines.append("")
        return "\n".join(lines)
    except Exception as exc:  # noqa: BLE001
        return format_ga_error(exc)


class ListPropertiesInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    account_id: str = Field(
        ..., description="Numeric GA4 account id (e.g. '123456') to list properties for"
    )
    response_format: ResponseFormat = Field(default=ResponseFormat.MARKDOWN)


@mcp.tool(
    name="ga4_list_properties",
    annotations={
        "title": "List properties in an account",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def ga4_list_properties(params: ListPropertiesInput) -> str:
    """List GA4 properties under a given account, with metadata.

    Args:
        params (ListPropertiesInput): account_id (numeric), response_format.

    Returns:
        str: Each entry has property_id, display_name, property_type, time_zone,
             currency_code and create_time.
    """
    def _call() -> List[Dict[str, Any]]:
        from google.analytics.admin_v1beta.types import ListPropertiesRequest

        account_id = "".join(ch for ch in params.account_id if ch.isdigit())
        admin = get_admin_client()
        request = ListPropertiesRequest(filter=f"parent:accounts/{account_id}")
        out: List[Dict[str, Any]] = []
        for prop in admin.list_properties(request=request):
            out.append(
                {
                    "property_id": prop.name.split("/")[-1],
                    "display_name": prop.display_name,
                    "property_type": prop.property_type.name
                    if hasattr(prop.property_type, "name")
                    else str(prop.property_type),
                    "time_zone": prop.time_zone,
                    "currency_code": prop.currency_code,
                    "create_time": prop.create_time,
                }
            )
        return out

    try:
        data = await asyncio.to_thread(_call)
        if params.response_format == ResponseFormat.JSON:
            return _json({"count": len(data), "properties": data})
        return _records_md(data, f"Properties in account {params.account_id}")
    except Exception as exc:  # noqa: BLE001
        return format_ga_error(exc)


class ListDataStreamsInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    property_id: Optional[str] = Field(
        default=None, description="Numeric GA4 property id (defaults to env default)"
    )
    response_format: ResponseFormat = Field(default=ResponseFormat.MARKDOWN)


@mcp.tool(
    name="ga4_list_data_streams",
    annotations={
        "title": "List data streams for a property",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def ga4_list_data_streams(params: ListDataStreamsInput) -> str:
    """List data streams (web / iOS / Android) for a GA4 property.

    Useful to find the web stream's measurement ID (G-XXXXXXX).

    Args:
        params (ListDataStreamsInput): property_id, response_format.

    Returns:
        str: Each entry has stream_id, display_name, type, and type-specific
             details (measurement_id + default_uri for web; package/bundle +
             firebase_app_id for apps).
    """
    def _call() -> List[Dict[str, Any]]:
        admin = get_admin_client()
        parent = property_resource(params.property_id)
        out: List[Dict[str, Any]] = []
        for stream in admin.list_data_streams(parent=parent):
            rec: Dict[str, Any] = {
                "stream_id": stream.name.split("/")[-1],
                "display_name": stream.display_name,
                "type": stream.type_.name
                if hasattr(stream.type_, "name")
                else str(stream.type_),
            }
            web = getattr(stream, "web_stream_data", None)
            if web and getattr(web, "measurement_id", ""):
                rec["measurement_id"] = web.measurement_id
                rec["default_uri"] = web.default_uri
            android = getattr(stream, "android_app_stream_data", None)
            if android and getattr(android, "package_name", ""):
                rec["package_name"] = android.package_name
                rec["firebase_app_id"] = android.firebase_app_id
            ios = getattr(stream, "ios_app_stream_data", None)
            if ios and getattr(ios, "bundle_id", ""):
                rec["bundle_id"] = ios.bundle_id
                rec["firebase_app_id"] = ios.firebase_app_id
            out.append(rec)
        return out

    try:
        data = await asyncio.to_thread(_call)
        if params.response_format == ResponseFormat.JSON:
            return _json({"count": len(data), "data_streams": data})
        return _records_md(data, "Data streams")
    except Exception as exc:  # noqa: BLE001
        return format_ga_error(exc)


# ===========================================================================
# DATA / REPORTING TOOLS (read)
# ===========================================================================
class RunReportInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    property_id: Optional[str] = Field(
        default=None, description="Numeric GA4 property id (defaults to env default)"
    )
    metrics: List[str] = Field(
        default_factory=lambda: ["activeUsers", "sessions", "screenPageViews"],
        description="GA4 metric API names, e.g. ['activeUsers','sessions','conversions']",
        min_length=1,
        max_length=10,
    )
    dimensions: List[str] = Field(
        default_factory=lambda: ["date"],
        description="GA4 dimension API names, e.g. ['date','country','deviceCategory']",
        max_length=9,
    )
    start_date: str = Field(
        default="28daysAgo",
        description="Start date: 'YYYY-MM-DD', 'NdaysAgo', 'today' or 'yesterday'",
    )
    end_date: str = Field(default="today", description="End date (same formats)")
    order_by_metric: Optional[str] = Field(
        default=None, description="Metric name to sort by"
    )
    order_by_dimension: Optional[str] = Field(
        default=None, description="Dimension name to sort by (ignored if order_by_metric is set)"
    )
    order_desc: bool = Field(default=True, description="Sort descending (False = ascending)")
    dimension_filters: List[FilterCondition] = Field(
        default_factory=list,
        description="Filters on dimensions (e.g. country EXACT 'India'). Each supports "
        "negate=True and BETWEEN; combined per 'filter_logic'.",
    )
    metric_filters: List[FilterCondition] = Field(
        default_factory=list,
        description="Filters on metrics (e.g. sessions GREATER_THAN '100', or BETWEEN)",
    )
    filter_logic: FilterLogic = Field(
        default=FilterLogic.AND,
        description="How multiple filters combine: AND or OR",
    )
    include_totals: bool = Field(
        default=False, description="Append a totals row (also computes min/max)"
    )
    export_path: Optional[str] = Field(
        default=None,
        description="If set, also save results to this .csv or .xlsx file "
        "(relative names land in an exports/ folder next to the server)",
    )
    limit: int = Field(default=50, ge=1, le=10000)
    offset: int = Field(default=0, ge=0)
    response_format: ResponseFormat = Field(default=ResponseFormat.MARKDOWN)


@mcp.tool(
    name="ga4_run_report",
    annotations={
        "title": "Run a GA4 report",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def ga4_run_report(params: RunReportInput) -> str:
    """Run a core GA4 report: pick metrics, dimensions and a date range.

    This is the main reporting workhorse. Use ga4_get_metadata to discover valid
    metric/dimension names for a property.

    Args:
        params (RunReportInput): property_id, metrics, dimensions, start_date,
            end_date, order_by_metric, limit, offset, response_format.

    Returns:
        str: A Markdown table (or JSON) with one column per dimension then per
             metric, plus a 'row_count' total in JSON mode.
    """
    def _call() -> Dict[str, Any]:
        result = _core_run_report(
            property_id=params.property_id,
            metrics=params.metrics,
            dimensions=params.dimensions,
            start_date=params.start_date,
            end_date=params.end_date,
            dim_filters=params.dimension_filters,
            met_filters=params.metric_filters,
            order_by_metric=params.order_by_metric,
            order_by_dimension=params.order_by_dimension,
            order_desc=params.order_desc,
            filter_logic=params.filter_logic.value,
            include_totals=params.include_totals,
            limit=params.limit,
            offset=params.offset,
        )
        if params.export_path:
            result["exported_to"] = export_rows(
                result["rows"], result["headers"], params.export_path
            )
        return result

    try:
        result = await asyncio.to_thread(_call)
        if params.response_format == ResponseFormat.JSON:
            return _json(result)
        title = f"GA4 report ({params.start_date} → {params.end_date})"
        out = _rows_md_table(result["rows"], result["headers"], title)
        meta = result.get("metadata") or {}
        notes = []
        if meta.get("currency_code"):
            notes.append(f"currency {meta['currency_code']}")
        if meta.get("time_zone"):
            notes.append(f"tz {meta['time_zone']}")
        if meta.get("sampled"):
            notes.append("⚠ sampled data")
        if meta.get("subject_to_thresholding"):
            notes.append("⚠ thresholded")
        if notes:
            out += f"\n\n_{' · '.join(notes)}_"
        if result.get("exported_to"):
            out += f"\n\n_Saved to: {result['exported_to']}_"
        return out
    except Exception as exc:  # noqa: BLE001
        return format_ga_error(exc)


class RunRealtimeInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    property_id: Optional[str] = Field(default=None, description="Numeric GA4 property id")
    metrics: List[str] = Field(
        default_factory=lambda: ["activeUsers"],
        description="Realtime metric names, e.g. ['activeUsers','screenPageViews']",
        min_length=1,
        max_length=10,
    )
    dimensions: List[str] = Field(
        default_factory=list,
        description="Realtime dimension names, e.g. ['country','unifiedScreenName','deviceCategory']",
        max_length=9,
    )
    limit: int = Field(default=50, ge=1, le=10000)
    response_format: ResponseFormat = Field(default=ResponseFormat.MARKDOWN)


@mcp.tool(
    name="ga4_run_realtime_report",
    annotations={
        "title": "Run a GA4 realtime report",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def ga4_run_realtime_report(params: RunRealtimeInput) -> str:
    """Run a GA4 realtime report (last ~30 minutes; no date range).

    Args:
        params (RunRealtimeInput): property_id, metrics, dimensions, limit,
            response_format.

    Returns:
        str: A Markdown table (or JSON) of current activity, one column per
             dimension then per metric.
    """
    def _call() -> Dict[str, Any]:
        from google.analytics.data_v1beta.types import (
            Dimension,
            Metric,
            RunRealtimeReportRequest,
        )

        request = RunRealtimeReportRequest(
            property=property_resource(params.property_id),
            dimensions=[Dimension(name=d) for d in params.dimensions],
            metrics=[Metric(name=m) for m in params.metrics],
            limit=params.limit,
        )
        data = get_data_client()
        response = data.run_realtime_report(request)
        rows, headers = _report_to_rows(response)
        return {"rows": rows, "headers": headers}

    try:
        result = await asyncio.to_thread(_call)
        if params.response_format == ResponseFormat.JSON:
            return _json(result)
        return _rows_md_table(result["rows"], result["headers"], "GA4 realtime")
    except Exception as exc:  # noqa: BLE001
        return format_ga_error(exc)


class GetMetadataInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    property_id: Optional[str] = Field(default=None, description="Numeric GA4 property id")
    filter_text: Optional[str] = Field(
        default=None,
        description="Optional case-insensitive substring to filter metric/dimension names",
    )
    limit: int = Field(default=200, ge=1, le=1000)
    response_format: ResponseFormat = Field(default=ResponseFormat.MARKDOWN)


@mcp.tool(
    name="ga4_get_metadata",
    annotations={
        "title": "List available metrics & dimensions",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def ga4_get_metadata(params: GetMetadataInput) -> str:
    """List the metrics and dimensions available for a GA4 property.

    Use this to discover valid names (including custom dimensions/metrics) before
    calling ga4_run_report.

    Args:
        params (GetMetadataInput): property_id, filter_text, limit, response_format.

    Returns:
        str: Two lists — 'dimensions' and 'metrics' — each item with api_name,
             ui_name and description.
    """
    def _call() -> Dict[str, List[Dict[str, str]]]:
        from google.analytics.data_v1beta.types import GetMetadataRequest

        data = get_data_client()
        name = f"{property_resource(params.property_id)}/metadata"
        metadata = data.get_metadata(GetMetadataRequest(name=name))
        needle = (params.filter_text or "").lower()

        def _match(api_name: str, ui_name: str) -> bool:
            if not needle:
                return True
            return needle in api_name.lower() or needle in ui_name.lower()

        dims = [
            {"api_name": d.api_name, "ui_name": d.ui_name, "description": d.description}
            for d in metadata.dimensions
            if _match(d.api_name, d.ui_name)
        ][: params.limit]
        mets = [
            {
                "api_name": m.api_name,
                "ui_name": m.ui_name,
                "description": m.description,
                "type": m.type_.name if hasattr(m.type_, "name") else str(m.type_),
            }
            for m in metadata.metrics
            if _match(m.api_name, m.ui_name)
        ][: params.limit]
        return {"dimensions": dims, "metrics": mets}

    try:
        result = await asyncio.to_thread(_call)
        if params.response_format == ResponseFormat.JSON:
            return _json(result)
        lines = ["# GA4 available fields", ""]
        lines.append(f"## Dimensions ({len(result['dimensions'])})")
        for d in result["dimensions"]:
            lines.append(f"- **{d['api_name']}** — {d['ui_name']}: {d['description']}")
        lines.append("")
        lines.append(f"## Metrics ({len(result['metrics'])})")
        for m in result["metrics"]:
            lines.append(f"- **{m['api_name']}** — {m['ui_name']}: {m['description']}")
        return "\n".join(lines)
    except Exception as exc:  # noqa: BLE001
        return format_ga_error(exc)


# ---------------------------------------------------------------------------
# Shared enums / input models for the tools below
# ---------------------------------------------------------------------------
class TimeGranularity(str, Enum):
    DAILY = "DAILY"
    WEEKLY = "WEEKLY"
    MONTHLY = "MONTHLY"


class PropertyOnlyInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    property_id: Optional[str] = Field(default=None, description="Numeric GA4 property id")
    response_format: ResponseFormat = Field(default=ResponseFormat.MARKDOWN)


class PresetInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    property_id: Optional[str] = Field(default=None, description="Numeric GA4 property id")
    start_date: str = Field(default="28daysAgo", description="Start date ('YYYY-MM-DD' or 'NdaysAgo')")
    end_date: str = Field(default="today", description="End date")
    limit: int = Field(default=20, ge=1, le=1000)
    response_format: ResponseFormat = Field(default=ResponseFormat.MARKDOWN)


_RO = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": True,
}


# ===========================================================================
# PERIOD COMPARISON
# ===========================================================================
class ComparePeriodsInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    property_id: Optional[str] = Field(default=None, description="Numeric GA4 property id")
    metrics: List[str] = Field(
        default_factory=lambda: ["activeUsers", "sessions"],
        description="Metrics to compare", min_length=1, max_length=10,
    )
    dimensions: List[str] = Field(
        default_factory=list,
        description="Optional breakdown dimensions; omit to compare account totals",
        max_length=7,
    )
    current_start: str = Field(default="28daysAgo", description="Current period start")
    current_end: str = Field(default="today", description="Current period end")
    previous_start: str = Field(default="56daysAgo", description="Previous period start")
    previous_end: str = Field(default="29daysAgo", description="Previous period end")
    limit: int = Field(default=50, ge=1, le=10000)
    response_format: ResponseFormat = Field(default=ResponseFormat.MARKDOWN)


@mcp.tool(name="ga4_compare_periods", annotations={"title": "Compare two date ranges", **_RO})
async def ga4_compare_periods(params: ComparePeriodsInput) -> str:
    """Compare metrics between a current and a previous period, with % change.

    Args:
        params (ComparePeriodsInput): property_id, metrics, optional dimensions,
            current/previous start+end dates, limit, response_format.

    Returns:
        str: For each row (or account totals) and metric: current value,
             previous value, delta and percent change.
    """
    def _call() -> Dict[str, Any]:
        cur = _core_run_report(
            property_id=params.property_id, metrics=params.metrics,
            dimensions=params.dimensions, start_date=params.current_start,
            end_date=params.current_end, limit=params.limit,
        )
        prev = _core_run_report(
            property_id=params.property_id, metrics=params.metrics,
            dimensions=params.dimensions, start_date=params.previous_start,
            end_date=params.previous_end, limit=params.limit,
        )

        def key(row: Dict[str, Any]) -> tuple:
            return tuple(row.get(d, "") for d in params.dimensions)

        def num(v: Any) -> float:
            try:
                return float(v)
            except (TypeError, ValueError):
                return 0.0

        prev_map = {key(r): r for r in prev["rows"]}
        rows: List[Dict[str, Any]] = []
        for r in cur["rows"]:
            p = prev_map.get(key(r), {})
            rec: Dict[str, Any] = {d: r.get(d, "") for d in params.dimensions}
            for m in params.metrics:
                c = num(r.get(m))
                pv = num(p.get(m))
                rec[m] = c
                rec[f"{m} (prev)"] = pv
                rec[f"{m} delta"] = round(c - pv, 4)
                rec[f"{m} %"] = round((c - pv) / pv * 100, 2) if pv else None
            rows.append(rec)
        headers = list(params.dimensions)
        for m in params.metrics:
            headers += [m, f"{m} (prev)", f"{m} delta", f"{m} %"]
        return {"rows": rows, "headers": headers}

    try:
        result = await asyncio.to_thread(_call)
        if params.response_format == ResponseFormat.JSON:
            return _json(result)
        title = (
            f"Comparison: {params.current_start}→{params.current_end} "
            f"vs {params.previous_start}→{params.previous_end}"
        )
        return _rows_md_table(result["rows"], result["headers"], title)
    except Exception as exc:  # noqa: BLE001
        return format_ga_error(exc)


# ===========================================================================
# PIVOT / COHORT / FUNNEL / COMPATIBILITY
# ===========================================================================
class PivotReportInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    property_id: Optional[str] = Field(default=None, description="Numeric GA4 property id")
    metrics: List[str] = Field(
        default_factory=lambda: ["sessions"], min_length=1, max_length=10
    )
    row_dimensions: List[str] = Field(
        ..., description="Dimensions on the rows, e.g. ['country']", min_length=1, max_length=4
    )
    column_dimensions: List[str] = Field(
        ..., description="Dimensions pivoted into columns, e.g. ['deviceCategory']",
        min_length=1, max_length=4,
    )
    start_date: str = Field(default="28daysAgo")
    end_date: str = Field(default="today")
    limit: int = Field(default=50, ge=1, le=1000)
    response_format: ResponseFormat = Field(default=ResponseFormat.MARKDOWN)


@mcp.tool(name="ga4_run_pivot_report", annotations={"title": "Run a pivot report", **_RO})
async def ga4_run_pivot_report(params: PivotReportInput) -> str:
    """Run a GA4 pivot report (cross-tabulate dimensions).

    Args:
        params (PivotReportInput): property_id, metrics, row_dimensions,
            column_dimensions, start_date, end_date, limit, response_format.

    Returns:
        str: A table of the pivoted rows (one column per dimension then metric).
    """
    def _call() -> Dict[str, Any]:
        from google.analytics.data_v1beta.types import (
            DateRange, Dimension, Metric, Pivot, RunPivotReportRequest,
        )

        all_dims = list(params.row_dimensions) + list(params.column_dimensions)
        request = RunPivotReportRequest(
            property=property_resource(params.property_id),
            dimensions=[Dimension(name=d) for d in all_dims],
            metrics=[Metric(name=m) for m in params.metrics],
            date_ranges=[DateRange(start_date=params.start_date, end_date=params.end_date)],
            pivots=[
                Pivot(field_names=list(params.row_dimensions), limit=params.limit),
                Pivot(field_names=list(params.column_dimensions), limit=params.limit),
            ],
        )
        response = get_data_client().run_pivot_report(request)
        rows, headers = _report_to_rows(response)
        return {"rows": rows, "headers": headers}

    try:
        result = await asyncio.to_thread(_call)
        if params.response_format == ResponseFormat.JSON:
            return _json(result)
        return _rows_md_table(result["rows"], result["headers"], "GA4 pivot report")
    except Exception as exc:  # noqa: BLE001
        return format_ga_error(exc)


class CohortReportInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    property_id: Optional[str] = Field(default=None, description="Numeric GA4 property id")
    granularity: TimeGranularity = Field(default=TimeGranularity.WEEKLY)
    num_periods: int = Field(
        default=6, ge=1, le=12, description="Periods after acquisition to track"
    )
    cohort_start: str = Field(
        default="28daysAgo", description="Acquisition window start (firstSessionDate)"
    )
    cohort_end: str = Field(default="today", description="Acquisition window end")
    metric: str = Field(default="cohortActiveUsers", description="Cohort metric")
    response_format: ResponseFormat = Field(default=ResponseFormat.MARKDOWN)


@mcp.tool(name="ga4_run_cohort_report", annotations={"title": "Run a cohort retention report", **_RO})
async def ga4_run_cohort_report(params: CohortReportInput) -> str:
    """Run a GA4 cohort report (retention by acquisition cohort).

    Args:
        params (CohortReportInput): property_id, granularity, num_periods,
            cohort_start, cohort_end, metric, response_format.

    Returns:
        str: Rows of cohort × period with the cohort metric (e.g. active users).
    """
    def _call() -> Dict[str, Any]:
        from google.analytics.data_v1beta.types import (
            Cohort, CohortSpec, CohortsRange, DateRange, Dimension, Metric,
            RunReportRequest,
        )

        nth_dim = {
            "DAILY": "cohortNthDay",
            "WEEKLY": "cohortNthWeek",
            "MONTHLY": "cohortNthMonth",
        }[params.granularity.value]
        spec = CohortSpec(
            cohorts=[
                Cohort(
                    name="cohort",
                    dimension="firstSessionDate",
                    date_range=DateRange(
                        start_date=params.cohort_start, end_date=params.cohort_end
                    ),
                )
            ],
            cohorts_range=CohortsRange(
                granularity=getattr(CohortsRange.Granularity, params.granularity.value),
                start_offset=0,
                end_offset=params.num_periods,
            ),
        )
        request = RunReportRequest(
            property=property_resource(params.property_id),
            dimensions=[Dimension(name="cohort"), Dimension(name=nth_dim)],
            metrics=[Metric(name=params.metric)],
            cohort_spec=spec,
        )
        response = get_data_client().run_report(request)
        rows, headers = _report_to_rows(response)
        return {"rows": rows, "headers": headers}

    try:
        result = await asyncio.to_thread(_call)
        if params.response_format == ResponseFormat.JSON:
            return _json(result)
        return _rows_md_table(
            result["rows"], result["headers"],
            f"Cohort retention ({params.granularity.value})",
        )
    except Exception as exc:  # noqa: BLE001
        return format_ga_error(exc)


class FunnelStepInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    name: str = Field(..., description="Step label, e.g. 'Viewed product'", min_length=1)
    event_name: str = Field(
        ..., description="GA4 event name defining the step, e.g. 'view_item'", min_length=1
    )


class FunnelReportInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    property_id: Optional[str] = Field(default=None, description="Numeric GA4 property id")
    steps: List[FunnelStepInput] = Field(
        ..., description="Ordered funnel steps (each matched by event name)",
        min_length=2, max_length=10,
    )
    start_date: str = Field(default="28daysAgo")
    end_date: str = Field(default="today")
    response_format: ResponseFormat = Field(default=ResponseFormat.MARKDOWN)


@mcp.tool(name="ga4_run_funnel_report", annotations={"title": "Run a funnel report", **_RO})
async def ga4_run_funnel_report(params: FunnelReportInput) -> str:
    """Run a GA4 funnel report showing step-by-step completion / drop-off.

    Each step is matched by a GA4 event name (e.g. session_start → view_item →
    add_to_cart → purchase). Uses the GA4 Data API alpha client.

    Args:
        params (FunnelReportInput): property_id, steps, start_date, end_date,
            response_format.

    Returns:
        str: A table with each funnel step and its user/completion counts.
    """
    def _call() -> Dict[str, Any]:
        from google.analytics.data_v1alpha.types import (
            DateRange, Funnel, FunnelFieldFilter, FunnelFilterExpression,
            FunnelStep, RunFunnelReportRequest, StringFilter,
        )

        steps = []
        for step in params.steps:
            sfilter = StringFilter(
                match_type=StringFilter.MatchType.EXACT, value=step.event_name
            )
            field_filter = FunnelFieldFilter(field_name="eventName", string_filter=sfilter)
            expr = FunnelFilterExpression(funnel_field_filter=field_filter)
            steps.append(FunnelStep(name=step.name, filter_expression=expr))

        request = RunFunnelReportRequest(
            property=property_resource(params.property_id),
            date_ranges=[DateRange(start_date=params.start_date, end_date=params.end_date)],
            funnel=Funnel(steps=steps),
        )
        response = get_alpha_data_client().run_funnel_report(request)
        rows, headers = _report_to_rows(response.funnel_table)
        return {"rows": rows, "headers": headers}

    try:
        result = await asyncio.to_thread(_call)
        if params.response_format == ResponseFormat.JSON:
            return _json(result)
        return _rows_md_table(result["rows"], result["headers"], "GA4 funnel report")
    except Exception as exc:  # noqa: BLE001
        return format_ga_error(exc)


class CheckCompatibilityInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    property_id: Optional[str] = Field(default=None, description="Numeric GA4 property id")
    metrics: List[str] = Field(default_factory=list, max_length=10)
    dimensions: List[str] = Field(default_factory=list, max_length=10)
    response_format: ResponseFormat = Field(default=ResponseFormat.MARKDOWN)


@mcp.tool(name="ga4_check_compatibility", annotations={"title": "Check metric/dimension compatibility", **_RO})
async def ga4_check_compatibility(params: CheckCompatibilityInput) -> str:
    """Check which of the given metrics & dimensions can be queried together.

    Args:
        params (CheckCompatibilityInput): property_id, metrics, dimensions,
            response_format.

    Returns:
        str: Each metric/dimension with COMPATIBLE or INCOMPATIBLE status.
    """
    def _call() -> Dict[str, Any]:
        from google.analytics.data_v1beta.types import (
            CheckCompatibilityRequest, Dimension, Metric,
        )

        request = CheckCompatibilityRequest(
            property=property_resource(params.property_id),
            dimensions=[Dimension(name=d) for d in params.dimensions],
            metrics=[Metric(name=m) for m in params.metrics],
        )
        response = get_data_client().check_compatibility(request)
        dims = [
            {"api_name": c.dimension_metadata.api_name, "compatibility": c.compatibility.name}
            for c in response.dimension_compatibilities
        ]
        mets = [
            {"api_name": c.metric_metadata.api_name, "compatibility": c.compatibility.name}
            for c in response.metric_compatibilities
        ]
        return {"dimensions": dims, "metrics": mets}

    try:
        result = await asyncio.to_thread(_call)
        if params.response_format == ResponseFormat.JSON:
            return _json(result)
        lines = ["# Compatibility", "", "## Dimensions"]
        lines += [f"- {d['api_name']}: {d['compatibility']}" for d in result["dimensions"]] or ["- (none)"]
        lines += ["", "## Metrics"]
        lines += [f"- {m['api_name']}: {m['compatibility']}" for m in result["metrics"]] or ["- (none)"]
        return "\n".join(lines)
    except Exception as exc:  # noqa: BLE001
        return format_ga_error(exc)


# ===========================================================================
# PRESET SHORTCUTS
# ===========================================================================
@mcp.tool(name="ga4_top_pages", annotations={"title": "Top pages by views", **_RO})
async def ga4_top_pages(params: PresetInput) -> str:
    """Top pages by page views (preset of run_report).

    Returns: table of pagePath with screenPageViews and activeUsers.
    """
    def _call() -> Dict[str, Any]:
        return _core_run_report(
            property_id=params.property_id,
            metrics=["screenPageViews", "activeUsers"], dimensions=["pagePath"],
            start_date=params.start_date, end_date=params.end_date,
            order_by_metric="screenPageViews", limit=params.limit,
        )

    try:
        result = await asyncio.to_thread(_call)
        if params.response_format == ResponseFormat.JSON:
            return _json(result)
        return _rows_md_table(result["rows"], result["headers"], "Top pages")
    except Exception as exc:  # noqa: BLE001
        return format_ga_error(exc)


@mcp.tool(name="ga4_traffic_by_channel", annotations={"title": "Traffic by channel", **_RO})
async def ga4_traffic_by_channel(params: PresetInput) -> str:
    """Sessions and users by default channel group (preset of run_report).

    Returns: table of sessionDefaultChannelGroup with sessions and activeUsers.
    """
    def _call() -> Dict[str, Any]:
        return _core_run_report(
            property_id=params.property_id,
            metrics=["sessions", "activeUsers"],
            dimensions=["sessionDefaultChannelGroup"],
            start_date=params.start_date, end_date=params.end_date,
            order_by_metric="sessions", limit=params.limit,
        )

    try:
        result = await asyncio.to_thread(_call)
        if params.response_format == ResponseFormat.JSON:
            return _json(result)
        return _rows_md_table(result["rows"], result["headers"], "Traffic by channel")
    except Exception as exc:  # noqa: BLE001
        return format_ga_error(exc)


@mcp.tool(name="ga4_conversions_summary", annotations={"title": "Conversions by event", **_RO})
async def ga4_conversions_summary(params: PresetInput) -> str:
    """Conversions broken down by event name (preset of run_report).

    Note: some properties use 'keyEvents' instead of 'conversions'; if this
    errors, run ga4_run_report with the metric your property uses.

    Returns: table of eventName with conversions and eventCount.
    """
    def _call() -> Dict[str, Any]:
        return _core_run_report(
            property_id=params.property_id,
            metrics=["conversions", "eventCount"], dimensions=["eventName"],
            start_date=params.start_date, end_date=params.end_date,
            order_by_metric="conversions", limit=params.limit,
        )

    try:
        result = await asyncio.to_thread(_call)
        if params.response_format == ResponseFormat.JSON:
            return _json(result)
        return _rows_md_table(result["rows"], result["headers"], "Conversions by event")
    except Exception as exc:  # noqa: BLE001
        return format_ga_error(exc)


class TrendInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    property_id: Optional[str] = Field(default=None, description="Numeric GA4 property id")
    metric: str = Field(default="activeUsers", description="Single metric to trend over time")
    granularity: TimeGranularity = Field(default=TimeGranularity.DAILY)
    start_date: str = Field(default="30daysAgo")
    end_date: str = Field(default="today")
    response_format: ResponseFormat = Field(default=ResponseFormat.MARKDOWN)


@mcp.tool(name="ga4_trend", annotations={"title": "Trend a metric over time", **_RO})
async def ga4_trend(params: TrendInput) -> str:
    """Trend a single metric over time (daily / weekly / monthly).

    Args:
        params (TrendInput): property_id, metric, granularity, start_date,
            end_date, response_format.

    Returns:
        str: A time-ordered table of the chosen metric.
    """
    def _call() -> Dict[str, Any]:
        time_dim = {"DAILY": "date", "WEEKLY": "yearWeek", "MONTHLY": "yearMonth"}[
            params.granularity.value
        ]
        result = _core_run_report(
            property_id=params.property_id, metrics=[params.metric],
            dimensions=[time_dim], start_date=params.start_date,
            end_date=params.end_date, limit=10000,
        )
        result["rows"].sort(key=lambda r: r.get(time_dim, ""))
        return result

    try:
        result = await asyncio.to_thread(_call)
        if params.response_format == ResponseFormat.JSON:
            return _json(result)
        return _rows_md_table(
            result["rows"], result["headers"], f"{params.metric} trend ({params.granularity.value})"
        )
    except Exception as exc:  # noqa: BLE001
        return format_ga_error(exc)


# ===========================================================================
# ADMIN CONFIG READS
# ===========================================================================
@mcp.tool(name="ga4_list_custom_dimensions", annotations={"title": "List custom dimensions", **_RO})
async def ga4_list_custom_dimensions(params: PropertyOnlyInput) -> str:
    """List custom dimensions configured on a GA4 property.

    Returns: each with parameter_name, display_name, scope and description.
    """
    def _call() -> List[Dict[str, Any]]:
        admin = get_admin_client()
        out = []
        for cd in admin.list_custom_dimensions(parent=property_resource(params.property_id)):
            out.append({
                "name": cd.name,
                "parameter_name": cd.parameter_name,
                "display_name": cd.display_name,
                "scope": getattr(cd.scope, "name", str(cd.scope)),
                "description": cd.description,
            })
        return out

    try:
        data = await asyncio.to_thread(_call)
        return _json({"count": len(data), "custom_dimensions": data}) if params.response_format == ResponseFormat.JSON else _records_md(data, "Custom dimensions")
    except Exception as exc:  # noqa: BLE001
        return format_ga_error(exc)


@mcp.tool(name="ga4_list_custom_metrics", annotations={"title": "List custom metrics", **_RO})
async def ga4_list_custom_metrics(params: PropertyOnlyInput) -> str:
    """List custom metrics configured on a GA4 property.

    Returns: each with parameter_name, display_name, measurement_unit, scope.
    """
    def _call() -> List[Dict[str, Any]]:
        admin = get_admin_client()
        out = []
        for cm in admin.list_custom_metrics(parent=property_resource(params.property_id)):
            out.append({
                "name": cm.name,
                "parameter_name": cm.parameter_name,
                "display_name": cm.display_name,
                "measurement_unit": getattr(cm.measurement_unit, "name", str(cm.measurement_unit)),
                "scope": getattr(cm.scope, "name", str(cm.scope)),
                "description": cm.description,
            })
        return out

    try:
        data = await asyncio.to_thread(_call)
        return _json({"count": len(data), "custom_metrics": data}) if params.response_format == ResponseFormat.JSON else _records_md(data, "Custom metrics")
    except Exception as exc:  # noqa: BLE001
        return format_ga_error(exc)


@mcp.tool(name="ga4_list_key_events", annotations={"title": "List key events (conversions)", **_RO})
async def ga4_list_key_events(params: PropertyOnlyInput) -> str:
    """List key events (the GA4 successor to conversion events) for a property.

    Returns: each with event_name, custom flag, counting_method, create_time.
    """
    def _call() -> List[Dict[str, Any]]:
        admin = get_admin_client()
        out = []
        for ke in admin.list_key_events(parent=property_resource(params.property_id)):
            out.append({
                "name": ke.name,
                "event_name": ke.event_name,
                "custom": ke.custom,
                "counting_method": getattr(ke.counting_method, "name", str(ke.counting_method)),
                "create_time": ke.create_time,
            })
        return out

    try:
        data = await asyncio.to_thread(_call)
        return _json({"count": len(data), "key_events": data}) if params.response_format == ResponseFormat.JSON else _records_md(data, "Key events (conversions)")
    except Exception as exc:  # noqa: BLE001
        return format_ga_error(exc)


@mcp.tool(name="ga4_list_google_ads_links", annotations={"title": "List Google Ads links", **_RO})
async def ga4_list_google_ads_links(params: PropertyOnlyInput) -> str:
    """List Google Ads accounts linked to a GA4 property.

    Returns: each with the linked Google Ads customer_id and link resource name.
    """
    def _call() -> List[Dict[str, Any]]:
        admin = get_admin_client()
        out = []
        for link in admin.list_google_ads_links(parent=property_resource(params.property_id)):
            out.append({
                "google_ads_customer_id": link.customer_id,
                "ads_personalization_enabled": str(getattr(link, "ads_personalization_enabled", "")),
                "resource_name": link.name,
                "create_time": link.create_time,
            })
        return out

    try:
        data = await asyncio.to_thread(_call)
        return _json({"count": len(data), "google_ads_links": data}) if params.response_format == ResponseFormat.JSON else _records_md(data, "Google Ads links")
    except Exception as exc:  # noqa: BLE001
        return format_ga_error(exc)


@mcp.tool(name="ga4_get_data_retention_settings", annotations={"title": "Get data retention settings", **_RO})
async def ga4_get_data_retention_settings(params: PropertyOnlyInput) -> str:
    """Get the event-data retention settings for a GA4 property.

    Returns: event_data_retention period and reset_user_data_on_new_activity.
    """
    def _call() -> Dict[str, Any]:
        admin = get_admin_client()
        name = f"{property_resource(params.property_id)}/dataRetentionSettings"
        s = admin.get_data_retention_settings(name=name)
        return {
            "event_data_retention": getattr(s.event_data_retention, "name", str(s.event_data_retention)),
            "reset_user_data_on_new_activity": s.reset_user_data_on_new_activity,
        }

    try:
        data = await asyncio.to_thread(_call)
        return _json(data) if params.response_format == ResponseFormat.JSON else _records_md([data], "Data retention settings")
    except Exception as exc:  # noqa: BLE001
        return format_ga_error(exc)


@mcp.tool(name="ga4_list_audiences", annotations={"title": "List audiences", **_RO})
async def ga4_list_audiences(params: PropertyOnlyInput) -> str:
    """List audiences configured on a GA4 property (uses the Admin alpha client).

    Returns: each with display_name, description and membership_duration_days.
    """
    def _call() -> List[Dict[str, Any]]:
        admin = get_alpha_admin_client()
        out = []
        for aud in admin.list_audiences(parent=property_resource(params.property_id)):
            out.append({
                "display_name": aud.display_name,
                "description": aud.description,
                "membership_duration_days": aud.membership_duration_days,
                "resource_name": aud.name,
            })
        return out

    try:
        data = await asyncio.to_thread(_call)
        return _json({"count": len(data), "audiences": data}) if params.response_format == ResponseFormat.JSON else _records_md(data, "Audiences")
    except Exception as exc:  # noqa: BLE001
        return format_ga_error(exc)


class ChangeHistoryInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    account_id: str = Field(
        ..., description="Numeric GA4 account id (change history is queried at account level)"
    )
    property_id: Optional[str] = Field(
        default=None, description="Optional: limit results to this property"
    )
    limit: int = Field(default=50, ge=1, le=500)
    response_format: ResponseFormat = Field(default=ResponseFormat.MARKDOWN)


@mcp.tool(name="ga4_search_change_history", annotations={"title": "Search change history", **_RO})
async def ga4_search_change_history(params: ChangeHistoryInput) -> str:
    """Search the change history (who changed what) for a GA4 account.

    Args:
        params (ChangeHistoryInput): account_id, optional property_id filter,
            limit, response_format.

    Returns:
        str: Each event with change_time, actor email/type and the list of
             changed resources + actions.
    """
    def _call() -> List[Dict[str, Any]]:
        from google.analytics.admin_v1beta.types import SearchChangeHistoryEventsRequest

        admin = get_admin_client()
        account_id = "".join(ch for ch in params.account_id if ch.isdigit())
        request = SearchChangeHistoryEventsRequest(account=f"accounts/{account_id}")
        if params.property_id:
            request.property = property_resource(params.property_id)
        out = []
        for i, ev in enumerate(admin.search_change_history_events(request=request)):
            if i >= params.limit:
                break
            changes = [
                {
                    "resource": ch.resource,
                    "action": getattr(ch.action, "name", str(ch.action)),
                }
                for ch in ev.changes
            ]
            out.append({
                "change_time": ev.change_time,
                "actor": ev.user_actor_email,
                "actor_type": getattr(ev.actor_type, "name", str(ev.actor_type)),
                "changes": changes,
            })
        return out

    try:
        data = await asyncio.to_thread(_call)
        return _json({"count": len(data), "events": data}) if params.response_format == ResponseFormat.JSON else _records_md(data, "Change history")
    except Exception as exc:  # noqa: BLE001
        return format_ga_error(exc)


# ===========================================================================
# CHANNEL GROUPS
# ===========================================================================
@mcp.tool(name="ga4_list_channel_groups", annotations={"title": "List channel groups", **_RO})
async def ga4_list_channel_groups(params: PropertyOnlyInput) -> str:
    """List channel groups (how traffic is bucketed into channels) for a property.

    Includes system-defined and any custom channel groups, with the display
    names of their grouping rules (uses the Admin alpha client).

    Returns:
        str: Each group with display_name, description, system_defined, primary
             and a summary of its rule names.
    """
    def _call() -> List[Dict[str, Any]]:
        admin = get_alpha_admin_client()
        out = []
        for cg in admin.list_channel_groups(parent=property_resource(params.property_id)):
            rule_names = [r.display_name for r in cg.grouping_rule]
            out.append({
                "display_name": cg.display_name,
                "description": cg.description,
                "system_defined": cg.system_defined,
                "primary": cg.primary,
                "rules": ", ".join(rule_names) if rule_names else "(system default)",
            })
        return out

    try:
        data = await asyncio.to_thread(_call)
        return _json({"count": len(data), "channel_groups": data}) if params.response_format == ResponseFormat.JSON else _records_md(data, "Channel groups")
    except Exception as exc:  # noqa: BLE001
        return format_ga_error(exc)


# ===========================================================================
# AUDIENCE EXPORT (create -> query the actual user list)
# ===========================================================================
class CreateAudienceExportInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    audience_id: str = Field(
        ...,
        description="Audience id (number) or full 'properties/<p>/audiences/<a>' resource",
    )
    property_id: Optional[str] = Field(default=None, description="Numeric GA4 property id")
    dimensions: List[str] = Field(
        default_factory=lambda: ["deviceId"],
        description="User-level dimensions to include in the export, e.g. ['deviceId']",
        min_length=1, max_length=10,
    )
    wait_seconds: int = Field(
        default=45, ge=0, le=120,
        description="Seconds to wait for the export to finish before returning",
    )
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON)


@mcp.tool(
    name="ga4_create_audience_export",
    annotations={
        "title": "Create an audience export",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": True,
    },
)
async def ga4_create_audience_export(params: CreateAudienceExportInput) -> str:
    """Start an audience export to pull the actual users in an audience.

    Audience exports are asynchronous: this creates the export and waits up to
    'wait_seconds' for it to finish. If it completes, you get its resource name
    and row_count; query the rows with ga4_query_audience_export. If it is still
    creating, use ga4_list_audience_exports to find it, then query it.

    Args:
        params (CreateAudienceExportInput): audience_id, property_id, dimensions,
            wait_seconds, response_format.

    Returns:
        str: JSON with the export 'name', 'state' (CREATING/ACTIVE/FAILED) and,
             when ACTIVE, 'row_count'.
    """
    def _call() -> Dict[str, Any]:
        import concurrent.futures

        from google.analytics.data_v1beta.types import AudienceDimension, AudienceExport

        client = get_data_client()
        prop = property_resource(params.property_id)
        audience = params.audience_id
        if "/" not in audience:
            digits = "".join(ch for ch in audience if ch.isdigit())
            audience = f"{prop}/audiences/{digits}"

        export = AudienceExport(
            audience=audience,
            dimensions=[AudienceDimension(dimension_name=d) for d in params.dimensions],
        )
        operation = client.create_audience_export(parent=prop, audience_export=export)
        try:
            result = operation.result(timeout=params.wait_seconds or 1)
            return {
                "name": result.name,
                "audience": result.audience,
                "audience_display_name": result.audience_display_name,
                "state": getattr(result.state, "name", str(result.state)),
                "row_count": result.row_count,
                "next": "Call ga4_query_audience_export with this 'name' to read the users.",
            }
        except concurrent.futures.TimeoutError:
            return {
                "state": "CREATING",
                "note": (
                    "Still creating. Run ga4_list_audience_exports to find it once "
                    "ACTIVE, then ga4_query_audience_export to read the rows."
                ),
            }

    try:
        result = await asyncio.to_thread(_call)
        return _json(result)
    except Exception as exc:  # noqa: BLE001
        return format_ga_error(exc)


class QueryAudienceExportInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    export_name: str = Field(
        ...,
        description="Audience export resource name, e.g. 'properties/<p>/audienceExports/<id>'",
    )
    limit: int = Field(default=100, ge=1, le=10000)
    offset: int = Field(default=0, ge=0)
    response_format: ResponseFormat = Field(default=ResponseFormat.JSON)


@mcp.tool(name="ga4_query_audience_export", annotations={"title": "Query an audience export", **_RO})
async def ga4_query_audience_export(params: QueryAudienceExportInput) -> str:
    """Read the rows (users) of a completed (ACTIVE) audience export.

    Args:
        params (QueryAudienceExportInput): export_name, limit, offset,
            response_format.

    Returns:
        str: Rows of the export (one column per exported dimension) plus the
             total row_count.
    """
    def _call() -> Dict[str, Any]:
        from google.analytics.data_v1beta.types import QueryAudienceExportRequest

        client = get_data_client()
        resp = client.query_audience_export(
            QueryAudienceExportRequest(
                name=params.export_name, offset=params.offset, limit=params.limit
            )
        )
        headers = [d.dimension_name for d in resp.audience_export.dimensions]
        rows = []
        for r in resp.audience_rows:
            rows.append(
                {
                    (headers[i] if i < len(headers) else f"col{i}"): dv.value
                    for i, dv in enumerate(r.dimension_values)
                }
            )
        return {"rows": rows, "headers": headers, "total_row_count": resp.row_count}

    try:
        result = await asyncio.to_thread(_call)
        if params.response_format == ResponseFormat.JSON:
            return _json(result)
        return _rows_md_table(result["rows"], result["headers"], "Audience members")
    except Exception as exc:  # noqa: BLE001
        return format_ga_error(exc)


@mcp.tool(name="ga4_list_audience_exports", annotations={"title": "List audience exports", **_RO})
async def ga4_list_audience_exports(params: PropertyOnlyInput) -> str:
    """List existing audience exports for a property and their state.

    Returns:
        str: Each export with name, audience_display_name, state, row_count and
             percentage_completed.
    """
    def _call() -> List[Dict[str, Any]]:
        client = get_data_client()
        out = []
        for ex in client.list_audience_exports(parent=property_resource(params.property_id)):
            out.append({
                "name": ex.name,
                "audience_display_name": ex.audience_display_name,
                "state": getattr(ex.state, "name", str(ex.state)),
                "row_count": ex.row_count,
                "percentage_completed": getattr(ex, "percentage_completed", None),
            })
        return out

    try:
        data = await asyncio.to_thread(_call)
        return _json({"count": len(data), "audience_exports": data}) if params.response_format == ResponseFormat.JSON else _records_md(data, "Audience exports")
    except Exception as exc:  # noqa: BLE001
        return format_ga_error(exc)


# ===========================================================================
# BATCH REPORTS
# ===========================================================================
class BatchReportSpec(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    metrics: List[str] = Field(..., min_length=1, max_length=10)
    dimensions: List[str] = Field(default_factory=list, max_length=9)
    start_date: str = Field(default="28daysAgo")
    end_date: str = Field(default="today")
    order_by_metric: Optional[str] = Field(default=None)
    limit: int = Field(default=20, ge=1, le=1000)


class BatchRunReportsInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    property_id: Optional[str] = Field(default=None, description="Numeric GA4 property id")
    reports: List[BatchReportSpec] = Field(
        ..., description="Up to 5 report definitions to run together", min_length=1, max_length=5
    )
    response_format: ResponseFormat = Field(default=ResponseFormat.MARKDOWN)


@mcp.tool(name="ga4_batch_run_reports", annotations={"title": "Run several reports at once", **_RO})
async def ga4_batch_run_reports(params: BatchRunReportsInput) -> str:
    """Run up to 5 GA4 reports in a single batched request (fewer round-trips).

    Args:
        params (BatchRunReportsInput): property_id, reports (list of specs),
            response_format.

    Returns:
        str: One table per report (or a JSON list of {report_index, rows, ...}).
    """
    def _call() -> List[Dict[str, Any]]:
        from google.analytics.data_v1beta.types import (
            BatchRunReportsRequest, DateRange, Dimension, Metric, OrderBy,
            RunReportRequest,
        )

        sub = []
        for spec in params.reports:
            # In a batch, sub-requests must NOT set 'property' (it's on the batch).
            r = RunReportRequest(
                dimensions=[Dimension(name=d) for d in spec.dimensions],
                metrics=[Metric(name=m) for m in spec.metrics],
                date_ranges=[DateRange(start_date=spec.start_date, end_date=spec.end_date)],
                limit=spec.limit,
            )
            if spec.order_by_metric:
                r.order_bys = [
                    OrderBy(metric=OrderBy.MetricOrderBy(metric_name=spec.order_by_metric), desc=True)
                ]
            sub.append(r)
        request = BatchRunReportsRequest(
            property=property_resource(params.property_id), requests=sub
        )
        response = get_data_client().batch_run_reports(request)
        out = []
        for i, rep in enumerate(response.reports):
            rows, headers = _report_to_rows(rep)
            out.append({
                "report_index": i, "rows": rows, "headers": headers,
                "row_count": getattr(rep, "row_count", len(rows)),
            })
        return out

    try:
        reports = await asyncio.to_thread(_call)
        if params.response_format == ResponseFormat.JSON:
            return _json({"reports": reports})
        parts = [
            _rows_md_table(rep["rows"], rep["headers"], f"Report {rep['report_index'] + 1}")
            for rep in reports
        ]
        return "\n\n".join(parts)
    except Exception as exc:  # noqa: BLE001
        return format_ga_error(exc)


# ===========================================================================
# PROPERTY OVERVIEW
# ===========================================================================
class PropertyOverviewInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    property_id: Optional[str] = Field(default=None, description="Numeric GA4 property id")
    start_date: str = Field(default="28daysAgo")
    end_date: str = Field(default="today")
    top_n: int = Field(default=5, ge=1, le=25, description="How many top channels/pages to show")
    response_format: ResponseFormat = Field(default=ResponseFormat.MARKDOWN)


@mcp.tool(name="ga4_property_overview", annotations={"title": "Property overview snapshot", **_RO})
async def ga4_property_overview(params: PropertyOverviewInput) -> str:
    """One-call snapshot of a property: headline totals, top channels & pages,
    device split, and new-vs-returning — all in a single batched request.

    Args:
        params (PropertyOverviewInput): property_id, start_date, end_date, top_n,
            response_format.

    Returns:
        str: A formatted overview (or structured JSON) for the date range.
    """
    def _call() -> Dict[str, Any]:
        from google.analytics.data_v1beta.types import (
            BatchRunReportsRequest, DateRange, Dimension, Metric, OrderBy,
            RunReportRequest,
        )

        date_range = DateRange(start_date=params.start_date, end_date=params.end_date)

        def rr(metrics, dims=None, order=None, limit=None):
            r = RunReportRequest(
                metrics=[Metric(name=m) for m in metrics],
                dimensions=[Dimension(name=d) for d in (dims or [])],
                date_ranges=[date_range],
            )
            if order:
                r.order_bys = [OrderBy(metric=OrderBy.MetricOrderBy(metric_name=order), desc=True)]
            if limit:
                r.limit = limit
            return r

        totals_metrics = [
            "activeUsers", "newUsers", "sessions", "screenPageViews",
            "engagementRate", "averageSessionDuration",
        ]
        requests = [
            rr(totals_metrics),
            rr(["sessions"], ["sessionDefaultChannelGroup"], "sessions", params.top_n),
            rr(["screenPageViews"], ["pagePath"], "screenPageViews", params.top_n),
            rr(["sessions"], ["deviceCategory"], "sessions", 10),
            rr(["activeUsers"], ["newVsReturning"], "activeUsers", 10),
        ]
        request = BatchRunReportsRequest(
            property=property_resource(params.property_id), requests=requests
        )
        reports = get_data_client().batch_run_reports(request).reports

        def rows_of(idx):
            rows, _ = _report_to_rows(reports[idx])
            return rows

        totals_rows = rows_of(0)
        return {
            "date_range": f"{params.start_date} → {params.end_date}",
            "totals": totals_rows[0] if totals_rows else {},
            "top_channels": rows_of(1),
            "top_pages": rows_of(2),
            "devices": rows_of(3),
            "new_vs_returning": rows_of(4),
            "metadata": _response_metadata(reports[0]),
        }

    try:
        data = await asyncio.to_thread(_call)
        if params.response_format == ResponseFormat.JSON:
            return _json(data)
        lines = [f"# Property overview ({data['date_range']})", "", "## Totals"]
        for key, value in (data["totals"] or {}).items():
            lines.append(f"- **{key}**: {value}")

        def section(title: str, rows: List[Dict[str, Any]]) -> List[str]:
            out = ["", f"## {title}"]
            if not rows:
                return out + ["- (none)"]
            for r in rows:
                out.append("- " + " — ".join(f"{k}: {v}" for k, v in r.items()))
            return out

        lines += section("Top channels", data["top_channels"])
        lines += section("Top pages", data["top_pages"])
        lines += section("Devices", data["devices"])
        lines += section("New vs returning", data["new_vs_returning"])
        return "\n".join(lines)
    except Exception as exc:  # noqa: BLE001
        return format_ga_error(exc)


# ===========================================================================
# INTELLIGENCE (analysis layered on report data)
# ===========================================================================
class WhatChangedInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    property_id: Optional[str] = Field(default=None, description="Numeric GA4 property id")
    metric: str = Field(default="sessions", description="Metric to analyze")
    dimension: str = Field(
        default="sessionDefaultChannelGroup",
        description="Dimension to break the change down by",
    )
    current_start: str = Field(default="28daysAgo")
    current_end: str = Field(default="today")
    previous_start: str = Field(default="56daysAgo")
    previous_end: str = Field(default="29daysAgo")
    top_n: int = Field(default=10, ge=1, le=50)
    response_format: ResponseFormat = Field(default=ResponseFormat.MARKDOWN)


def _to_num(v: Any) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


@mcp.tool(name="ga4_what_changed", annotations={"title": "What changed between two periods", **_RO})
async def ga4_what_changed(params: WhatChangedInput) -> str:
    """Explain a metric's change between two periods, broken down by a dimension.

    Surfaces the biggest gainers and losers (which channels/pages/countries drove
    the change), plus the overall delta.

    Returns:
        str: total current vs previous with %, and top_n gainers and losers.
    """
    def _call() -> Dict[str, Any]:
        cur = _core_run_report(
            property_id=params.property_id, metrics=[params.metric],
            dimensions=[params.dimension], start_date=params.current_start,
            end_date=params.current_end, limit=1000,
        )
        prev = _core_run_report(
            property_id=params.property_id, metrics=[params.metric],
            dimensions=[params.dimension], start_date=params.previous_start,
            end_date=params.previous_end, limit=1000,
        )
        prev_map = {r.get(params.dimension): _to_num(r.get(params.metric)) for r in prev["rows"]}
        movers = []
        seen = set()
        for r in cur["rows"]:
            key = r.get(params.dimension)
            c = _to_num(r.get(params.metric))
            p = prev_map.get(key, 0.0)
            seen.add(key)
            movers.append({
                params.dimension: key, "current": c, "previous": p,
                "delta": round(c - p, 2),
                "pct": round((c - p) / p * 100, 1) if p else None,
            })
        for key, p in prev_map.items():
            if key not in seen:
                movers.append({
                    params.dimension: key, "current": 0.0, "previous": p,
                    "delta": round(-p, 2), "pct": -100.0,
                })
        gainers = sorted(movers, key=lambda m: m["delta"], reverse=True)[: params.top_n]
        losers = sorted(movers, key=lambda m: m["delta"])[: params.top_n]
        cur_total = sum(_to_num(r.get(params.metric)) for r in cur["rows"])
        prev_total = sum(prev_map.values())
        return {
            "metric": params.metric,
            "current_total": cur_total, "previous_total": prev_total,
            "total_delta": round(cur_total - prev_total, 2),
            "total_pct": round((cur_total - prev_total) / prev_total * 100, 1) if prev_total else None,
            "top_gainers": gainers, "top_losers": losers,
        }

    try:
        d = await asyncio.to_thread(_call)
        if params.response_format == ResponseFormat.JSON:
            return _json(d)
        lines = [
            f"# What changed: {d['metric']}", "",
            f"Total **{d['current_total']:.0f}** vs {d['previous_total']:.0f} "
            f"(Δ {d['total_delta']:.0f}, {d['total_pct']}%)", "", "## Top gainers",
        ]
        for m in d["top_gainers"]:
            lines.append(f"- {m[params.dimension]}: {m['current']:.0f} vs {m['previous']:.0f} (Δ {m['delta']:.0f}, {m['pct']}%)")
        lines += ["", "## Top losers"]
        for m in d["top_losers"]:
            lines.append(f"- {m[params.dimension]}: {m['current']:.0f} vs {m['previous']:.0f} (Δ {m['delta']:.0f}, {m['pct']}%)")
        return "\n".join(lines)
    except Exception as exc:  # noqa: BLE001
        return format_ga_error(exc)


class DetectAnomaliesInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    property_id: Optional[str] = Field(default=None, description="Numeric GA4 property id")
    metric: str = Field(default="sessions")
    start_date: str = Field(default="90daysAgo")
    end_date: str = Field(default="today")
    z_threshold: float = Field(default=2.0, ge=1.0, le=5.0, description="Std-devs from mean to flag")
    response_format: ResponseFormat = Field(default=ResponseFormat.MARKDOWN)


@mcp.tool(name="ga4_detect_anomalies", annotations={"title": "Detect metric anomalies", **_RO})
async def ga4_detect_anomalies(params: DetectAnomaliesInput) -> str:
    """Flag days where a metric deviates from its baseline (z-score over the window).

    Returns:
        str: baseline mean/std and any anomalous days with z-scores and direction.
    """
    def _call() -> Dict[str, Any]:
        res = _core_run_report(
            property_id=params.property_id, metrics=[params.metric],
            dimensions=["date"], start_date=params.start_date,
            end_date=params.end_date, limit=10000,
        )
        series = sorted(
            [(r.get("date"), _to_num(r.get(params.metric))) for r in res["rows"]],
            key=lambda t: t[0] or "",
        )
        vals = [v for _, v in series]
        n = len(vals)
        if n < 3:
            return {"metric": params.metric, "anomalies": [], "note": "Not enough data points."}
        mean = sum(vals) / n
        std = (sum((v - mean) ** 2 for v in vals) / n) ** 0.5
        anomalies = []
        if std > 0:
            for date, v in series:
                z = (v - mean) / std
                if abs(z) >= params.z_threshold:
                    anomalies.append({
                        "date": date, "value": v, "z_score": round(z, 2),
                        "direction": "spike" if z > 0 else "drop",
                    })
        return {
            "metric": params.metric, "mean": round(mean, 1), "std": round(std, 1),
            "points": n, "z_threshold": params.z_threshold, "anomalies": anomalies,
        }

    try:
        d = await asyncio.to_thread(_call)
        if params.response_format == ResponseFormat.JSON:
            return _json(d)
        lines = [
            f"# Anomalies: {d['metric']}", "",
            f"Baseline {d.get('mean')} ± {d.get('std')} over {d.get('points')} days "
            f"(threshold {d.get('z_threshold')}σ)", "",
        ]
        if not d.get("anomalies"):
            lines.append(d.get("note", "No anomalies detected."))
        for a in d.get("anomalies", []):
            lines.append(f"- {a['date']}: {a['value']:.0f} ({a['direction']}, z={a['z_score']})")
        return "\n".join(lines)
    except Exception as exc:  # noqa: BLE001
        return format_ga_error(exc)


class ForecastInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    property_id: Optional[str] = Field(default=None, description="Numeric GA4 property id")
    metric: str = Field(default="sessions")
    history_start: str = Field(default="90daysAgo")
    history_end: str = Field(default="today")
    forecast_days: int = Field(default=14, ge=1, le=90)
    response_format: ResponseFormat = Field(default=ResponseFormat.MARKDOWN)


@mcp.tool(name="ga4_forecast_metric", annotations={"title": "Forecast a metric", **_RO})
async def ga4_forecast_metric(params: ForecastInput) -> str:
    """Project a daily metric forward with a simple linear trend (least squares).

    A lightweight trend projection (not a seasonal model) — good for a quick
    directional estimate.

    Returns:
        str: per-day slope and projected values for the next forecast_days.
    """
    def _call() -> Dict[str, Any]:
        from datetime import datetime, timedelta

        res = _core_run_report(
            property_id=params.property_id, metrics=[params.metric],
            dimensions=["date"], start_date=params.history_start,
            end_date=params.history_end, limit=10000,
        )
        rows = sorted(res["rows"], key=lambda r: r.get("date") or "")
        ys = [_to_num(r.get(params.metric)) for r in rows]
        n = len(ys)
        if n < 2:
            return {"metric": params.metric, "forecast": [], "note": "Not enough history."}
        xs = list(range(n))
        mx = sum(xs) / n
        my = sum(ys) / n
        denom = sum((x - mx) ** 2 for x in xs)
        slope = (sum((xs[i] - mx) * (ys[i] - my) for i in range(n)) / denom) if denom else 0.0
        intercept = my - slope * mx
        try:
            last_dt = datetime.strptime(rows[-1].get("date", ""), "%Y%m%d")
        except (ValueError, TypeError):
            last_dt = None
        forecast = []
        for k in range(1, params.forecast_days + 1):
            yhat = intercept + slope * (n - 1 + k)
            date_str = (last_dt + timedelta(days=k)).strftime("%Y-%m-%d") if last_dt else f"+{k}d"
            forecast.append({"date": date_str, "projected": round(max(yhat, 0.0), 1)})
        return {
            "metric": params.metric, "history_points": n,
            "slope_per_day": round(slope, 2),
            "last_value": ys[-1] if ys else None, "forecast": forecast,
        }

    try:
        d = await asyncio.to_thread(_call)
        if params.response_format == ResponseFormat.JSON:
            return _json(d)
        if not d.get("forecast"):
            return d.get("note", "Not enough history to forecast.")
        lines = [
            f"# Forecast: {d['metric']}", "",
            f"Trend {d['slope_per_day']}/day over {d['history_points']} days "
            f"(last value {d['last_value']:.0f})", "", "| date | projected |", "|---|---|",
        ]
        for f in d["forecast"]:
            lines.append(f"| {f['date']} | {f['projected']} |")
        return "\n".join(lines)
    except Exception as exc:  # noqa: BLE001
        return format_ga_error(exc)


# ===========================================================================
# CHART IMAGE
# ===========================================================================
class ChartType(str, Enum):
    BAR = "bar"
    LINE = "line"


class ChartReportInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    property_id: Optional[str] = Field(default=None, description="Numeric GA4 property id")
    metric: str = Field(default="sessions", description="Single metric to plot (y-axis)")
    dimension: str = Field(default="date", description="Single dimension (x-axis)")
    chart_type: ChartType = Field(default=ChartType.LINE)
    start_date: str = Field(default="28daysAgo")
    end_date: str = Field(default="today")
    limit: int = Field(default=50, ge=1, le=500)
    filename: str = Field(default="chart.png", description="Output .png filename (lands in exports/)")


_TIME_DIMS = {"date", "yearWeek", "yearMonth", "dateHour", "dateHourMinute"}


@mcp.tool(name="ga4_chart_report", annotations={"title": "Chart a report as PNG", **_RO})
async def ga4_chart_report(params: ChartReportInput) -> str:
    """Render a bar or line PNG chart of one metric by one dimension.

    Time dimensions (date, yearWeek, …) are plotted in chronological order;
    other dimensions are sorted by the metric (largest first). The PNG is saved
    to an exports/ folder next to the server.

    Returns:
        str: JSON with 'chart_path' and the number of points plotted.
    """
    def _call() -> Dict[str, Any]:
        is_time = params.dimension in _TIME_DIMS
        result = _core_run_report(
            property_id=params.property_id, metrics=[params.metric],
            dimensions=[params.dimension], start_date=params.start_date,
            end_date=params.end_date,
            order_by_dimension=params.dimension if is_time else None,
            order_by_metric=None if is_time else params.metric,
            order_desc=not is_time,
            limit=params.limit,
        )
        path = chart_to_png(
            result["rows"], params.dimension, params.metric,
            params.chart_type.value, params.filename,
            f"{params.metric} by {params.dimension}",
        )
        return {"chart_path": path, "points": len(result["rows"])}

    try:
        result = await asyncio.to_thread(_call)
        return _json(result)
    except Exception as exc:  # noqa: BLE001
        return format_ga_error(exc)


# ===========================================================================
# MORE ADMIN READS
# ===========================================================================
class AccessScope(str, Enum):
    ACCOUNT = "account"
    PROPERTY = "property"


class AccessBindingsInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    scope: AccessScope = Field(default=AccessScope.PROPERTY, description="account or property")
    id: Optional[str] = Field(
        default=None,
        description="Account id (account scope) or property id (property scope); "
        "property scope falls back to the env default property",
    )
    response_format: ResponseFormat = Field(default=ResponseFormat.MARKDOWN)


@mcp.tool(name="ga4_list_access_bindings", annotations={"title": "List access bindings", **_RO})
async def ga4_list_access_bindings(params: AccessBindingsInput) -> str:
    """List who has access (and their roles) to an account or property.

    Returns:
        str: Each binding with the user email and assigned roles.
    """
    def _call() -> List[Dict[str, Any]]:
        admin = get_alpha_admin_client()
        if params.scope == AccessScope.ACCOUNT:
            acc = "".join(ch for ch in (params.id or "") if ch.isdigit())
            if not acc:
                raise ConfigError("Provide an account id for account scope.")
            parent = f"accounts/{acc}"
        else:
            parent = property_resource(params.id)
        out = []
        for ab in admin.list_access_bindings(parent=parent):
            out.append({"user": ab.user, "roles": list(ab.roles), "name": ab.name})
        return out

    try:
        data = await asyncio.to_thread(_call)
        return _json({"count": len(data), "access_bindings": data}) if params.response_format == ResponseFormat.JSON else _records_md(data, "Access bindings")
    except Exception as exc:  # noqa: BLE001
        return format_ga_error(exc)


@mcp.tool(name="ga4_list_bigquery_links", annotations={"title": "List BigQuery links", **_RO})
async def ga4_list_bigquery_links(params: PropertyOnlyInput) -> str:
    """List BigQuery export links for a property (uses the Admin alpha client).

    Returns:
        str: Each link with the linked GCP project and export settings.
    """
    def _call() -> List[Dict[str, Any]]:
        admin = get_alpha_admin_client()
        out = []
        for link in admin.list_big_query_links(parent=property_resource(params.property_id)):
            out.append({
                "name": link.name,
                "project": getattr(link, "project", None),
                "daily_export_enabled": getattr(link, "daily_export_enabled", None),
                "streaming_export_enabled": getattr(link, "streaming_export_enabled", None),
                "dataset_location": getattr(link, "dataset_location", None),
            })
        return out

    try:
        data = await asyncio.to_thread(_call)
        return _json({"count": len(data), "bigquery_links": data}) if params.response_format == ResponseFormat.JSON else _records_md(data, "BigQuery links")
    except Exception as exc:  # noqa: BLE001
        return format_ga_error(exc)


@mcp.tool(name="ga4_list_firebase_links", annotations={"title": "List Firebase links", **_RO})
async def ga4_list_firebase_links(params: PropertyOnlyInput) -> str:
    """List Firebase project links for a property.

    Returns:
        str: Each link with the linked Firebase/GCP project.
    """
    def _call() -> List[Dict[str, Any]]:
        admin = get_admin_client()
        out = []
        for link in admin.list_firebase_links(parent=property_resource(params.property_id)):
            out.append({"name": link.name, "project": link.project, "create_time": link.create_time})
        return out

    try:
        data = await asyncio.to_thread(_call)
        return _json({"count": len(data), "firebase_links": data}) if params.response_format == ResponseFormat.JSON else _records_md(data, "Firebase links")
    except Exception as exc:  # noqa: BLE001
        return format_ga_error(exc)


class StreamScopedInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    data_stream_id: str = Field(..., description="Numeric data stream id (see ga4_list_data_streams)")
    property_id: Optional[str] = Field(default=None, description="Numeric GA4 property id")
    response_format: ResponseFormat = Field(default=ResponseFormat.MARKDOWN)


@mcp.tool(name="ga4_list_measurement_protocol_secrets", annotations={"title": "List Measurement Protocol secrets", **_RO})
async def ga4_list_measurement_protocol_secrets(params: StreamScopedInput) -> str:
    """List Measurement Protocol API secrets for a data stream.

    Returns:
        str: Each secret with its display_name and secret_value.
    """
    def _call() -> List[Dict[str, Any]]:
        admin = get_admin_client()
        ds = "".join(ch for ch in params.data_stream_id if ch.isdigit())
        parent = f"{property_resource(params.property_id)}/dataStreams/{ds}"
        out = []
        for s in admin.list_measurement_protocol_secrets(parent=parent):
            out.append({"display_name": s.display_name, "secret_value": s.secret_value, "name": s.name})
        return out

    try:
        data = await asyncio.to_thread(_call)
        return _json({"count": len(data), "secrets": data}) if params.response_format == ResponseFormat.JSON else _records_md(data, "Measurement Protocol secrets")
    except Exception as exc:  # noqa: BLE001
        return format_ga_error(exc)


@mcp.tool(name="ga4_get_property_details", annotations={"title": "Get property details", **_RO})
async def ga4_get_property_details(params: PropertyOnlyInput) -> str:
    """Get full settings for a property (industry, time zone, currency, tier).

    Returns:
        str: display_name, property_type, industry_category, time_zone,
             currency_code, service_level, account and create_time.
    """
    def _call() -> Dict[str, Any]:
        admin = get_admin_client()
        p = admin.get_property(name=property_resource(params.property_id))
        return {
            "display_name": p.display_name,
            "property_type": getattr(p.property_type, "name", str(p.property_type)),
            "industry_category": getattr(p.industry_category, "name", str(p.industry_category)),
            "time_zone": p.time_zone,
            "currency_code": p.currency_code,
            "service_level": getattr(p.service_level, "name", str(p.service_level)),
            "account": p.account,
            "create_time": p.create_time,
        }

    try:
        data = await asyncio.to_thread(_call)
        return _json(data) if params.response_format == ResponseFormat.JSON else _records_md([data], "Property details")
    except Exception as exc:  # noqa: BLE001
        return format_ga_error(exc)


@mcp.tool(name="ga4_get_enhanced_measurement_settings", annotations={"title": "Get enhanced measurement settings", **_RO})
async def ga4_get_enhanced_measurement_settings(params: StreamScopedInput) -> str:
    """Get enhanced measurement toggles for a web data stream.

    Returns:
        str: Which automatic events are enabled (scrolls, outbound clicks, site
             search, video, file downloads, page changes, form interactions).
    """
    def _call() -> Dict[str, Any]:
        admin = get_alpha_admin_client()
        ds = "".join(ch for ch in params.data_stream_id if ch.isdigit())
        name = f"{property_resource(params.property_id)}/dataStreams/{ds}/enhancedMeasurementSettings"
        s = admin.get_enhanced_measurement_settings(name=name)
        keys = [
            "stream_enabled", "scrolls_enabled", "outbound_clicks_enabled",
            "site_search_enabled", "video_engagement_enabled", "file_downloads_enabled",
            "page_changes_enabled", "form_interactions_enabled",
        ]
        return {k: getattr(s, k, None) for k in keys}

    try:
        data = await asyncio.to_thread(_call)
        return _json(data) if params.response_format == ResponseFormat.JSON else _records_md([data], "Enhanced measurement settings")
    except Exception as exc:  # noqa: BLE001
        return format_ga_error(exc)


# ===========================================================================
# WRITE / MANAGEMENT TOOLS  (this section makes the server read-WRITE)
# ===========================================================================
_CREATE = {
    "readOnlyHint": False,
    "destructiveHint": False,
    "idempotentHint": False,
    "openWorldHint": True,
}
_UPDATE = {
    "readOnlyHint": False,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": True,
}


class CountingMethod(str, Enum):
    ONCE_PER_EVENT = "ONCE_PER_EVENT"
    ONCE_PER_SESSION = "ONCE_PER_SESSION"


class CreateKeyEventInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    event_name: str = Field(..., description="Event name to mark as a key event (conversion)")
    property_id: Optional[str] = Field(default=None, description="Numeric GA4 property id")
    counting_method: CountingMethod = Field(default=CountingMethod.ONCE_PER_EVENT)


@mcp.tool(name="ga4_create_key_event", annotations={"title": "Create a key event", **_CREATE})
async def ga4_create_key_event(params: CreateKeyEventInput) -> str:
    """Mark an event as a key event (conversion) on a property.

    Returns:
        str: JSON with the created key event's resource name and settings.
    """
    def _call() -> Dict[str, Any]:
        from google.analytics.admin_v1beta.types import KeyEvent

        admin = get_admin_client()
        ke = KeyEvent(
            event_name=params.event_name,
            counting_method=getattr(KeyEvent.CountingMethod, params.counting_method.value),
        )
        res = admin.create_key_event(parent=property_resource(params.property_id), key_event=ke)
        return {
            "name": res.name, "event_name": res.event_name,
            "counting_method": getattr(res.counting_method, "name", str(res.counting_method)),
        }

    try:
        return _json(await asyncio.to_thread(_call))
    except Exception as exc:  # noqa: BLE001
        return format_ga_error(exc)


class DimScope(str, Enum):
    EVENT = "EVENT"
    USER = "USER"
    ITEM = "ITEM"


class CreateCustomDimensionInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    parameter_name: str = Field(..., description="Event parameter / user property name to register")
    display_name: str = Field(..., description="Human-readable name shown in GA4")
    property_id: Optional[str] = Field(default=None, description="Numeric GA4 property id")
    scope: DimScope = Field(default=DimScope.EVENT)
    description: str = Field(default="")


@mcp.tool(name="ga4_create_custom_dimension", annotations={"title": "Create a custom dimension", **_CREATE})
async def ga4_create_custom_dimension(params: CreateCustomDimensionInput) -> str:
    """Create a custom dimension on a property.

    Returns:
        str: JSON with the created dimension's resource name and fields.
    """
    def _call() -> Dict[str, Any]:
        from google.analytics.admin_v1beta.types import CustomDimension

        admin = get_admin_client()
        cd = CustomDimension(
            parameter_name=params.parameter_name,
            display_name=params.display_name,
            scope=getattr(CustomDimension.DimensionScope, params.scope.value),
            description=params.description,
        )
        res = admin.create_custom_dimension(
            parent=property_resource(params.property_id), custom_dimension=cd
        )
        return {
            "name": res.name, "parameter_name": res.parameter_name,
            "display_name": res.display_name,
            "scope": getattr(res.scope, "name", str(res.scope)),
        }

    try:
        return _json(await asyncio.to_thread(_call))
    except Exception as exc:  # noqa: BLE001
        return format_ga_error(exc)


class MeasurementUnit(str, Enum):
    STANDARD = "STANDARD"
    CURRENCY = "CURRENCY"
    FEET = "FEET"
    METERS = "METERS"
    KILOMETERS = "KILOMETERS"
    MILES = "MILES"
    MILLISECONDS = "MILLISECONDS"
    SECONDS = "SECONDS"
    MINUTES = "MINUTES"
    HOURS = "HOURS"


class CreateCustomMetricInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    parameter_name: str = Field(..., description="Event parameter name to register as a metric")
    display_name: str = Field(..., description="Human-readable name shown in GA4")
    property_id: Optional[str] = Field(default=None, description="Numeric GA4 property id")
    measurement_unit: MeasurementUnit = Field(default=MeasurementUnit.STANDARD)
    description: str = Field(default="")


@mcp.tool(name="ga4_create_custom_metric", annotations={"title": "Create a custom metric", **_CREATE})
async def ga4_create_custom_metric(params: CreateCustomMetricInput) -> str:
    """Create a custom (event-scoped) metric on a property.

    Returns:
        str: JSON with the created metric's resource name and fields.
    """
    def _call() -> Dict[str, Any]:
        from google.analytics.admin_v1beta.types import CustomMetric

        admin = get_admin_client()
        cm = CustomMetric(
            parameter_name=params.parameter_name,
            display_name=params.display_name,
            measurement_unit=getattr(CustomMetric.MeasurementUnit, params.measurement_unit.value),
            scope=CustomMetric.MetricScope.EVENT,
            description=params.description,
        )
        res = admin.create_custom_metric(
            parent=property_resource(params.property_id), custom_metric=cm
        )
        return {
            "name": res.name, "parameter_name": res.parameter_name,
            "display_name": res.display_name,
            "measurement_unit": getattr(res.measurement_unit, "name", str(res.measurement_unit)),
        }

    try:
        return _json(await asyncio.to_thread(_call))
    except Exception as exc:  # noqa: BLE001
        return format_ga_error(exc)


class CreateDataStreamInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    display_name: str = Field(..., description="Name for the new web data stream")
    default_uri: str = Field(..., description="Website URL, e.g. 'https://example.com'")
    property_id: Optional[str] = Field(default=None, description="Numeric GA4 property id")


@mcp.tool(name="ga4_create_data_stream", annotations={"title": "Create a web data stream", **_CREATE})
async def ga4_create_data_stream(params: CreateDataStreamInput) -> str:
    """Create a new web data stream on a property (returns its measurement ID).

    Returns:
        str: JSON with the stream's resource name, display_name and measurement_id.
    """
    def _call() -> Dict[str, Any]:
        from google.analytics.admin_v1beta.types import DataStream

        admin = get_admin_client()
        ds = DataStream(
            type_=DataStream.DataStreamType.WEB_DATA_STREAM,
            display_name=params.display_name,
            web_stream_data=DataStream.WebStreamData(default_uri=params.default_uri),
        )
        res = admin.create_data_stream(
            parent=property_resource(params.property_id), data_stream=ds
        )
        return {
            "name": res.name, "display_name": res.display_name,
            "measurement_id": res.web_stream_data.measurement_id,
            "default_uri": res.web_stream_data.default_uri,
        }

    try:
        return _json(await asyncio.to_thread(_call))
    except Exception as exc:  # noqa: BLE001
        return format_ga_error(exc)


class UpdateCustomDimensionInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    custom_dimension_name: str = Field(
        ..., description="Resource name, e.g. 'properties/<p>/customDimensions/<id>' (from ga4_list_custom_dimensions)"
    )
    display_name: Optional[str] = Field(default=None)
    description: Optional[str] = Field(default=None)


@mcp.tool(name="ga4_update_custom_dimension", annotations={"title": "Update a custom dimension", **_UPDATE})
async def ga4_update_custom_dimension(params: UpdateCustomDimensionInput) -> str:
    """Update a custom dimension's display name and/or description.

    Returns:
        str: JSON with the updated dimension.
    """
    if params.display_name is None and params.description is None:
        return "Error: provide display_name and/or description to update."

    def _call() -> Dict[str, Any]:
        from google.protobuf import field_mask_pb2
        from google.analytics.admin_v1beta.types import CustomDimension

        admin = get_admin_client()
        cd = CustomDimension(name=params.custom_dimension_name)
        paths = []
        if params.display_name is not None:
            cd.display_name = params.display_name
            paths.append("display_name")
        if params.description is not None:
            cd.description = params.description
            paths.append("description")
        res = admin.update_custom_dimension(
            custom_dimension=cd, update_mask=field_mask_pb2.FieldMask(paths=paths)
        )
        return {"name": res.name, "display_name": res.display_name, "description": res.description}

    try:
        return _json(await asyncio.to_thread(_call))
    except Exception as exc:  # noqa: BLE001
        return format_ga_error(exc)


class UpdateCustomMetricInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    custom_metric_name: str = Field(
        ..., description="Resource name, e.g. 'properties/<p>/customMetrics/<id>'"
    )
    display_name: Optional[str] = Field(default=None)
    description: Optional[str] = Field(default=None)


@mcp.tool(name="ga4_update_custom_metric", annotations={"title": "Update a custom metric", **_UPDATE})
async def ga4_update_custom_metric(params: UpdateCustomMetricInput) -> str:
    """Update a custom metric's display name and/or description.

    Returns:
        str: JSON with the updated metric.
    """
    if params.display_name is None and params.description is None:
        return "Error: provide display_name and/or description to update."

    def _call() -> Dict[str, Any]:
        from google.protobuf import field_mask_pb2
        from google.analytics.admin_v1beta.types import CustomMetric

        admin = get_admin_client()
        cm = CustomMetric(name=params.custom_metric_name)
        paths = []
        if params.display_name is not None:
            cm.display_name = params.display_name
            paths.append("display_name")
        if params.description is not None:
            cm.description = params.description
            paths.append("description")
        res = admin.update_custom_metric(
            custom_metric=cm, update_mask=field_mask_pb2.FieldMask(paths=paths)
        )
        return {"name": res.name, "display_name": res.display_name, "description": res.description}

    try:
        return _json(await asyncio.to_thread(_call))
    except Exception as exc:  # noqa: BLE001
        return format_ga_error(exc)


class UpdateKeyEventInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    key_event_name: str = Field(
        ..., description="Resource name, e.g. 'properties/<p>/keyEvents/<id>' (from ga4_list_key_events)"
    )
    counting_method: CountingMethod = Field(..., description="New counting method")


@mcp.tool(name="ga4_update_key_event", annotations={"title": "Update a key event", **_UPDATE})
async def ga4_update_key_event(params: UpdateKeyEventInput) -> str:
    """Update a key event's counting method.

    Returns:
        str: JSON with the updated key event.
    """
    def _call() -> Dict[str, Any]:
        from google.protobuf import field_mask_pb2
        from google.analytics.admin_v1beta.types import KeyEvent

        admin = get_admin_client()
        ke = KeyEvent(
            name=params.key_event_name,
            counting_method=getattr(KeyEvent.CountingMethod, params.counting_method.value),
        )
        res = admin.update_key_event(
            key_event=ke, update_mask=field_mask_pb2.FieldMask(paths=["counting_method"])
        )
        return {
            "name": res.name, "event_name": res.event_name,
            "counting_method": getattr(res.counting_method, "name", str(res.counting_method)),
        }

    try:
        return _json(await asyncio.to_thread(_call))
    except Exception as exc:  # noqa: BLE001
        return format_ga_error(exc)


if __name__ == "__main__":
    # Runs over stdio so MCP clients (e.g. Claude Desktop) can launch it.
    mcp.run()
