"""
Dispatcherd configuration utilities for metrics service.

This module provides utilities for configuring dispatcherd across different
processes and components of the metrics service.
"""

import logging
import os
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

MSSQL_ENGINE = "ansible_base.backends.mssql"
SCHEDULER_INTERVAL = 15


def pyodbc_connection_from_django(using: str = "default", **kwargs: Any) -> Any:
    """Borrow Django's SQL Server connection for transactional publication."""
    import pyodbc
    from ansible_base.lib.mssql.vendor import is_mssql
    from django.db import connections

    database = connections[using]
    database.validate_thread_sharing()
    database.ensure_connection()
    database.validate_no_broken_transaction()
    if not is_mssql(database) or not isinstance(database.connection, pyodbc.Connection):
        raise TypeError("SQL Server publishing requires a Django-managed pyodbc connection")
    return database.connection


def _configure_sql_server_broker(config: dict[str, Any], db_config: dict[str, Any]) -> None:
    """Configure Service Broker with the same channels as the PostgreSQL broker."""
    from ansible_base.lib.mssql.notify import sql_server_conn_string_from_settings_dict

    brokers = config.setdefault("brokers", {})
    broker = brokers.pop("pg_notify", {})
    broker.update(brokers.get("sqlserver", {}))
    broker["config"] = {"connection_string": sql_server_conn_string_from_settings_dict(db_config)}
    broker["sync_connection_factory"] = "apps.tasks.dispatcherd_config.pyodbc_connection_from_django"
    brokers["sqlserver"] = broker
    config.setdefault("publish", {})["default_broker"] = "sqlserver"


def get_config_file_path() -> Path:
    """Get the path to the dispatcherd configuration file."""
    # Check if environment variable is set
    config_file = os.environ.get("DISPATCHERD_CONFIG_FILE")
    if config_file:
        return Path(config_file)

    # Default to apps/settings/dispatcherd.yaml in project root
    project_root = Path(__file__).parent.parent.parent
    return project_root / "apps" / "settings" / "dispatcherd.yaml"


def setup_dispatcherd_config() -> None:
    """
    Setup dispatcherd configuration from file or Django settings.

    This function configures dispatcherd to work with the metrics service
    database and task queues. It can be called from any process that needs
    to submit tasks to dispatcherd.

    Database connection settings always come from Django's DATABASES["default"]
    which properly respects METRICS_SERVICE_DATABASES__default__* environment
    variables. The YAML config file is used for other settings (channels,
    queue routing, logging, etc.).
    """
    try:
        import dispatcherd.config

        # Check if already configured
        if hasattr(dispatcherd.config, "_configured") and dispatcherd.config._configured:
            logger.debug("Dispatcherd already configured")
            return

        config_file = get_config_file_path()

        # Fall back to Django settings when the configured file is absent.
        if config_file.exists():
            # Load config file and merge with Django database settings
            logger.info(f"Loading dispatcherd config from file: {config_file}")
            config = _load_config_with_django_db(config_file)
        else:
            # Build config entirely from Django settings
            logger.info("Configuration file not found, using Django settings")
            config = build_config_from_django_settings()

        # Install on every node, including custom YAML and the settings-only fallback.
        producers = config.setdefault("producers", {})
        schedule = producers.setdefault("ScheduledProducer", {}).setdefault("task_schedule", {})
        schedule["apps.tasks.tasks_system.process_due_tasks"] = {
            "schedule": SCHEDULER_INTERVAL,
            "on_duplicate": "discard",
        }
        dispatcherd.config.setup(config)

        # Mark as configured
        dispatcherd.config._configured = True
        logger.info("Dispatcherd configuration completed successfully")

    except ImportError as e:
        logger.error(f"Failed to import dispatcherd: {e}")
        raise
    except Exception as e:
        logger.exception(f"Failed to configure dispatcherd: {e}")
        raise


def _postgres_connection_config(db_config: dict[str, Any]) -> dict[str, Any]:
    """Carry Django's PostgreSQL connection options into the pg_notify broker."""
    options = db_config.get("OPTIONS", {}).copy()
    # These options are consumed by Django, not psycopg.connect().
    for name in ("assume_role", "isolation_level", "pool", "server_side_binding"):
        options.pop(name, None)
    return {
        **options,
        "dbname": db_config["NAME"],
        "user": db_config["USER"],
        "password": db_config["PASSWORD"],
        "host": db_config["HOST"],
        "port": db_config["PORT"],
    }


def _load_config_with_django_db(config_file: Path) -> dict[str, Any]:
    """
    Load dispatcherd config from YAML file but override database settings
    with Django's DATABASES["default"] configuration.

    This ensures database connection settings always come from Django settings
    which properly respects METRICS_SERVICE_DATABASES__default__* environment
    variables via Dynaconf.

    Args:
        config_file: Path to the dispatcherd YAML configuration file

    Returns:
        Configuration dictionary with database settings from Django
    """
    import yaml
    from django.conf import settings as django_settings

    # Load the YAML config file
    with open(config_file) as f:
        config = yaml.safe_load(f) or {}

    # Get database configuration from Django settings
    db_config = django_settings.DATABASES["default"]

    if db_config.get("ENGINE") == MSSQL_ENGINE:
        _configure_sql_server_broker(config, db_config)
        config.setdefault("service", {}).setdefault("task_settings", {})["default_timeout"] = (
            django_settings.TASK_TIMEOUT
        )
        logger.info("Configured dispatcherd with the SQL Server database settings")
        return config

    # Build PostgreSQL connection config from Django settings
    pg_config = _postgres_connection_config(db_config)

    # Ensure brokers section exists
    if "brokers" not in config:
        config["brokers"] = {}
    if "pg_notify" not in config["brokers"]:
        config["brokers"]["pg_notify"] = {}

    # Override database config with Django settings
    config["brokers"]["pg_notify"]["config"] = pg_config

    # Override task timeout with Django setting
    config.setdefault("service", {}).setdefault("task_settings", {})["default_timeout"] = django_settings.TASK_TIMEOUT

    logger.info(
        f"Configured dispatcherd with Django database settings: "
        f"{pg_config['host']}:{pg_config['port']}/{pg_config['dbname']}"
    )

    return config


def build_config_from_django_settings() -> dict[str, Any]:
    """
    Build dispatcherd configuration from Django database settings.

    Returns:
        Dictionary containing dispatcherd configuration
    """
    try:
        from django.conf import settings as django_settings

        # Get database configuration
        db_config = django_settings.DATABASES["default"]

        if db_config.get("ENGINE") == MSSQL_ENGINE:
            config = {
                "version": 2,
                "brokers": {"pg_notify": {"channels": ["dashboard", "maintenance", "metrics"]}},
                "service": {
                    "pool_kwargs": {"max_workers": 4},
                    "task_settings": {"default_timeout": django_settings.TASK_TIMEOUT},
                },
            }
            _configure_sql_server_broker(config, db_config)
            logger.info("Built dispatcherd config for the SQL Server database")
            return config

        # Create PostgreSQL connection config
        pg_config = _postgres_connection_config(db_config)

        # Build dispatcherd configuration
        config = {
            "version": 2,
            "brokers": {
                "pg_notify": {
                    "config": pg_config,
                    "channels": [
                        "dashboard",
                        "maintenance",
                        "metrics",
                    ],
                },
            },
            "service": {
                "pool_kwargs": {"max_workers": 4},
                "task_settings": {
                    "default_timeout": django_settings.TASK_TIMEOUT,
                },
            },
        }

        logger.info(
            f"Built dispatcherd config for database: {pg_config['host']}:{pg_config['port']}/{pg_config['dbname']}"
        )
        return config

    except Exception as e:
        logger.exception(f"Failed to build config from Django settings: {e}")
        raise


def ensure_dispatcherd_configured() -> None:
    """
    Ensure dispatcherd is configured before attempting to submit tasks.

    This is a convenience function that should be called before any
    dispatcherd operations like submit_task().
    """
    try:
        import dispatcherd.config

        # Check if dispatcherd is configured
        if not hasattr(dispatcherd.config, "_configured") or not dispatcherd.config._configured:
            logger.info("Dispatcherd not configured, setting up configuration...")
            setup_dispatcherd_config()

    except ImportError:
        logger.error("Dispatcherd not available")
        raise
    except Exception as e:
        logger.exception(f"Failed to ensure dispatcherd configuration: {e}")
        raise
