"""Unit tests for the saved-report org coverage helper (pure, no DB/AWX)."""

import json

import pytest

from apps.dashboard_reports.saved_report_scope import (
    OrgCoverageKind,
    is_ui_replayable_filters,
    resolve_saved_report_org_coverage,
)

VIEWABLE = {1, 2, 3}


def resolved(filters, viewable=VIEWABLE):
    result = resolve_saved_report_org_coverage(filters, viewable)
    assert result.kind is OrgCoverageKind.RESOLVED
    return result.organization_ids


def unresolved(filters, viewable=VIEWABLE):
    result = resolve_saved_report_org_coverage(filters, viewable)
    assert result.kind is OrgCoverageKind.UNRESOLVED
    assert result.reason
    return result


class TestUiReplayableFilters:
    def test_json_string_map_of_string_arrays_accepted(self):
        assert is_ui_replayable_filters(json.dumps({"organization": ["1", "2"], "period": ["last_30_days"]}))
        assert is_ui_replayable_filters("{}")

    def test_raw_objects_and_scalar_values_rejected(self):
        assert not is_ui_replayable_filters({"organization": ["1"]})
        assert not is_ui_replayable_filters(json.dumps({"organization": [1]}))
        assert not is_ui_replayable_filters(json.dumps({"period": "last_30_days"}))
        assert not is_ui_replayable_filters(json.dumps({"organization": "1"}))
        assert not is_ui_replayable_filters(json.dumps({"organization": None}))

    def test_malformed_and_non_object_json_rejected(self):
        assert not is_ui_replayable_filters("{not json")
        assert not is_ui_replayable_filters("[1, 2]")
        assert not is_ui_replayable_filters('"organization"')
        assert not is_ui_replayable_filters(None)
        assert not is_ui_replayable_filters(42)


class TestFilterShape:
    def test_missing_filters_denied(self):
        unresolved(None)
        unresolved("")

    def test_non_mapping_filters_denied(self):
        unresolved([1, 2])
        unresolved(42)
        unresolved(True)

    def test_invalid_json_string_denied(self):
        unresolved("{not json")

    def test_json_string_of_non_object_denied(self):
        unresolved("[1, 2]")
        unresolved('"organization"')
        unresolved("null")

    def test_legacy_json_string_matches_decoded_object(self):
        payload = {"organization": [1, 2]}
        assert resolved(json.dumps(payload)) == resolved(payload) == frozenset({1, 2})

    def test_double_encoded_json_string_denied(self):
        unresolved(json.dumps(json.dumps({"organization": [1]})))

    def test_non_string_keys_denied(self):
        unresolved({1: "organization"})

    def test_unknown_parameter_denied(self):
        unresolved({"bogus_param": [1]})
        unresolved({"organizations": [1]})  # plural/legacy UI key is not a report parameter

    def test_neutral_and_non_org_keys_ignored(self):
        payload = {
            "period": "last_30_days",
            "tz": "UTC",
            "start_date": "2026-01-01",
            "end_date": "2026-01-31",
            "job_type": ["job"],
            "template": [10],
            "select_all_template": True,
            "search_template": ["router"],
            "excluded_template": [10],
            "excluded_search_template": ["router"],
            "project": [7],
            "label": [8],
            "page": 1,
            "page_size": 25,
            "ordering": "-started",
            "report_type": "summary",
            "export_format": "csv",
        }
        assert resolved(payload) == frozenset(VIEWABLE)


class TestViewableArgument:
    def test_global_viewer_unfiltered_is_unrestricted(self):
        result = resolve_saved_report_org_coverage({}, None)
        assert result.kind is OrgCoverageKind.RESOLVED
        assert result.organization_ids is None

    def test_global_viewer_explicit_ids_kept(self):
        assert resolved({"organization": [999]}, None) == frozenset({999})

    def test_global_viewer_select_all_is_unrestricted(self):
        result = resolve_saved_report_org_coverage({"select_all_organization": True}, None)
        assert result.organization_ids is None

    def test_global_viewer_exclusion_cannot_narrow_unrestricted(self):
        result = resolve_saved_report_org_coverage({"excluded_organization": [1]}, None)
        assert result.organization_ids is None

    def test_empty_viewable_set(self):
        assert resolved({}, set()) == frozenset()

    def test_invalid_viewable_set_denied(self):
        unresolved({}, "all")  # not a container of ints
        unresolved({}, {1, "2"})
        unresolved({}, {True})
        unresolved({}, 5)


class TestAndSelection:
    def test_unfiltered_uses_full_visible_set(self):
        assert resolved({}) == frozenset(VIEWABLE)

    def test_select_all_uses_full_visible_set(self):
        assert resolved({"select_all_organization": True}) == frozenset(VIEWABLE)
        assert resolved({"select_all_organization": "true"}) == frozenset(VIEWABLE)
        assert resolved({"select_all_organization": 1}) == frozenset(VIEWABLE)

    def test_select_all_wins_over_explicit_ids(self):
        assert resolved({"select_all_organization": True, "organization": [1]}) == frozenset(VIEWABLE)

    def test_explicit_ids_narrow(self):
        assert resolved({"organization": [2]}) == frozenset({2})
        assert resolved({"organization": [1, 2, 2]}) == frozenset({1, 2})
        assert resolved({"organization": "2"}) == frozenset({2})  # scalar, like the query string parser

    def test_explicit_ids_outside_visible_set_denied(self):
        # A sole mismapped ID must not silently empty the result.
        unresolved({"organization": [99]})
        unresolved({"organization": [1, 99]})

    def test_explicit_ids_invalid_denied(self):
        unresolved({"organization": ["abc"]})
        unresolved({"organization": [1.5]})
        unresolved({"organization": [True]})
        unresolved({"organization": ["1", "x"]})

    def test_explicit_empty_list_matches_parser(self):
        # The parser treats an empty explicit list with no search as "no positive filter".
        assert resolved({"organization": []}) == frozenset(VIEWABLE)

    def test_explicit_null_matches_parser(self):
        assert resolved({"organization": None}) == frozenset(VIEWABLE)
        assert resolved({"organization": [None, 2]}) == frozenset({2})

    def test_search_term_unresolved_even_with_explicit_ids(self):
        # IDs and search are unioned by the parser; never assume they intersect.
        unresolved({"organization": [1], "search_organization": ["router"]})
        unresolved({"search_organization": ["router"]})

    def test_blank_search_terms_ignored(self):
        assert resolved({"organization": [1], "search_organization": ["", "   "]}) == frozenset({1})
        assert resolved({"search_organization": []}) == frozenset(VIEWABLE)

    def test_scalar_null_search_treated_as_absent(self):
        # ReportParams.getlist returns [] for a missing/null parameter.
        assert resolved({"search_organization": None}) == frozenset(VIEWABLE)
        assert resolved({"organization": [1], "search_organization": None}) == frozenset({1})
        assert resolved({"search_organization": [None, ""]}) == frozenset(VIEWABLE)


class TestOrGroup:
    def test_or_organization_alone_narrows(self):
        assert resolved({"or__organization": [2]}) == frozenset({2})

    def test_or_organization_intersects_explicit_ids(self):
        assert resolved({"organization": [1, 2], "or__organization": [2, 3]}) == frozenset({2})

    def test_or_organization_empty_no_constraint(self):
        assert resolved({"or__organization": []}) == frozenset(VIEWABLE)

    def test_or_organization_only_nulls_no_constraint(self):
        assert resolved({"or__organization": [None]}) == frozenset(VIEWABLE)

    def test_non_org_or_clause_forces_full_visible_set(self):
        assert resolved({"or__organization": [2], "or__template": [10]}) == frozenset(VIEWABLE)
        assert resolved({"or__organization": [2], "or__label": [10]}) == frozenset(VIEWABLE)
        assert resolved({"or__organization": [2], "or__project": [10]}) == frozenset(VIEWABLE)

    def test_empty_non_org_or_clause_does_not_constrain(self):
        # The parser drops falsy OR parameter lists, so an empty or__template narrows nothing.
        assert resolved({"or__organization": [2], "or__template": []}) == frozenset({2})

    def test_non_org_or_clause_widens_even_with_unparseable_values(self):
        # Conservative: any non-empty non-org clause widens the OR group, even bool/float/unparseable values.
        assert resolved({"or__organization": [2], "or__template": [True]}) == frozenset(VIEWABLE)
        assert resolved({"or__organization": [2], "or__template": [False]}) == frozenset(VIEWABLE)
        assert resolved({"or__organization": [2], "or__template": [1.5]}) == frozenset(VIEWABLE)
        assert resolved({"or__organization": [2], "or__template": ["abc"]}) == frozenset(VIEWABLE)
        assert resolved({"or__organization": [2], "or__template": ["10"]}) == frozenset(VIEWABLE)
        assert resolved({"or__organization": [2], "or__project": [2.0]}) == frozenset(VIEWABLE)
        assert resolved({"or__organization": [2], "or__label": [10], "organization": [1, 2]}) == frozenset({1, 2})
        assert resolved({"or__organization": [2], "or__template": 10}) == frozenset(VIEWABLE)  # scalar clause

    def test_non_org_or_clause_with_only_nulls_or_blanks_does_not_widen(self):
        # Nulls and blank strings carry no clause, like ReportParams.getlist drops them.
        assert resolved({"or__organization": [2], "or__template": None}) == frozenset({2})
        assert resolved({"or__organization": [2], "or__template": [None]}) == frozenset({2})
        assert resolved({"or__organization": [2], "or__template": ["", "  "]}) == frozenset({2})

    def test_or_organization_invalid_denied(self):
        unresolved({"or__organization": ["abc"]})
        unresolved({"or__organization": [1.5]})
        unresolved({"or__organization": [True]})

    def test_or_organization_unknown_id_denied(self):
        unresolved({"or__organization": [99]})
        unresolved({"organization": [1], "or__organization": [99]})

    def test_disjoint_and_or_selections_resolve_empty(self):
        # Empty covered set: no org is covered, which does not prove the report reads no rows.
        assert resolved({"organization": [1], "or__organization": [2]}) == frozenset()


class TestExclusions:
    def test_numeric_exclusion_subtracted(self):
        assert resolved({"excluded_organization": [1]}) == frozenset({2, 3})
        assert resolved({"organization": [1, 2], "excluded_organization": [2]}) == frozenset({1})
        assert resolved({"or__organization": [1, 2], "excluded_organization": [1]}) == frozenset({2})

    def test_exclusion_can_empty_the_result(self):
        assert resolved({"organization": [1], "excluded_organization": [1]}) == frozenset()

    def test_unparseable_exclusions_retained_not_dropped(self):
        assert resolved({"organization": [1, 2], "excluded_organization": ["x", None, 2.5]}) == frozenset({1, 2})
        assert resolved({"organization": [1, 2], "excluded_organization": ["2"]}) == frozenset({1})

    def test_excluded_search_terms_ignored(self):
        # excluded_search_* only narrows the runtime selection; ignoring it stays conservative.
        assert resolved({"organization": [1], "excluded_search_organization": ["router"]}) == frozenset({1})
        assert resolved({"excluded_search_organization": ["router"]}) == frozenset(VIEWABLE)


class TestUiReplayablePayloads:
    """Array-of-strings JSON payloads (what the UI replays) resolve like their query-string equivalents."""

    def test_ui_json_string_resolves(self):
        payload = json.dumps({"organization": ["2"], "period": ["last_30_days"], "tz": ["UTC"]})
        assert resolved(payload) == frozenset({2})

    def test_select_all_true_in_array_widens_like_query_string(self):
        assert resolved({"select_all_organization": ["true"]}) == frozenset(VIEWABLE)
        assert resolved({"select_all_organization": ["false"], "organization": ["2"]}) == frozenset({2})
        assert resolved({"select_all_organization": []}) == frozenset(VIEWABLE)


class TestParserOrderMirror:
    """Stored filters resolve exactly as the report parser orders its clauses."""

    @pytest.mark.parametrize(
        ("payload", "expected"),
        [
            ({}, frozenset(VIEWABLE)),  # no positive params
            ({"select_all_organization": True}, frozenset(VIEWABLE)),
            ({"organization": [1]}, frozenset({1})),
            ({"organization": [1], "or__organization": [1, 2]}, frozenset({1})),  # AND ∩ OR
            ({"organization": [1], "or__template": [5]}, frozenset({1})),  # org-neutral OR does not widen orgs
            ({"or__organization": [1, 3], "or__template": [5]}, frozenset(VIEWABLE)),  # non-org OR widens
            ({"select_all_organization": True, "excluded_organization": [3]}, frozenset({1, 2})),
        ],
    )
    def test_parser_order(self, payload, expected):
        assert resolved(payload) == expected


def test_legacy_json_string_with_everything():
    payload = {
        "organization": [1, 2],
        "or__organization": [2],
        "excluded_organization": [2],
        "select_all_template": True,
        "period": "last_7_days",
    }
    assert resolved(json.dumps(payload)) == frozenset()
