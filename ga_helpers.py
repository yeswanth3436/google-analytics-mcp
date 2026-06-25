#!/usr/bin/env python3
"""Reusable building blocks for the GA4 MCP server.

  * a simplified filter schema (FilterCondition) + builder that turns it into a
    GA4 Data API FilterExpression,
  * a spreadsheet exporter (CSV always; XLSX if openpyxl is installed).

Kept separate so the tool code in server.py stays focused on orchestration.
"""

from __future__ import annotations

import csv
import os
from enum import Enum
from pathlib import Path
from typing import Any, List, Optional

from pydantic import BaseModel, ConfigDict, Field

# Where bare (relative) export filenames land, so output is predictable
# regardless of the working directory Claude Desktop launches the server from.
_EXPORT_BASE = Path(__file__).resolve().parent / "exports"


class FilterOperator(str, Enum):
    """Operators for a filter condition (string, list, or numeric)."""

    # String match operators
    EXACT = "EXACT"
    CONTAINS = "CONTAINS"
    BEGINS_WITH = "BEGINS_WITH"
    ENDS_WITH = "ENDS_WITH"
    REGEXP = "REGEXP"
    # List membership
    IN_LIST = "IN_LIST"
    # Numeric comparisons (for metric filters)
    EQUAL = "EQUAL"
    LESS_THAN = "LESS_THAN"
    LESS_EQUAL = "LESS_EQUAL"
    GREATER_THAN = "GREATER_THAN"
    GREATER_EQUAL = "GREATER_EQUAL"
    BETWEEN = "BETWEEN"  # numeric range, uses value (from) and value_to (to)


class FilterCondition(BaseModel):
    """One filter condition. Multiple conditions are combined with AND."""

    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    field: str = Field(
        ...,
        description="Dimension or metric API name, e.g. 'country', 'pagePath' or 'sessions'",
        min_length=1,
    )
    operator: FilterOperator = Field(
        ...,
        description=(
            "String: EXACT, CONTAINS, BEGINS_WITH, ENDS_WITH, REGEXP. "
            "List: IN_LIST (use 'values'). "
            "Numeric (metrics): EQUAL, LESS_THAN, LESS_EQUAL, GREATER_THAN, GREATER_EQUAL"
        ),
    )
    value: Optional[str] = Field(
        default=None,
        description="The value to compare against (a number for numeric operators; the lower bound for BETWEEN)",
    )
    value_to: Optional[str] = Field(
        default=None, description="Upper bound for the BETWEEN operator"
    )
    values: Optional[List[str]] = Field(
        default=None, description="List of values when operator is IN_LIST"
    )
    case_sensitive: bool = Field(
        default=False, description="Case-sensitive match (string / list operators)"
    )
    negate: bool = Field(
        default=False, description="Invert this condition (NOT)"
    )


_STRING_MATCH = {
    FilterOperator.EXACT: "EXACT",
    FilterOperator.CONTAINS: "CONTAINS",
    FilterOperator.BEGINS_WITH: "BEGINS_WITH",
    FilterOperator.ENDS_WITH: "ENDS_WITH",
    FilterOperator.REGEXP: "FULL_REGEXP",
}
_NUMERIC_OP = {
    FilterOperator.EQUAL: "EQUAL",
    FilterOperator.LESS_THAN: "LESS_THAN",
    FilterOperator.LESS_EQUAL: "LESS_THAN_OR_EQUAL",
    FilterOperator.GREATER_THAN: "GREATER_THAN",
    FilterOperator.GREATER_EQUAL: "GREATER_THAN_OR_EQUAL",
}


def build_filter_expression(
    conditions: Optional[List[FilterCondition]], combine: str = "AND"
) -> Any:
    """Convert a list of FilterCondition into a GA4 Data API FilterExpression.

    Returns None when there are no conditions. Conditions are combined with AND
    by default, or OR when combine='OR'. A condition with negate=True is wrapped
    in a NOT expression.
    """
    if not conditions:
        return None

    from google.analytics.data_v1beta.types import (
        Filter,
        FilterExpression,
        FilterExpressionList,
        NumericValue,
    )

    def _one(cond: FilterCondition) -> Any:
        gfilter = Filter(field_name=cond.field)
        if cond.operator in _STRING_MATCH:
            match_type = getattr(
                Filter.StringFilter.MatchType, _STRING_MATCH[cond.operator]
            )
            gfilter.string_filter = Filter.StringFilter(
                match_type=match_type,
                value=cond.value or "",
                case_sensitive=cond.case_sensitive,
            )
        elif cond.operator == FilterOperator.IN_LIST:
            vals = cond.values or ([cond.value] if cond.value else [])
            gfilter.in_list_filter = Filter.InListFilter(
                values=vals, case_sensitive=cond.case_sensitive
            )
        elif cond.operator == FilterOperator.BETWEEN:
            if cond.value is None or cond.value_to is None:
                raise ValueError(
                    f"BETWEEN on '{cond.field}' requires 'value' (from) and 'value_to' (to)."
                )
            gfilter.between_filter = Filter.BetweenFilter(
                from_value=NumericValue(double_value=float(cond.value)),
                to_value=NumericValue(double_value=float(cond.value_to)),
            )
        elif cond.operator in _NUMERIC_OP:
            if cond.value is None:
                raise ValueError(
                    f"Numeric operator {cond.operator.value} on '{cond.field}' "
                    "requires a 'value'."
                )
            operation = getattr(
                Filter.NumericFilter.Operation, _NUMERIC_OP[cond.operator]
            )
            gfilter.numeric_filter = Filter.NumericFilter(
                operation=operation, value=NumericValue(double_value=float(cond.value))
            )
        else:  # pragma: no cover - enum is exhaustive
            raise ValueError(f"Unsupported operator: {cond.operator}")

        expr = FilterExpression(filter=gfilter)
        if cond.negate:
            expr = FilterExpression(not_expression=expr)
        return expr

    expressions = [_one(c) for c in conditions]
    if len(expressions) == 1:
        return expressions[0]
    group = FilterExpressionList(expressions=expressions)
    if str(combine).upper() == "OR":
        return FilterExpression(or_group=group)
    return FilterExpression(and_group=group)


def export_rows(rows: List[dict], headers: List[str], path: str) -> str:
    """Write report rows to a CSV (.csv) or Excel (.xlsx) file. Returns abs path.

    Relative paths are placed under an 'exports/' folder next to the server so
    the output location is predictable.
    """
    target = Path(path)
    if not target.is_absolute():
        _EXPORT_BASE.mkdir(parents=True, exist_ok=True)
        target = _EXPORT_BASE / target
    target.parent.mkdir(parents=True, exist_ok=True)

    if target.suffix.lower() == ".xlsx":
        try:
            from openpyxl import Workbook
        except ImportError as exc:
            raise RuntimeError(
                "Exporting to .xlsx needs openpyxl (pip install openpyxl). "
                "Use a .csv path instead, or install it."
            ) from exc
        workbook = Workbook()
        sheet = workbook.active
        sheet.append(headers)
        for row in rows:
            sheet.append([row.get(h, "") for h in headers])
        workbook.save(str(target))
    else:
        with open(target, "w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=headers)
            writer.writeheader()
            for row in rows:
                writer.writerow({h: row.get(h, "") for h in headers})

    return str(target.resolve())


def chart_to_png(
    rows: List[dict],
    x_field: str,
    y_field: str,
    chart_type: str,
    path: str,
    title: str,
) -> str:
    """Render rows as a bar or line PNG chart. Returns the absolute file path.

    Relative paths land in the 'exports/' folder next to the server.
    """
    import matplotlib

    matplotlib.use("Agg")  # headless backend
    import matplotlib.pyplot as plt

    xs = [str(r.get(x_field, "")) for r in rows]
    ys = []
    for r in rows:
        try:
            ys.append(float(r.get(y_field, 0) or 0))
        except (TypeError, ValueError):
            ys.append(0.0)

    target = Path(path)
    if not target.is_absolute():
        _EXPORT_BASE.mkdir(parents=True, exist_ok=True)
        target = _EXPORT_BASE / target
    target.parent.mkdir(parents=True, exist_ok=True)

    fig, ax = plt.subplots(figsize=(11, 5.5))
    if chart_type == "line":
        ax.plot(xs, ys, marker="o", color="#1a73e8")
    else:
        ax.bar(xs, ys, color="#1a73e8")
    ax.set_title(title)
    ax.set_xlabel(x_field)
    ax.set_ylabel(y_field)
    ax.grid(True, axis="y", alpha=0.3)
    plt.xticks(rotation=45, ha="right", fontsize=8)
    fig.tight_layout()
    fig.savefig(str(target), dpi=120)
    plt.close(fig)
    return str(target.resolve())
