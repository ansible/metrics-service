"""Exercise database defaults through the application's settings loader."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest


def _loaded_settings(overrides, names, config_file=None, local_file=None):
    """Load the real settings once with isolated overrides in a child process."""
    environment = {key: value for key, value in os.environ.items() if not key.startswith("METRICS_SERVICE_")}
    environment["METRICS_TEST_OVERRIDES"] = json.dumps(overrides)
    environment["METRICS_TEST_NAMES"] = json.dumps(names)
    if config_file:
        environment["METRICS_TEST_CONFIG_FILE"] = str(config_file)
    if local_file:
        environment["METRICS_TEST_LOCAL_FILE"] = str(local_file)
    script = """
import json, os
import ansible_base.lib.dynamic_config as dynamic_config
from pathlib import Path
from dynaconf.base import Settings
if os.environ.get('METRICS_TEST_LOCAL_FILE'):
    local_path = Path.cwd() / 'settings.local.py'
    original_exists = Path.exists
    original_load_file = Settings.load_file
    def exists(path):
        return path == local_path or original_exists(path)
    def load_file(settings, path=None, *args, **kwargs):
        if path == local_path:
            path = Path(os.environ['METRICS_TEST_LOCAL_FILE'])
        return original_load_file(settings, path, *args, **kwargs)
    Path.exists = exists
    Settings.load_file = load_file
if os.environ.get('METRICS_TEST_CONFIG_FILE'):
    original = dynamic_config.load_standard_settings_files
    def load_test_config(settings):
        settings.set('ANSIBLE_STANDARD_SETTINGS_FILES', [os.environ['METRICS_TEST_CONFIG_FILE']])
        original(settings)
    dynamic_config.load_standard_settings_files = load_test_config
os.environ.update(json.loads(os.environ['METRICS_TEST_OVERRIDES']))
import metrics_service.settings as module
names = json.loads(os.environ['METRICS_TEST_NAMES'])
print(json.dumps({name: getattr(module, name, None) for name in names}, default=str))
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=Path(__file__).resolve().parents[2],
        env=environment,
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(result.stdout.strip().splitlines()[-1])


def _loaded_databases(overrides, field="OPTIONS", config_file=None, local_file=None):
    databases = _loaded_settings(overrides, ["DATABASES"], config_file, local_file)["DATABASES"]
    return {alias: config[field] for alias, config in databases.items()}


@pytest.mark.unit
@pytest.mark.parametrize("alias", ["default", "awx"])
def test_sql_server_does_not_inherit_postgresql_options(alias):
    databases = _loaded_databases(
        {
            f"METRICS_SERVICE_DATABASES__{alias}__ENGINE": "ansible_base.backends.mssql",
            f"METRICS_SERVICE_DATABASES__{alias}__OPTIONS__driver": "ODBC Driver 18 for SQL Server",
        }
    )

    assert databases[alias] == {"driver": "ODBC Driver 18 for SQL Server"}
    other_alias = "awx" if alias == "default" else "default"
    assert databases[other_alias] == {"sslmode": "prefer"}


@pytest.mark.unit
@pytest.mark.parametrize("alias", ["default", "awx"])
def test_postgresql_options_keep_explicit_sslmode_and_other_options(alias):
    databases = _loaded_databases(
        {
            f"METRICS_SERVICE_DATABASES__{alias}__OPTIONS__sslmode": "verify-full",
            f"METRICS_SERVICE_DATABASES__{alias}__OPTIONS__sslrootcert": "/test/ca.pem",
        }
    )

    assert databases[alias] == {"sslmode": "verify-full", "sslrootcert": "/test/ca.pem"}


@pytest.mark.unit
@pytest.mark.parametrize("alias", ["default", "awx"])
def test_sql_server_preserves_explicit_options_mapping(alias):
    databases = _loaded_databases(
        {
            f"METRICS_SERVICE_DATABASES__{alias}__ENGINE": "ansible_base.backends.mssql",
            f"METRICS_SERVICE_DATABASES__{alias}__OPTIONS": (
                '@json {"driver": "ODBC Driver 18 for SQL Server", "extra_params": "Encrypt=yes"}'
            ),
        }
    )

    assert databases[alias] == {"driver": "ODBC Driver 18 for SQL Server", "extra_params": "Encrypt=yes"}


@pytest.mark.unit
@pytest.mark.parametrize("alias", ["default", "awx"])
def test_sql_server_explicitly_selects_driver_18_by_default(alias):
    databases = _loaded_databases({f"METRICS_SERVICE_DATABASES__{alias}__ENGINE": "ansible_base.backends.mssql"})

    assert databases[alias] == {"driver": "ODBC Driver 18 for SQL Server"}


@pytest.mark.unit
@pytest.mark.parametrize(
    "engine",
    ["django.db.backends.postgresql", "ansible_base.backends.mssql"],
)
def test_config_file_null_options_does_not_crash_the_settings_load(engine, tmp_path):
    """An `options:` key left empty in a YAML config must not crash the settings load.

    The empty value parses as None; without the guard the backend-defaults post hook
    ran `None.setdefault(...)`. After the fix the load completes. The explicit null
    remains an authoritative user input (post-hook values rank below the standard
    settings files), so it resolves to "no options" rather than the injected defaults.
    """
    config_file = tmp_path / "settings.yaml"
    config_file.write_text(f"DATABASES__default__ENGINE: {engine}\nDATABASES__default__OPTIONS:\n")

    databases = _loaded_databases({}, config_file=config_file)

    assert databases["default"] == {}
    assert databases["awx"] == {"sslmode": "prefer"}


@pytest.mark.unit
@pytest.mark.parametrize("value", [None, "odbc driver 18", []])
def test_options_dict_discards_any_non_dict_options_value(value, caplog):
    """A present but non-dict OPTIONS is discarded loudly, not silently.

    The discarded value becomes an empty mapping, so the resolved OPTIONS is empty
    and engine option defaults (for example the ODBC driver on SQL Server) are not
    applied - the operator must be able to see why in the logs.
    """
    import logging

    from apps.settings.defaults import _options_dict

    database = {"ENGINE": "ansible_base.backends.mssql", "OPTIONS": value}

    with caplog.at_level(logging.WARNING, logger="apps.settings.defaults"):
        assert _options_dict(database, alias="default") == {}

    assert database["OPTIONS"] == {}
    assert "DATABASES__default__OPTIONS" in caplog.text


@pytest.mark.unit
def test_options_dict_creates_options_silently_when_absent(caplog):
    """An absent OPTIONS key is the normal default-injection path - no warning."""
    import logging

    from apps.settings.defaults import _options_dict

    database = {"ENGINE": "ansible_base.backends.mssql"}

    with caplog.at_level(logging.WARNING, logger="apps.settings.defaults"):
        assert _options_dict(database, alias="default") == {}

    assert database["OPTIONS"] == {}
    assert caplog.text == ""


@pytest.mark.unit
def test_options_dict_returns_an_existing_dict_without_touching_it(caplog):
    """A valid OPTIONS mapping passes through untouched and unlogged."""
    import logging

    from apps.settings.defaults import _options_dict

    existing = {"driver": "ODBC Driver 18 for SQL Server"}
    database = {"ENGINE": "ansible_base.backends.mssql", "OPTIONS": existing}

    with caplog.at_level(logging.WARNING, logger="apps.settings.defaults"):
        assert _options_dict(database, alias="default") is existing

    assert caplog.text == ""


@pytest.mark.unit
@pytest.mark.parametrize("alias", ["default", "awx"])
def test_postgresql_default_port(alias):
    ports = _loaded_databases({}, "PORT")

    assert str(ports[alias]) == "5432"


@pytest.mark.unit
@pytest.mark.parametrize("alias", ["default", "awx"])
def test_sql_server_defaults_to_its_own_port_without_changing_other_alias(alias):
    ports = _loaded_databases({f"METRICS_SERVICE_DATABASES__{alias}__ENGINE": "ansible_base.backends.mssql"}, "PORT")

    assert str(ports[alias]) == "1433"
    assert str(ports["awx" if alias == "default" else "default"]) == "5432"


@pytest.mark.unit
@pytest.mark.parametrize("alias", ["default", "awx"])
@pytest.mark.parametrize("engine", ["django.db.backends.postgresql", "ansible_base.backends.mssql"])
@pytest.mark.parametrize("port", ["5432", "15433"])
def test_environment_port_overrides_backend_default(alias, engine, port):
    ports = _loaded_databases(
        {
            f"METRICS_SERVICE_DATABASES__{alias}__ENGINE": engine,
            f"METRICS_SERVICE_DATABASES__{alias}__PORT": port,
        },
        "PORT",
    )

    assert str(ports[alias]) == port


@pytest.mark.unit
@pytest.mark.parametrize("alias", ["default", "awx"])
def test_config_file_sql_server_defaults_to_its_own_port(alias, tmp_path):
    config_file = tmp_path / "settings.yaml"
    config_file.write_text(f"DATABASES__{alias}__ENGINE: ansible_base.backends.mssql\n")

    ports = _loaded_databases({}, "PORT", config_file)

    assert str(ports[alias]) == "1433"


@pytest.mark.unit
@pytest.mark.parametrize("alias", ["default", "awx"])
@pytest.mark.parametrize("engine", ["django.db.backends.postgresql", "ansible_base.backends.mssql"])
@pytest.mark.parametrize("port", [5432, 15433])
def test_config_file_port_is_preserved_for_backend(alias, engine, port, tmp_path):
    config_file = tmp_path / "settings.yaml"
    config_file.write_text(f"DATABASES__{alias}__ENGINE: {engine}\nDATABASES__{alias}__PORT: {port}\n")

    ports = _loaded_databases({}, "PORT", config_file)

    assert str(ports[alias]) == str(port)


@pytest.mark.unit
@pytest.mark.parametrize("alias", ["default", "awx"])
def test_environment_port_takes_precedence_over_config_file(alias, tmp_path):
    config_file = tmp_path / "settings.yaml"
    config_file.write_text(
        f"DATABASES__{alias}__ENGINE: ansible_base.backends.mssql\nDATABASES__{alias}__PORT: 15433\n"
    )

    ports = _loaded_databases({f"METRICS_SERVICE_DATABASES__{alias}__PORT": "5432"}, "PORT", config_file)

    assert str(ports[alias]) == "5432"


@pytest.mark.unit
@pytest.mark.parametrize("alias", ["default", "awx"])
def test_sql_server_environment_default_after_local_settings(alias, tmp_path):
    local_file = tmp_path / "settings.local.py"
    local_file.write_text("DEBUG = False\n")

    ports = _loaded_databases(
        {f"METRICS_SERVICE_DATABASES__{alias}__ENGINE": "ansible_base.backends.mssql"},
        "PORT",
        local_file=local_file,
    )

    assert str(ports[alias]) == "1433"


@pytest.mark.unit
@pytest.mark.parametrize("alias", ["default", "awx"])
def test_local_port_is_preserved_when_environment_selects_sql_server(alias, tmp_path):
    local_file = tmp_path / "settings.local.py"
    local_file.write_text(f"DATABASES__{alias}__PORT = 5432\n")

    databases = _loaded_settings(
        {f"METRICS_SERVICE_DATABASES__{alias}__ENGINE": "ansible_base.backends.mssql"},
        ["DATABASES"],
        local_file=local_file,
    )["DATABASES"]

    assert str(databases[alias]["PORT"]) == "5432"
    assert databases[alias]["OPTIONS"] == {"driver": "ODBC Driver 18 for SQL Server"}


@pytest.mark.unit
@pytest.mark.parametrize("alias", ["default", "awx"])
@pytest.mark.parametrize("source", ["local", "yaml", "environment"])
def test_port_precedence_across_local_yaml_and_environment(alias, source, tmp_path):
    local_file = tmp_path / "settings.local.py"
    local_file.write_text(
        f"DATABASES__{alias}__ENGINE = 'ansible_base.backends.mssql'\nDATABASES__{alias}__PORT = 15431\n"
    )
    config_file = tmp_path / "settings.yaml"
    config_file.write_text(f"DATABASES__{alias}__PORT: 15432\n" if source != "local" else "{}\n")
    overrides = {f"METRICS_SERVICE_DATABASES__{alias}__PORT": "5432"} if source == "environment" else {}

    ports = _loaded_databases(overrides, "PORT", config_file, local_file)

    assert str(ports[alias]) == {"local": "15431", "yaml": "15432", "environment": "5432"}[source]


@pytest.mark.unit
@pytest.mark.parametrize("alias", ["default", "awx"])
@pytest.mark.parametrize(
    "source",
    ["local", "yaml"],
)
def test_sql_server_port_default_when_engine_is_in_file(alias, source, tmp_path):
    local_file = tmp_path / "settings.local.py"
    local_file.write_text(
        f"DATABASES__{alias}__ENGINE = 'ansible_base.backends.mssql'\n" if source == "local" else "DEBUG = False\n"
    )
    config_file = tmp_path / "settings.yaml"
    config_file.write_text(f"DATABASES__{alias}__ENGINE: ansible_base.backends.mssql\n" if source == "yaml" else "{}\n")

    databases = _loaded_settings({}, ["DATABASES"], config_file, local_file)["DATABASES"]

    assert str(databases[alias]["PORT"]) == "1433"
    assert databases[alias]["OPTIONS"] == {"driver": "ODBC Driver 18 for SQL Server"}


@pytest.mark.unit
def test_empty_local_file_preserves_normal_settings_and_hooks(tmp_path):
    local_file = tmp_path / "settings.local.py"
    local_file.write_text("# No overrides\n")
    names = [
        "DATABASES",
        "MIDDLEWARE",
        "ALLOWED_HOSTS",
        "LOGGING",
        "SEGMENT_WRITE_KEY",
        "INSTALLED_APPS",
        "REST_FRAMEWORK",
        "ANSIBLE_BASE_OVERRIDDEN_SETTINGS",
    ]

    without_local = _loaded_settings({}, names)
    with_local = _loaded_settings({}, names, local_file=local_file)

    for settings in (without_local, with_local):
        settings["ANSIBLE_BASE_OVERRIDDEN_SETTINGS"] = sorted(settings["ANSIBLE_BASE_OVERRIDDEN_SETTINGS"])
    assert with_local == without_local


@pytest.mark.unit
@pytest.mark.parametrize("use_environment", [False, True])
def test_local_post_hook_observes_dab_yaml_and_environment(use_environment, tmp_path):
    local_file = tmp_path / "settings.local.py"
    local_file.write_text(
        "from dynaconf import post_hook\n"
        "LAYER_VALUE = 'local'\n"
        "@post_hook\n"
        "def capture_layers(settings):\n"
        "    return {'HOOK_SNAPSHOT': {\n"
        "        'value': settings.get('LAYER_VALUE'),\n"
        "        'dab': bool(settings.get('ANSIBLE_BASE_REST_FILTERS_RESERVED_NAMES')),\n"
        "    }}\n"
    )
    config_file = tmp_path / "settings.yaml"
    config_file.write_text("LAYER_VALUE: yaml\n")
    overrides = {"METRICS_SERVICE_LAYER_VALUE": "environment"} if use_environment else {}

    settings = _loaded_settings(overrides, ["LAYER_VALUE", "HOOK_SNAPSHOT"], config_file, local_file)

    expected = "environment" if use_environment else "yaml"
    assert settings["LAYER_VALUE"] == expected
    assert settings["HOOK_SNAPSHOT"] == {"value": expected, "dab": True}


@pytest.mark.unit
@pytest.mark.parametrize("endpoint", [None, "https://collector.example.com:4317"])
def test_observability_requires_collector_endpoint(endpoint):
    overrides = {"METRICS_SERVICE_ANSIBLE_OBSERVABILITY_OTLP_ENDPOINT": endpoint} if endpoint else {}
    settings = _loaded_settings(
        overrides, ["INSTALLED_APPS", "ANSIBLE_OBSERVABILITY_OTLP_ENDPOINT", "ANSIBLE_OBSERVABILITY_SERVICE_NAME"]
    )

    assert ("ansible_base.observability" in settings["INSTALLED_APPS"]) is bool(endpoint)
    assert settings["ANSIBLE_OBSERVABILITY_OTLP_ENDPOINT"] == endpoint
    assert settings["ANSIBLE_OBSERVABILITY_SERVICE_NAME"] == "metrics-service"


@pytest.mark.unit
def test_prometheus_hook_wraps_environment_middleware_after_local_settings(tmp_path):
    local_file = tmp_path / "settings.local.py"
    local_file.write_text("DEBUG = False\n")

    settings = _loaded_settings(
        {"METRICS_SERVICE_MIDDLEWARE": '@json ["example.EnvMiddleware"]'}, ["MIDDLEWARE"], local_file=local_file
    )

    assert settings["MIDDLEWARE"] == [
        "django_prometheus.middleware.PrometheusBeforeMiddleware",
        "example.EnvMiddleware",
        "django_prometheus.middleware.PrometheusAfterMiddleware",
    ]


@pytest.mark.unit
def test_prometheus_hook_does_not_duplicate_existing_middleware(tmp_path):
    local_file = tmp_path / "settings.local.py"
    local_file.write_text("DEBUG = False\n")
    configured = ["django_prometheus.middleware.PrometheusBeforeMiddleware", "example.EnvMiddleware"]

    middleware = _loaded_settings(
        {"METRICS_SERVICE_MIDDLEWARE": f"@json {json.dumps(configured)}"}, ["MIDDLEWARE"], local_file=local_file
    )["MIDDLEWARE"]

    assert middleware == configured


@pytest.mark.unit
def test_prometheus_hook_preserves_dab_middleware_added_after_local_settings(tmp_path):
    local_file = tmp_path / "settings.local.py"
    local_file.write_text('INSTALLED_APPS = "@merge_unique ansible_base.authentication"\n')

    middleware = _loaded_settings({}, ["MIDDLEWARE"], local_file=local_file)["MIDDLEWARE"]

    assert middleware[0] == "django_prometheus.middleware.PrometheusBeforeMiddleware"
    assert middleware[-1] == "django_prometheus.middleware.PrometheusAfterMiddleware"
    assert "ansible_base.authentication.middleware.SocialExceptionHandlerMiddleware" in middleware
    assert "ansible_base.authentication.middleware.AuthenticatorBackendMiddleware" in middleware
    assert middleware.index("ansible_base.authentication.middleware.AuthenticatorBackendMiddleware") < middleware.index(
        "django.contrib.auth.middleware.AuthenticationMiddleware"
    )


@pytest.mark.unit
def test_allowed_hosts_hook_parses_environment_after_local_settings(tmp_path):
    local_file = tmp_path / "settings.local.py"
    local_file.write_text("DEBUG = False\n")

    settings = _loaded_settings(
        {"METRICS_SERVICE_ALLOWED_HOSTS": "one.example, two.example"}, ["ALLOWED_HOSTS"], local_file=local_file
    )

    assert settings["ALLOWED_HOSTS"] == ["one.example", "two.example"]


@pytest.mark.unit
def test_json_logging_hook_sees_yaml_overrides_after_local_settings(tmp_path):
    local_file = tmp_path / "settings.local.py"
    local_file.write_text("DEBUG = False\n")
    config_file = tmp_path / "settings.yaml"
    config_file.write_text("LOGGING__handlers__console__formatter: simple\n")

    logging = _loaded_settings({"METRICS_SERVICE_LOG_FORMAT": "json"}, ["LOGGING"], config_file, local_file)["LOGGING"]

    assert logging["handlers"]["console"]["formatter"] == "json"
    assert logging["formatters"]["json"]["()"] == "apps.core.logging_config.JsonFormatter"


@pytest.mark.unit
def test_segment_hook_uses_key_file_when_yaml_value_is_empty(tmp_path):
    local_file = tmp_path / "settings.local.py"
    local_file.write_text("DEBUG = False\n")
    config_file = tmp_path / "settings.yaml"
    config_file.write_text('SEGMENT_WRITE_KEY: ""\n')
    key_file = tmp_path / "segment-key"
    key_file.write_text("file-key\n")

    settings = _loaded_settings(
        {"METRICS_SERVICE_SEGMENT_WRITE_KEY_FILE": str(key_file)}, ["SEGMENT_WRITE_KEY"], config_file, local_file
    )

    assert settings["SEGMENT_WRITE_KEY"] == "file-key"


@pytest.mark.unit
@pytest.mark.parametrize("source", ["yaml", "environment"])
def test_segment_hook_preserves_configured_key_over_file(source, tmp_path):
    local_file = tmp_path / "settings.local.py"
    local_file.write_text("DEBUG = False\n")
    config_file = tmp_path / "settings.yaml"
    config_file.write_text("SEGMENT_WRITE_KEY: yaml-key\n")
    key_file = tmp_path / "segment-key"
    key_file.write_text("file-key\n")
    overrides = {"METRICS_SERVICE_SEGMENT_WRITE_KEY_FILE": str(key_file)}
    if source == "environment":
        overrides["METRICS_SERVICE_SEGMENT_WRITE_KEY"] = "env-key"

    settings = _loaded_settings(overrides, ["SEGMENT_WRITE_KEY"], config_file, local_file)

    assert settings["SEGMENT_WRITE_KEY"] == ("env-key" if source == "environment" else "yaml-key")
