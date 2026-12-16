"""Conservative org-coverage helper for saved (stored) dashboard report filters.

Pure helper: no ORM, no AWX, no request handling. Given the stored ``filters`` payload of a
saved report/filter set and the verified set of Controller organization IDs the viewer may
see, compute a superset of the organization IDs whose jobs the saved report may read, or
report the coverage as unresolved so the caller can fail closed.

Stored filters replay through the same parser as report requests
(``apps.dashboard_reports.filters``): the AND selection parameters (``<field>``,
``select_all_<field>``, ``search_<field>``, ``excluded_<field>``, ``excluded_search_<field>``),
the OR parameters (``or__<field>``) and the period/ordering parameters. ``filters`` may be a
decoded mapping or a JSON-encoded string; anything else, and any unrecognized parameter,
resolves to UNRESOLVED (deny).

Semantics (fail closed):

- No positive org parameters, or ``select_all_organization``: the full visible set.
- Explicit ``organization`` IDs narrow coverage to exactly those IDs. The parser unions them
  with search matches, and search matches cannot be resolved statically from stored filters;
  a ``search_organization`` term therefore makes the coverage UNRESOLVED rather than
  assuming IDs and search intersect.
- ``or__organization`` bounds the org set only when it is the sole clause in the OR group.
  Any other non-empty OR clause (even one whose values are bools, floats or unparseable,
  not just valid IDs) may match rows from any org, so the OR group then covers the full
  visible set. The OR group combines with the AND side by intersection, exactly as
  ``queryset.organizations(include).filter(<or q>)`` does.
- ``excluded_organization`` IDs are subtracted (the exclude semantics are verified:
  ``exclude_ids`` keeps NULL-org rows and removes rows whose org is in the list). Values
  that cannot be parsed as integers are retained, never silently dropped.
- Explicit org IDs that are valid integers but not in the verified visible set resolve to
  UNRESOLVED instead of being discarded, so a sole mismapped ID cannot empty the result and
  slip past the caller's check. Disjoint ``organization`` and ``or__organization`` selections
  (and exclusions) may legitimately yield an empty covered set; an empty set means no
  organization is covered, not that the report reads no rows (NULL-org rows are unaffected
  by exclusions).
- ``viewable_org_ids=None`` means the viewer is unrestricted (global scope); coverage is
  then reported as ``None`` ("all organizations") when no finite bound exists.

Edit gate: :func:`resolve_edit_coverage` bounds a saved report's coverage to the organizations
the caller may edit. Legacy raw-object payloads (``organization_id``, plural ``organizations``, …)
resolve to UNRESOLVED here, so an unreplayable report is denied rather than silently unfiltered.
"""

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

FIELDS: tuple[str, ...] = ("organization", "template", "label", "project")
# Keys the report parser understands that carry no organization meaning.
_NEUTRAL_KEYS: frozenset[str] = frozenset(
    {
        "period",
        "tz",
        "start_date",
        "end_date",
        "job_type",
        "page",
        "page_size",
        "ordering",
        "order_by",
        "report_type",
        "export_format",
    }
)
_FIELD_KEYS: frozenset[str] = frozenset(
    key for field in FIELDS for key in (field, f"select_all_{field}", f"excluded_{field}", f"excluded_search_{field}")
)
_SEARCH_KEYS: frozenset[str] = frozenset(f"search_{field}" for field in FIELDS)
_OR_KEYS: frozenset[str] = frozenset(f"or__{field}" for field in FIELDS)
KNOWN_KEYS: frozenset[str] = _NEUTRAL_KEYS | _FIELD_KEYS | _SEARCH_KEYS | _OR_KEYS

# rest_framework.serializers.BooleanField.TRUE_VALUES, lower-cased; kept local to stay import-free.
_DRF_TRUE_VALUES = frozenset({1, "t", "y", "true", "1", "on", "yes"})


class OrgCoverageKind(StrEnum):
    """Resolution state of an :class:`OrgCoverage`."""

    RESOLVED = "resolved"  # organization_ids is a superset of the report's orgs (None = unrestricted)
    UNRESOLVED = "unresolved"  # coverage could not be determined; callers must fail closed


@dataclass(frozen=True)
class OrgCoverage:
    """Conservative org coverage for a saved report, or an explicit unresolved result."""

    kind: OrgCoverageKind
    organization_ids: frozenset[int] | None = None  # RESOLVED only; None = unrestricted (global viewer)
    reason: str | None = None  # UNRESOLVED only; short explanation


class _InvalidViewableError(Exception):
    """The verified viewable-org argument is not a clean set of integer IDs."""


def _unresolved(reason: str) -> OrgCoverage:
    return OrgCoverage(OrgCoverageKind.UNRESOLVED, reason=reason)


def _viewable_set(viewable_org_ids: Any) -> frozenset[int] | None:
    """Normalize the verified visible set; raises _InvalidViewableError when unusable."""
    if viewable_org_ids is None:
        return None
    if not isinstance(viewable_org_ids, (set, frozenset, list, tuple)):
        raise _InvalidViewableError
    normalized: set[int] = set()
    for item in viewable_org_ids:
        if isinstance(item, bool) or not isinstance(item, int):
            raise _InvalidViewableError
        normalized.add(item)
    return frozenset(normalized)


def _coerce_filters(filters: Any) -> Mapping[str, Any] | None:
    """Return the stored filters as a mapping, or None when missing/invalid/unexpected shape."""
    if filters is None:
        return None
    data: Any = filters
    if isinstance(filters, str):
        try:
            data = json.loads(filters)
        except json.JSONDecodeError:
            return None
    if not isinstance(data, Mapping):
        return None
    if any(not isinstance(key, str) for key in data):
        return None
    return data


def is_ui_replayable_filters(filters: Any) -> bool:
    """True when ``filters`` is a JSON string of an object mapping parameters to arrays of strings.

    The UI replays saved filters only in this shape; a raw object is ignored and the report
    falls back to unfiltered, so raw objects must not count as narrowing for scoped writes.
    """
    if not isinstance(filters, str):
        return False
    try:
        data = json.loads(filters)
    except json.JSONDecodeError:
        return False
    return isinstance(data, dict) and all(
        isinstance(value, list) and all(isinstance(item, str) for item in value) for value in data.values()
    )


def _parse_id(value: Any) -> int | None:
    """Coerce a single stored value to an organization ID, or None when not a clean integer."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            return None
    return None


def _strict_id_list(value: Any) -> list[int] | None:
    """Parse an org-determining ID parameter strictly; None (not a list) on any invalid entry."""
    items = value if isinstance(value, (list, tuple)) else [value]
    parsed: list[int] = []
    for item in items:
        if item is None:
            continue
        org_id = _parse_id(item)
        if org_id is None:
            return None
        parsed.append(org_id)
    return parsed


def _lenient_id_list(value: Any) -> list[int]:
    """Parse IDs for exclusion/emptiness checks; unparseable entries are dropped, never widened."""
    items = value if isinstance(value, (list, tuple)) else [value]
    return [parsed for item in items if item is not None and (parsed := _parse_id(item)) is not None]


def _non_blank_terms(value: Any) -> list[str]:
    """Collect the non-blank search terms of a parameter; nulls are absent (ReportParams.getlist)."""
    if value is None:
        return []
    items = value if isinstance(value, (list, tuple)) else [value]
    return [term for item in items if item is not None and (term := str(item).strip())]


def _nonempty_clause(value: Any) -> bool:
    """True when a stored OR clause carries at least one item; nulls and blank strings don't count."""
    if value is None:
        return False
    items = value if isinstance(value, (list, tuple)) else [value]
    return any(item is not None and not (isinstance(item, str) and not item.strip()) for item in items)


def _bool_param(value: Any) -> bool:
    """Interpret a stored boolean parameter (DRF BooleanField semantics, string values stripped).

    Array-valued parameters mirror QueryDict.get: the last item wins.
    """
    if isinstance(value, (list, tuple)):
        if not value:
            return False
        value = value[-1]
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in _DRF_TRUE_VALUES
    if isinstance(value, (int, float)):
        return value in _DRF_TRUE_VALUES
    return False


def _and_include(data: Mapping[str, Any], explicit: list[int]) -> frozenset[int] | None:
    """AND-side bound, mirroring _resolve_field_selection's include (search excluded before)."""
    if _bool_param(data.get("select_all_organization")) or not explicit:
        return None  # unfiltered / select-all: no static narrowing
    return frozenset(explicit)


def _or_bound(data: Mapping[str, Any], or_organization: list[int]) -> frozenset[int] | None:
    """OR-side bound: or__organization applies only when it is the sole clause in the OR group."""
    # Widen on any non-empty non-org clause, without int-parsing it: even bool/float/unparseable
    # values may still match rows from any org, so the group must cover the full visible set.
    non_org_or = any(
        field != "organization" and _nonempty_clause(data[f"or__{field}"]) for field in FIELDS if f"or__{field}" in data
    )
    if non_org_or:
        return None  # another OR clause may match rows from any org
    return frozenset(or_organization) if or_organization else None


def _apply_exclusions(
    covered: frozenset[int] | None, excluded_value: Any, viewable: frozenset[int] | None
) -> frozenset[int] | None:
    """Subtract the verified numeric ``excluded_organization`` IDs (NULL-org rows are unaffected)."""
    excluded = frozenset(_lenient_id_list(excluded_value))
    if not excluded:
        return covered
    if covered is not None:
        return covered - excluded
    if viewable is not None:
        return viewable - excluded  # unfiltered, minus the verified excludes
    return None  # an unrestricted viewer stays unrestricted


def _validate(data: Mapping[str, Any], viewable: frozenset[int] | None) -> tuple[list[int], list[int], str | None]:
    """Validate the org-relevant parameters; returns (explicit ids, OR ids, unresolved reason)."""
    unknown = sorted(set(data) - KNOWN_KEYS)
    if unknown:
        return [], [], f"unexpected parameter(s): {', '.join(unknown)}"
    if _non_blank_terms(data.get("search_organization", [])):
        return [], [], "search_organization cannot be resolved statically from stored filters"
    explicit = _strict_id_list(data["organization"]) if "organization" in data else []
    if explicit is None:
        return [], [], "invalid organization id(s) in organization"
    or_organization = _strict_id_list(data["or__organization"]) if "or__organization" in data else []
    if or_organization is None:
        return [], [], "invalid organization id(s) in or__organization"
    if viewable is not None:
        unknown_ids = sorted((set(explicit) | set(or_organization)) - viewable)
        if unknown_ids:
            return [], [], f"unknown organization id(s): {', '.join(str(i) for i in unknown_ids)}"
    return explicit, or_organization, None


def resolve_edit_coverage(
    filters: Any,
    viewable_org_ids: Sequence[int] | set[int] | frozenset[int] | None,
    editable_org_ids: Sequence[int] | set[int] | frozenset[int] | None,
) -> OrgCoverage:
    """
    Resolve the edit (mutation) coverage of a saved report's stored filters.

    ``filters`` and ``viewable_org_ids`` are interpreted as in :func:`resolve_saved_report_org_coverage`.
    ``editable_org_ids`` is the verified set of Controller organization IDs the caller may edit, mapped
    from the caller's granted shared UUIDs; ``None`` and any non-integer entry resolve to UNRESOLVED, so
    callers with an organization-scoped change grant must pass a concrete set and fail closed otherwise.

    Returns ``RESOLVED`` with the covered organization IDs only when the coverage is bounded, nonempty
    and entirely contained in ``editable_org_ids`` (an empty or unbounded coverage proves nothing about
    the rows a replayed report reads, so both are UNRESOLVED). Otherwise returns ``UNRESOLVED`` with a
    short ``reason``; callers must fail closed on anything but ``RESOLVED``.
    """
    editable = None
    if editable_org_ids is not None:
        try:
            editable = _viewable_set(editable_org_ids)
        except _InvalidViewableError:
            editable = None
    if editable is None:
        return _unresolved("no verified editable organization id set")
    coverage = resolve_saved_report_org_coverage(filters, viewable_org_ids)
    if coverage.kind is not OrgCoverageKind.RESOLVED:
        return coverage
    covered = coverage.organization_ids
    if covered is None:
        return _unresolved("filters are not bounded to a finite organization set")
    if not covered:
        return _unresolved("filters cover no organization")
    missing = sorted(covered - editable)
    if missing:
        return _unresolved(f"organizations not editable: {', '.join(str(i) for i in missing)}")
    return OrgCoverage(OrgCoverageKind.RESOLVED, organization_ids=covered)


def resolve_saved_report_org_coverage(
    filters: Any, viewable_org_ids: Sequence[int] | set[int] | frozenset[int] | None
) -> OrgCoverage:
    """
    Resolve the conservative organization coverage of a saved report's stored filters.

    ``filters`` is the stored ``FilterSet.filters`` payload (decoded mapping, or a legacy
    JSON-encoded string). ``viewable_org_ids`` is the verified set of Controller organization
    IDs the viewer may see, or ``None`` for an unrestricted (global) viewer.

    Returns ``RESOLVED`` with ``organization_ids`` — a superset of the orgs the report may
    read (``None`` when unrestricted) — or ``UNRESOLVED`` with a short ``reason``. UNRESOLVED
    covers missing/invalid/unexpected input and org parameters that cannot be resolved
    statically; callers must fail closed on it.
    """
    try:
        viewable = _viewable_set(viewable_org_ids)
    except _InvalidViewableError:
        return _unresolved("invalid viewable organization id set")

    data = _coerce_filters(filters)
    if data is None:
        return _unresolved("filters missing, not an object, or not valid JSON")

    explicit, or_organization, reason = _validate(data, viewable)
    if reason is not None:
        return _unresolved(reason)

    bounds = [bound for bound in (_and_include(data, explicit), _or_bound(data, or_organization)) if bound is not None]
    covered: frozenset[int] | None = None
    if bounds:
        covered = frozenset.intersection(*bounds)

    if "excluded_organization" in data:
        covered = _apply_exclusions(covered, data["excluded_organization"], viewable)

    if covered is None and viewable is not None:
        covered = viewable
    return OrgCoverage(OrgCoverageKind.RESOLVED, organization_ids=covered)
