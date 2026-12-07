import os

from test_denorm_project.settings import *  # noqa

TOX_ENVIRONMENT = os.getenv("TOX_PARALLEL_ENV")
DB_SUFFIX = ""
if TOX_ENVIRONMENT:
    DB_SUFFIX = "_" + TOX_ENVIRONMENT

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": os.getenv("DJANGO_DB_NAME", f"denorm_test{DB_SUFFIX}"),
        "HOST": os.getenv("DJANGO_DB_HOST", os.getenv("DATABASE_HOST", "localhost")),
        "PORT": os.getenv("DJANGO_DB_PORT", os.getenv("DATABASE_PORT", "")),
        "USER": os.getenv("DJANGO_DB_USER", os.getenv("DATABASE_USER", "postgres")),
        "PASSWORD": os.getenv("DJANGO_DB_PASSWORD", os.getenv("DATABASE_PASSWORD", "")),
    }
}

# Django uses psycopg (3) when it is installed and psycopg2 otherwise, so the
# driver under test is chosen by what the environment installs (see tox.ini).
# DENORM_TEST_DRIVER=psycopg2|psycopg3 makes the suite fail fast if the
# environment does not hold the driver it was meant to test.
DENORM_TEST_DRIVER = os.getenv("DENORM_TEST_DRIVER")
if DENORM_TEST_DRIVER:
    from django.db.backends.postgresql.psycopg_any import is_psycopg3

    _active_driver = "psycopg3" if is_psycopg3 else "psycopg2"
    if DENORM_TEST_DRIVER != _active_driver:
        raise RuntimeError(
            f"DENORM_TEST_DRIVER={DENORM_TEST_DRIVER}, but Django uses {_active_driver}: "
            "install only the driver under test (psycopg is preferred when both are)."
        )
