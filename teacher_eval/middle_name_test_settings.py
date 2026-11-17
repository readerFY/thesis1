"""Settings isolated to the copied project and eval_system_test rehearsal DB."""

from .settings import *  # noqa: F403

INSTALLED_APPS = ["accounts.apps.AccountsConfig", *INSTALLED_APPS]  # noqa: F405
AUTH_USER_MODEL = "accounts.User"

# This override takes precedence over MYSQL_DATABASE from the copied .env.
DATABASES = {  # noqa: F405
    **DATABASES,  # noqa: F405
    "default": {
        **DATABASES["default"],  # noqa: F405
        "NAME": "eval_system_test",
    },
    "original_readonly_check": {
        **DATABASES["default"],  # noqa: F405
        "NAME": "eval_system_db",
    },
}
