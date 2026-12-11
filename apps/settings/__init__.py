"""
This is the initialization for the apps.settings module.
don't declare settings here, declare the settings in one of
the following places:

Read Only (overridable)

- `metrics_service/settings.py` - Framework defaults

Editable:

- `apps/settings/defaults.py` - Defaults for the whole project
- `apps/core/settings.py` - Core settings, DAB related settings
- `apps/*/settings.py` - Each app settings in the loading order
- `apps/settings/{mode}.py` - Settings specific to the current `METRICS_SERVICE_MODE`
- `settings.local.py` - For local settings (git ignored)
- `/etc/ansible-automation-platform/metrics_service/` - for prod environment overrides
- `METRICS_SERVICE_` prefixed environment variables

Declaring Settings:

To merge with previously defined setting use any Dynaconf merging markers:

`@merge`, `@merge_unique`, `@insert` on string values and
`dynaconf_merge` or `dynaconf_merge_unique` on data structures.

Examples:

```python
INSTALLED_APPS = "@merge_unique new_app"
MIDDLEWARES = "@insert 1 my_second_middleware"
DATABASES__default__PORT = 1234
LOGGING__loggers = {
    "dynaconf_merge": True,
    "foobar": {...}
}
```

To defer the settings definition to post load use a hook:

```python
from dynaconf import post_hook

@post_hook
def add_foo_at_the_end_of_settings_loading(settings) -> dict:
    return {"LATE_SETTING": "value"}
```

Post-hooks run after DAB and all settings override layers. Register applications in
`apps/settings/defaults.py` or through `DEV_INSTALLED_APPS` so DAB can apply their
conditional defaults; post-hooks must not add applications. Post-hooks are for deriving
or normalizing dependent settings from the completed configuration. Direct
`METRICS_SERVICE_*` values remain authoritative inputs, except where a documented
post-hook intentionally derives a containing setting, such as production JSON logging.

"""

# Must be empty, declare your settings on a separate file.
