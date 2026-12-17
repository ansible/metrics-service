#!/usr/bin/env python3
"""Generate the metrics-service analytics API data dictionary from OpenAPI."""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SCHEMA = ROOT / "tools/openapi-schema/openapi.json"
DEFAULT_OUTPUT = ROOT / "docs/analytics-data-dictionary.md"
PLATFORM_API_ROOT = "/api/metrics/v1"

FieldRow = tuple[str, str, str, str, str]


def resolve(schema: dict[str, Any], components: dict[str, Any]) -> dict[str, Any]:
    """Resolve a local reference and the one-item allOf wrappers we generate."""
    resolved = dict(schema)

    if "$ref" in resolved:
        reference = resolved.pop("$ref")
        base = dict(components[reference.rsplit("/", 1)[-1]])
        base.update(resolved)
        resolved = base

    if "allOf" in resolved and len(resolved["allOf"]) == 1:
        wrapper = dict(resolved)
        nested = resolve(wrapper.pop("allOf")[0], components)
        nested.update(wrapper)
        resolved = nested

    return resolved


def clean(value: str | None) -> str:
    """Make generated text safe for a Markdown table cell."""
    return re.sub(r"\s+", " ", value or "").strip().replace("|", r"\|")


def field_type(schema: dict[str, Any], components: dict[str, Any]) -> str:
    """Render an OpenAPI field type in a compact documentation form."""
    schema = resolve(schema, components)
    if "enum" in schema:
        values = ", ".join(f"`{value}`" for value in schema["enum"])
        result = f"{schema.get('type', 'string')} ({values})"
    elif "oneOf" in schema:
        result = "one of the documented collector payload shapes"
    elif schema.get("type") == "array":
        result = f"array of {field_type(schema.get('items', {}), components)}"
    elif schema.get("type") == "object" or "properties" in schema or "additionalProperties" in schema:
        result = "object"
    elif schema.get("format") == "date-time":
        result = "date-time"
    elif schema.get("format") == "date":
        result = "date"
    else:
        result = schema.get("type", "JSON")
    return result


def description(schema: dict[str, Any]) -> str:
    """Return a field description, including a declared default when useful."""
    text = schema.get("description", "")
    if schema.get("default") is not None:
        suffix = f"Default: `{json.dumps(schema['default'])}`."
        text = f"{text} {suffix}" if text else suffix
    return clean(text)


def flatten_fields(
    schema: dict[str, Any],
    components: dict[str, Any],
    prefix: str = "",
) -> list[FieldRow]:
    """Flatten nested object fields into readable field paths."""
    schema = resolve(schema, components)
    rows: list[FieldRow] = []
    required_fields = set(schema.get("required", []))

    for name, raw_child in schema.get("properties", {}).items():
        child = resolve(raw_child, components)
        path = f"{prefix}{name}"
        rows.append(
            (
                path,
                field_type(child, components),
                "Yes" if name in required_fields else "No",
                "Yes" if child.get("nullable", False) else "No",
                description(child),
            )
        )

        if child.get("type") == "array":
            item = resolve(child.get("items", {}), components)
            if item.get("properties") or item.get("additionalProperties"):
                rows.extend(flatten_fields(item, components, f"{path}[]."))
        elif child.get("properties"):
            rows.extend(flatten_fields(child, components, f"{path}."))
        elif isinstance(child.get("additionalProperties"), dict) and child["additionalProperties"]:
            value = resolve(child["additionalProperties"], components)
            value_prefix = f"{path}.{{key}}"
            if value.get("properties") or value.get("additionalProperties"):
                rows.extend(flatten_fields(value, components, f"{value_prefix}."))
            else:
                rows.append(
                    (
                        value_prefix,
                        field_type(value, components),
                        "No",
                        "Yes" if value.get("nullable", False) else "No",
                        description(value) or "Value associated with the dynamic object key.",
                    )
                )

    return rows


def payload_rows(
    payload_schema: dict[str, Any],
    components: dict[str, Any],
    shape: str,
    key_field: str | None,
) -> list[FieldRow]:
    """Flatten a collector payload while retaining array and object structure."""
    payload_schema = resolve(payload_schema, components)
    if shape == "array":
        return flatten_fields(payload_schema.get("items", {}), components, "[].")
    if key_field:
        value = resolve(payload_schema.get("additionalProperties", {}), components)
        rows: list[FieldRow] = [
            (
                f"{{{key_field}}}",
                "object key",
                "No",
                "No",
                f"Top-level object key identifying the record by `{key_field}`.",
            )
        ]
        value_prefix = f"{{{key_field}}}"
        if value.get("properties") or value.get("additionalProperties"):
            rows.extend(flatten_fields(value, components, f"{value_prefix}."))
        else:
            rows.append(
                (
                    f"{value_prefix}.value",
                    field_type(value, components),
                    "No",
                    "Yes" if value.get("nullable", False) else "No",
                    description(value) or "Value associated with the dynamic object key.",
                )
            )
        return rows
    return flatten_fields(payload_schema, components)


def render_table(rows: list[FieldRow]) -> str:
    """Render field rows as a Markdown table."""
    lines = [
        "| Field | Type | Required | Nullable | Description |",
        "| :---- | :---- | :---- | :---- | :---- |",
    ]
    lines.extend(
        f"| `{field}` | {clean(type_)} | {required} | {nullable} | {text} |"
        for field, type_, required, nullable, text in rows
    )
    return "\n".join(lines)


def component_fields(name: str, components: dict[str, Any]) -> list[FieldRow]:
    """Return a shared component's top-level fields."""
    return flatten_fields(components[name], components)


def analytics_path(spec: dict[str, Any], suffix: str, method: str) -> str:
    """Find one analytics operation by its stable path suffix."""
    matches = [path for path, path_item in spec["paths"].items() if path.endswith(suffix) and method in path_item]
    if len(matches) != 1:
        raise ValueError(f"Expected one {method.upper()} analytics path ending in {suffix!r}, found {matches}")
    return matches[0]


def schema_ref_name(schema: dict[str, Any], context: str) -> str:
    """Return a component name from a direct local OpenAPI reference."""
    reference = schema.get("$ref")
    if not reference:
        raise ValueError(f"Expected a local schema reference for {context}")
    return reference.rsplit("/", 1)[-1]


def operation_schema_name(
    spec: dict[str, Any],
    path: str,
    method: str,
    location: str,
    status: str | None = None,
) -> str:
    """Find the component referenced by an operation request or response."""
    operation = spec["paths"][path][method]
    if location == "request":
        schema = operation["requestBody"]["content"]["application/json"]["schema"]
    else:
        response = operation["responses"][status or "200"]
        schema = response["content"]["application/json"]["schema"]
    return schema_ref_name(schema, f"{method.upper()} {path} {location}")


def discovery_component_name(components: dict[str, Any], root_name: str) -> str:
    """Find the collector item component used by the discovery response."""
    collectors = components[root_name]["properties"]["collectors"]
    return schema_ref_name(collectors["items"], f"{root_name}.collectors")


def payload_union_name(components: dict[str, Any], page_name: str) -> str:
    """Find the polymorphic envelope component used by a paginated response."""
    results = components[page_name]["properties"]["results"]
    return schema_ref_name(results["items"], f"{page_name}.results")


def discovery_collectors(spec: dict[str, Any], root_path: str | None = None) -> list[dict[str, Any]]:
    """Read enabled collector metadata from the OpenAPI discovery example."""
    root_path = root_path or analytics_path(spec, "/analytics/", "get")
    response = spec["paths"][root_path]["get"]["responses"]["200"]
    examples = response["content"]["application/json"]["examples"]
    example = next(iter(examples.values()))["value"]
    collectors = example["collectors"]
    if not collectors:
        raise ValueError("The OpenAPI discovery example contains no collectors")
    return collectors


def envelope_schema(collector: str, components: dict[str, Any], payload_union: str) -> dict[str, Any]:
    """Return the envelope schema mapped to a public collector name."""
    mapping = components[payload_union]["discriminator"]["mapping"]
    try:
        reference = mapping[collector]
    except KeyError as exc:
        raise KeyError(f"No OpenAPI envelope component for {collector}") from exc
    return resolve({"$ref": reference}, components)


def envelope_rows(collectors: list[dict[str, Any]], components: dict[str, Any], payload_union: str) -> list[FieldRow]:
    """Return the shared collection-envelope fields from all collector wrappers."""
    wrappers = [envelope_schema(collector["name"], components, payload_union) for collector in collectors]
    first = wrappers[0]
    properties = first["properties"]
    required_fields = set(first.get("required", []))

    for wrapper in wrappers[1:]:
        if set(wrapper.get("properties", {})) != set(properties):
            raise ValueError("Collector envelope schemas do not expose the same fields")
        if set(wrapper.get("required", [])) != required_fields:
            raise ValueError("Collector envelope schemas have different required fields")

    collector_schema = dict(resolve(properties["collector"], components))
    collector_schema["enum"] = [collector["name"] for collector in collectors]
    collector_schema.pop("default", None)
    collector_schema["description"] = collector_schema.get("description", "").split("\n\n*", 1)[0]
    payload_schema = {"oneOf": [resolve(wrapper["properties"]["payload"], components) for wrapper in wrappers]}

    rows: list[FieldRow] = []
    for name, raw_child in properties.items():
        child = collector_schema if name == "collector" else raw_child
        if name == "payload":
            resolved = resolve(child, components)
            rows.append(
                (
                    name,
                    field_type(payload_schema, components),
                    "Yes" if name in required_fields else "No",
                    "Yes" if resolved.get("nullable", False) else "No",
                    "Collector-specific JSON output; see the collector sections below.",
                )
            )
        else:
            resolved = resolve(child, components)
            rows.append(
                (
                    name,
                    field_type(resolved, components),
                    "Yes" if name in required_fields else "No",
                    "Yes" if resolved.get("nullable", False) else "No",
                    description(resolved),
                )
            )
    return rows


def collector_section(collector: dict[str, Any], components: dict[str, Any], payload_union: str) -> str:
    """Render metadata and payload fields for one collector."""
    name = collector["name"]
    wrapper = envelope_schema(name, components, payload_union)
    payload = resolve(wrapper["properties"]["payload"], components)
    shape = collector["payload_shape"]
    key_field = collector.get("key_field")
    key_text = f"`{key_field}`" if key_field else "null"
    rows = payload_rows(payload, components, shape, key_field)
    return "\n".join(
        [
            clean(collector["description"]),
            "",
            f"- **Mode:** `{collector['mode']}`",
            f"- **Accepts `since`/`until`:** `{str(collector['accepts_since_until']).lower()}`",
            f"- **`payload_shape`:** `{shape}`",
            f"- **`key_field`:** {key_text}",
            "",
            "Payload fields are relative to the payload root. `[]` denotes an array item and "
            "`{key}` denotes a dynamic object key represented by `key_field`.",
            "",
            render_table(rows),
        ]
    )


def source_label(source: Path) -> str:
    """Return a stable source path for the generated header."""
    try:
        return source.resolve().relative_to(ROOT).as_posix()
    except ValueError:
        return source.as_posix()


def generate(spec: dict[str, Any], source: Path) -> str:
    """Generate the complete Markdown data dictionary."""
    components = spec["components"]["schemas"]
    root_path = analytics_path(spec, "/analytics/", "get")
    rows_path = analytics_path(spec, "/analytics/{collector}/", "get")
    collect_path = analytics_path(spec, "/analytics/{collector}/collect/", "post")
    root_name = operation_schema_name(spec, root_path, "get", "response")
    page_name = operation_schema_name(spec, rows_path, "get", "response")
    request_name = operation_schema_name(spec, collect_path, "post", "request")
    response_name = operation_schema_name(spec, collect_path, "post", "response", "200")
    conflict_name = operation_schema_name(spec, collect_path, "post", "response", "409")
    discovery_name = discovery_component_name(components, root_name)
    payload_union = payload_union_name(components, page_name)
    collectors = discovery_collectors(spec, root_path)
    source_path = source_label(source)
    lines = [
        "<!--",
        "GENERATED FILE - DO NOT EDIT MANUALLY.",
        f"Source: `{source_path}`",
        "Command: `uv run --frozen python tools/generate_data_dictionary.py`",
        "",
        "The committed OpenAPI schema uses local development paths under `/api/v1/`.",
        "For AAP platform deployments, use `/api/metrics/v1/` for analytics API URLs.",
        "The platform health check is `/metrics/health/` and maps to the service `/health/`;",
        "it is not `/api/metrics/v1/health/`.",
        "-->",
        "",
        "# Metrics service analytics API data dictionary",
        "",
        "This generated reference describes the JSON contract exposed by the metrics-service "
        "analytics API. It covers discovery metadata, stored collection envelopes, on-demand "
        "collection responses, and the raw payload fields for every enabled collector in the "
        "OpenAPI discovery example.",
        "",
        "The deployed OpenAPI document and discovery response remain authoritative for a "
        "particular metrics-service version. `Required` describes the OpenAPI required-property "
        "list; `Nullable` describes whether a returned property may contain JSON `null`.",
        "",
        "## API responses covered",
        "",
        "| Operation | Status | Data described |",
        "| :---- | :---- | :---- |",
        f"| `GET {PLATFORM_API_ROOT}/analytics/` | `200` | Discovery response and enabled collector metadata. |",
        f"| `GET {PLATFORM_API_ROOT}/analytics/{{collector}}/` | `200` | Paginated collection envelopes and collector payloads. |",
        f"| `POST {PLATFORM_API_ROOT}/analytics/{{collector}}/collect/` | `200` | Existing completed task reused for the requested window. |",
        f"| `POST {PLATFORM_API_ROOT}/analytics/{{collector}}/collect/` | `202` | Collection task created, requeued, or still in flight. |",
        f"| `POST {PLATFORM_API_ROOT}/analytics/{{collector}}/collect/` | `409` | Different collection window already in flight. |",
        "",
        "## Shared discovery response",
        "",
        f"`GET {PLATFORM_API_ROOT}/analytics/` returns a `200` response containing a `collectors` array. "
        "The `key_field` value is null for arrays and fixed-key objects; for keyed objects it "
        "identifies what the top-level object keys represent.",
        "",
        render_table(component_fields(discovery_name, components)),
        "",
        "## Shared collection response",
        "",
        f"`GET {PLATFORM_API_ROOT}/analytics/{{collector}}/` returns a `200` paginated response. "
        "`count` counts stored collection envelopes, not records inside a payload. Each result "
        "has the following shared envelope fields; collector-specific `payload` fields are "
        "documented below.",
        "",
        render_table(component_fields(page_name, components)),
        "",
        "### Collection envelope fields",
        "",
        render_table(envelope_rows(collectors, components, payload_union)),
        "",
        "`since` and `until` describe the collection window, not when the collection ran. Use "
        "`started_at` and `finished_at` for collection execution timing. The envelope `id` "
        "identifies the stored collection row and is distinct from any `id` inside its payload.",
        "",
        "## On-demand collection request and responses",
        "",
        f"`POST {PLATFORM_API_ROOT}/analytics/{{collector}}/collect/` accepts optional JSON "
        "`since` and `until` bounds. Omitted bounds use the mode-specific default; snapshot "
        "collectors reject bounds.",
        "",
        render_table(component_fields(request_name, components)),
        "",
        "The `200` and `202` response bodies have the same fields. The status indicates whether "
        "the resolved task is already completed (`200`) or work is created, requeued, or still "
        "in flight (`202`).",
        "",
        render_table(component_fields(response_name, components)),
        "",
        "A `409` response means another pending or running task covers a different window for the same collector:",
        "",
        render_table(component_fields(conflict_name, components)),
        "",
        "## Collector payloads",
        "",
        "The following sections are generated from the collector-specific OpenAPI components. "
        "For an array payload, `[].field` identifies a field on each array record. For an "
        "object payload with a `key_field`, `{key_field}` identifies the dynamic top-level key "
        "and the fields below it describe each value object.",
        "",
    ]

    for collector in collectors:
        lines.extend(
            [
                f"### `{collector['name']}`",
                "",
                collector_section(collector, components, payload_union),
                "",
            ]
        )

    lines.extend(
        [
            "## Related documentation",
            "",
            "- [Analytics collection](analytics.md)",
            "- [Metrics service documentation](README.md)",
            "",
        ]
    )
    return "\n".join(lines)


def main() -> None:
    """Load OpenAPI JSON and write the generated Markdown dictionary."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--schema", type=Path, default=DEFAULT_SCHEMA)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args()

    spec = json.loads(args.schema.read_text())
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(generate(spec, args.schema))
    sys.stdout.write(f"wrote {args.output} from {args.schema}\n")


if __name__ == "__main__":
    main()
