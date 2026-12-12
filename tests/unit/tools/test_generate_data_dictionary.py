import json
import re

from tools.generate_data_dictionary import DEFAULT_OUTPUT, DEFAULT_SCHEMA, discovery_collectors, generate


def load_schema():
    return json.loads(DEFAULT_SCHEMA.read_text())


def test_generated_dictionary_matches_the_committed_openapi_schema():
    schema = load_schema()
    generated = generate(schema, DEFAULT_SCHEMA)

    assert DEFAULT_OUTPUT.read_text() == generated


def test_generated_dictionary_documents_every_enabled_collector():
    schema = load_schema()
    generated = generate(schema, DEFAULT_SCHEMA)
    collectors = discovery_collectors(schema)

    headings = re.findall(r"^### `([^`]+)`$", generated, re.MULTILINE)

    assert headings == [collector["name"] for collector in collectors]
    assert len(headings) == 33
    assert "Source: `tools/openapi-schema/openapi.json`" in generated
    assert "`GET /api/metrics/v1/analytics/`" in generated
    assert "The platform health check is `/metrics/health/`" in generated
    assert "it is not `/api/metrics/v1/health/`." in generated
    assert "metrics-service.json" not in generated
