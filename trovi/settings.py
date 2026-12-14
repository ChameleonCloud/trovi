"""
Django settings for trovi project.

For more information on this file, see
https://docs.djangoproject.com/en/3.2/topics/settings/

For the full list of settings and their values, see
https://docs.djangoproject.com/en/3.2/ref/settings/
"""

import logging
import os
import secrets
from pathlib import Path

# Build paths inside the project like this: BASE_DIR / 'subdir'.
import sys
from urllib.parse import urlparse

from celery.schedules import crontab

BASE_DIR = Path(__file__).resolve().parent.parent


# Quick-start development settings - unsuitable for production
# See https://docs.djangoproject.com/en/3.2/howto/deployment/checklist/

# SECURITY WARNING: keep the secret key used in production secret!
SECRET_KEY = os.getenv(
    "DJANGO_SECRET_KEY",
    "django-insecure-a-+g)^dtso--4cnaw*dlnst3fq+x$znmp=u$*39y2-h6q8=ejm",
)

# SECURITY WARNING: don't run with debug turned on in production!
DEBUG = os.environ.get("DJANGO_ENV", "DEBUG").upper() == "DEBUG"
logging.basicConfig(level=logging.DEBUG if DEBUG else logging.INFO)

# Security settings
SECURE_HSTS_SECONDS = 155520011
SECURE_HSTS_PRELOAD = True
SECURE_HSTS_INCLUDE_SUBDOMAINS = True
SESSION_COOKIE_SECURE = True
CSRF_COOKIE_SECURE = True
# Reverse-Proxy configuration
SECURE_SSL_REDIRECT = False
# Tells Django that connections with X-Forwarded-Proto: https are secure
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
# Don't require users to end URLs with a slash
APPEND_SLASH = True

TROVI_FQDN = os.getenv("TROVI_FQDN", "localhost")
TROVI_PORT = os.getenv("TROVI_PORT", "8808")

ALLOWED_HOSTS = [
    "localhost",
    "127.0.0.1",
    TROVI_FQDN,
    *filter(None, os.getenv("TROVI_EXTRA_ALLOWED_HOSTS", "").split(",")),
]

# Artifact storage
CHAMELEON_KEYSTONE_ENDPOINT = os.getenv("CHAMELEON_KEYSTONE_ENDPOINT")
CHAMELEON_SWIFT_TEMP_URL_KEY = os.getenv("CHAMELEON_SWIFT_TEMP_URL_KEY")
os.environ["CHAMELEON_SWIFT_TEMP_URL_KEY"] = CHAMELEON_SWIFT_TEMP_URL_KEY
CHAMELEON_SWIFT_CONTAINER = os.getenv("CHAMELEON_SWIFT_CONTAINER", "trovi-dev")
CHAMELEON_JUPYTERHUB_URL = os.getenv(
    "CHAMELEON_JUPYTERHUB_URL", "https://jupyter.chameleoncloud.org"
)
CHAMELEON_SWIFT_USERNAME = os.getenv("CHAMELEON_SWIFT_USERNAME")
CHAMELEON_SWIFT_PASSWORD = os.getenv("CHAMELEON_SWIFT_PASSWORD")
CHAMELEON_SWIFT_PROJECT_NAME = os.getenv("CHAMELEON_SWIFT_PROJECT_NAME")
CHAMELEON_SWIFT_PROJECT_DOMAIN_NAME = os.getenv("CHAMELEON_SWIFT_PROJECT_DOMAIN_NAME")
CHAMELEON_SWIFT_USER_DOMAIN_NAME = os.getenv(
    "CHAMELEON_SWIFT_USER_DOMAIN_NAME", "default"
)
CHAMELEON_SWIFT_REGION_NAME = os.getenv("CHAMELEON_SWIFT_REGION_NAME", "CHI@UC")

ZENODO_URL = os.getenv("ZENODO_URL", "https://zenodo.org")
ZENODO_DEFAULT_ACCESS_TOKEN = os.getenv("ZENODO_DEFAULT_ACCESS_TOKEN")

AUTH_TROVI_TOKEN_LIFESPAN_SECONDS = 300

AUTH_TROVI_ADMIN_USERS = set(os.getenv("TROVI_ADMIN_USERS", "").split(","))

ARTIFACT_STORAGE_FILENAME_MAX_LENGTH = 256

TROVI_SUPPORT_FULL_NAME = os.getenv(
    "TROVI_SUPPORT_FULL_NAME", "Contact Chameleon Support"
)
TROVI_SUPPORT_EMAIL = os.getenv("TROVI_SUPPORT_EMAIL", "help@chameleoncloud.org")
TROVI_SUPPORT_AFFILIATION = os.getenv("TROVI_SUPPORT_AFFILIATION", "Chameleon Cloud")

# Artifact policy
# Max reproduction requests should ideally never be lowered, only raised.
# Lowering the value will require complex custom migration logic
ARTIFACT_SHARING_MAX_REPRO_REQUESTS = 10

ARTIFACT_RECENT_METRICS_DAYS = int(os.getenv("ARTIFACT_RECENT_METRICS_DAYS", 90))

# Whether artifact verification requires a launch to be present. We may want to
# disable this once we have "generic" artifacts.
ARTIFACT_VERIFICATION_REQUIRES_LAUNCH = (
    os.getenv("ARTIFACT_VERIFICATION_REQUIRES_LAUNCH", "true").lower() == "true"
)

#####
#
# Email Configuration
#
#####
EMAIL_BACKEND = "django.core.mail.backends.smtp.EmailBackend"
EMAIL_HOST = os.getenv("SMTP_HOST", "localhost")
EMAIL_PORT = os.getenv("SMTP_PORT", 25)
EMAIL_HOST_USER = os.getenv("SMTP_USER", "")
EMAIL_HOST_PASSWORD = os.getenv("SMTP_PASSWORD", "")
EMAIL_USE_TLS = os.getenv("SMTP_USE_TLS", "false").lower() == "true"
DEFAULT_FROM_EMAIL = os.getenv("DEFAULT_FROM_EMAIL", f"no-reply@{TROVI_FQDN}")
TROVI_COMMENT_NOTIFICATIONS_ENABLED = (
    os.getenv("TROVI_COMMENT_NOTIFICATIONS_ENABLED", "true").lower() == "true"
)

# User News Outage Notification
OUTAGE_NOTIFICATION_EMAIL = os.getenv("OUTAGE_NOTIFICATION_EMAIL", "")

# Authentication
CHAMELEON_KEYCLOAK_SERVER_URL = os.environ.get("CHAMELEON_KEYCLOAK_SERVER_URL")
CHAMELEON_KEYCLOAK_REALM_NAME = os.environ.get("CHAMELEON_KEYCLOAK_REALM_NAME")
CHAMELEON_KEYCLOAK_TROVI_ADMIN_CLIENT_ID = os.environ.get(
    "CHAMELEON_KEYCLOAK_TROVI_ADMIN_CLIENT_ID"
)
CHAMELEON_KEYCLOAK_TROVI_ADMIN_CLIENT_SECRET = os.environ.get(
    "CHAMELEON_KEYCLOAK_TROVI_ADMIN_CLIENT_SECRET"
)
CHAMELEON_KEYCLOAK_DEFAULT_SIGNING_ALGORITHM = "RS256"

# Application definition

INSTALLED_APPS = [
    # Core
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    # Plugins
    "rest_framework",
    "drf_spectacular",
    "corsheaders",
    # Trovi
    "trovi.apps.TroviConfig",
    "trovi.api.apps.ApiConfig",
    "trovi.auth.apps.AuthConfig",
    "trovi.docs.apps.DocsConfig",
    "trovi.meta.apps.MetaConfig",
    "trovi.storage.apps.StorageConfig",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "corsheaders.middleware.CorsMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

CORS_ALLOW_ALL_ORIGINS = True

ROOT_URLCONF = "trovi.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "trovi.wsgi.application"


DATETIME_FORMAT = "%Y-%m-%dT%H:%M%Z"
USE_TZ = True

REST_FRAMEWORK = {
    "DEFAULT_PERMISSION_CLASSES": [],
    "DEFAULT_RENDERER_CLASSES": [
        "rest_framework.renderers.JSONRenderer",
        "rest_framework.renderers.BrowsableAPIRenderer",
    ],
    "EXCEPTION_HANDLER": "trovi.common.handlers.trovi_exception_handler",
    "DATETIME_FORMAT": DATETIME_FORMAT,
    "DATETIME_INPUT_FORMATS": [DATETIME_FORMAT],
    "USE_TZ": USE_TZ,
    "ORDERING_PARAM": "sort_by",
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "trovi.common.authenticators.AlwaysFailAuthentication"
    ],
    "DEFAULT_SCHEMA_CLASS": "trovi.common.schema.TroviAPIViewSetAutoSchema",
}


# Database
# https://docs.djangoproject.com/en/3.2/ref/settings/#databases
TESTING = "test" in sys.argv or "test_coverage" in sys.argv

if not TESTING and os.getenv("DB_ENGINE"):
    DATABASES = {
        "default": {
            "ENGINE": os.getenv("DB_ENGINE"),
            "NAME": os.getenv("DB_NAME"),
            "HOST": os.getenv("DB_HOST"),
            "PORT": os.getenv("DB_PORT"),
            "USER": os.getenv("DB_USER"),
            "PASSWORD": os.getenv("DB_PASSWORD"),
        }
    }
else:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": BASE_DIR / "db.sqlite3",
        }
    }


# Password validation
# https://docs.djangoproject.com/en/3.2/ref/settings/#auth-password-validators

AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.CommonPasswordValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.NumericPasswordValidator",
    },
]

FILE_UPLOAD_HANDLERS = [
    "trovi.storage.handlers.StreamingFileUploadHandler",
    "django.core.files.uploadhandler.MemoryFileUploadHandler",
]

# Internationalization
# https://docs.djangoproject.com/en/3.2/topics/i18n/

LANGUAGE_CODE = "en-us"

TIME_ZONE = "UTC"

USE_I18N = True


# Static files (CSS, JavaScript, Images)
# https://docs.djangoproject.com/en/3.2/howto/static-files/

STATIC_URL = "/static/"
STATIC_ROOT = os.environ.get("STATIC_ROOT", "/static")

# Default primary key field type
# https://docs.djangoproject.com/en/3.2/ref/settings/#default-auto-field

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

#####
#
# Logger config
#
#####
LOG_LEVEL = os.getenv("DJANGO_LOG_LEVEL", "INFO")
LOG_VERBOSITY = os.getenv("DJANGO_LOG_VERBOSITY", "SHORT")
SQL_LEVEL = os.getenv("DJANGO_SQL_LEVEL", "INFO")
SQL_VERBOSITY = os.getenv("DJANGO_SQL_VERBOSITY", "SHORT")
CONSOLE_WIDTH = os.getenv("DJANGO_LOG_WIDTH", 100)
CONSOLE_INDENT = os.getenv("DJANGO_LOG_INDENT", 2)

# Ensure Python `warnings` are ingested by logging infra
logging.captureWarnings(True)

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "filters": {
        "require_debug_true": {
            "()": "django.utils.log.RequireDebugTrue",
        },
    },
    "formatters": {
        "default_short": {
            "format": "[DJANGO] %(levelname)s %(name)s.%(funcName)s: %(message)s"
        },
        "default_verbose": {
            "format": "[DJANGO] %(levelname)s %(asctime)s %(module)s %(name)s.%(funcName)s: %(message)s"
        },
        "sql_short": {
            "format": "[DJANGO-SQL] [%(duration).3f] %(sql)s",
        },
        "sql_verbose": {
            "()": "util.sql_format.SQLFormatter",
            "format": "[DJANGO-SQL] [%(duration).3f] %(statement)s",
        },
    },
    "handlers": {
        "console": {
            "level": LOG_LEVEL,
            "class": "logging.StreamHandler",
            "formatter": f"default_{LOG_VERBOSITY.lower()}",
        },
        "console-sql": {
            "filters": ["require_debug_true"],
            "level": SQL_LEVEL,
            "class": "logging.StreamHandler",
            "formatter": f"sql_{SQL_VERBOSITY.lower()}",
        },
    },
    "loggers": {
        "default": {"handlers": ["console"], "level": "DEBUG"},
        "console": {"handlers": ["console"], "level": "DEBUG"},
        "django": {"handlers": ["console"], "level": "INFO"},
        "py.warnings": {
            "handlers": ["console"],
            "level": "WARNING",
            "propagate": True,
        },
        "django.db.backends": {
            "handlers": ["console-sql"],
            "level": "DEBUG",
            "propagate": False,
        },
        "pipeline": {"handlers": ["console"], "level": "INFO"},
        "pytas": {"handlers": ["console"], "level": "INFO"},
        "chameleon_cms_integrations": {"handlers": ["console"], "level": "INFO"},
        "openid": {"handlers": ["console"], "level": "INFO"},
        "chameleon": {"handlers": ["console"], "level": "INFO"},
        "auth": {"handlers": ["console"], "level": "INFO"},
        "tas": {"handlers": ["console"], "level": "INFO"},
        "projects": {"handlers": ["console"], "level": "INFO"},
        "sharing_portal": {"handlers": ["console"], "level": "INFO"},
        "allocations": {"handlers": ["console"], "level": "INFO"},
        "chameleon_mailman": {"handlers": ["console"], "level": "INFO"},
        "util": {"handlers": ["console"], "level": "INFO"},
    },
}

# Testing
TEST_RUNNER = "util.test.SampleDataTestRunner"

# Documentation
SPECTACULAR_SETTINGS = {
    "TITLE": "Trovi API",
    "DESCRIPTION": "A collection of shared artifacts.",
    "VERSION": "0",
    "SERVERS": [{"url": f"https://{TROVI_FQDN}"}],
}

# Constraints
URN_MAX_CHARS = 254
GITHUB_USERNAME_MAX_CHARS = 40
GITHUB_REPO_NAME_MAX_CHARS = 40
GIT_BRANCH_NAME_MAX_CHARS = 28
SLUG_MAX_CHARS = 16
EMAIL_ADDRESS_MAX_CHARS = 254
SHARING_KEY_LENGTH = 33

AUTH_TROVI_TOKEN_LIFESPAN_SECONDS = 300  # 5 minutes
AUTH_JWT_MAX_FIELD_LENGTH = 255
# In prod, JWT signing keys should be ephemeral, tied on Trovi's runtime.
# This serves the purpose of both rotating keys over time,
# and ensuring that all keys from before a particular revision
# are automatically revoked
AUTH_TROVI_TOKEN_SIGNING_KEY = os.environ.get(
    "TROVI_TOKEN_SIGNING_KEY", secrets.token_urlsafe(nbytes=256)
)
AUTH_TROVI_TOKEN_SIGNING_ALGORITHM = "HS256"
AUTH_IDP_SIGNING_KEY_REFRESH_RETRY_ATTEMPTS = 5
AUTH_IDP_SIGNING_KEY_REFRESH_RETRY_SECONDS = 2
AUTH_TOKEN_CONVERSION_CACHE_SIZE = 256
AUTH_ISSUERS = {
    urlparse(CHAMELEON_KEYCLOAK_SERVER_URL).netloc: "chameleon",
}

# Allows admins to write artifacts via the API without any validation.
# Useful for correcting mistakes, or niche use cases such as data migration.
# HIGHLY RECOMMEND LEAVING THIS OFF unless absolutely required.
ARTIFACT_ALLOW_ADMIN_FORCED_WRITES = (
    os.getenv("TROVI_ARTIFACT_ALLOW_ADMIN_FORCED_WRITES", "false").lower() == "true"
)

ARTIFACT_TITLE_MAX_CHARS = 140
ARTIFACT_SHORT_DESCRIPTION_MAX_CHARS = 200
ARTIFACT_LONG_DESCRIPTION_MAX_CHARS = 5000

ARTIFACT_TAG_MAX_CHARS = 32

ARTIFACT_AUTHOR_NAME_MAX_CHARS = 200
ARTIFACT_AUTHOR_AFFILIATION_MAX_CHARS = 200

ARTIFACT_LINK_LABEL_MAX_CHARS = 40

ARTIFACT_SETUP_LABEL_MAX_CHARS = 100

ARTIFACT_VIDEO_URL_MAX_CHARS = 2048

ARTIFACT_PUBLICATION_TITLE_MAX_CHARS = 500
ARTIFACT_PUBLICATION_AUTHORS_MAX_CHARS = 1000
ARTIFACT_PUBLICATION_VENUE_MAX_CHARS = 300
ARTIFACT_PUBLICATION_DOI_MAX_CHARS = 255
ARTIFACT_PUBLICATION_URL_MAX_CHARS = 2048

ARTIFACT_COMMENT_MAX_CHARS = 5000

ARTIFACT_JUPYTERHUB_DEFAULT_URL = os.getenv(
    "ARTIFACT_JUPYTERHUB_DEFAULT_URL",
    "https://github.com/ChameleonCloud/trovi_external_artifacts_deployment.git",
)

STORAGE_BACKEND_AUTH_RETRY_ATTEMPTS = 5

RO_CRATE_FILENAME = "trovi.json"
GITHUB_ACCESS_TOKEN = os.getenv("GITHUB_ACCESS_TOKEN")

# Artifact contents summaries
# Turning this off stops new downloads and LLM calls, but still serves summaries
TROVI_SUMMARY_ENABLED = os.getenv("TROVI_SUMMARY_ENABLED", "true").lower() == "true"
TROVI_SUMMARY_TIME_LIMIT_SECONDS = 600
TROVI_SUMMARY_MAX_ARCHIVE_BYTES = int(
    os.getenv("TROVI_SUMMARY_MAX_ARCHIVE_BYTES", 1024**3)
)
TROVI_SUMMARY_MAX_FILES = 2000
# Archives are listed in full to pick which files to show, which takes memory
TROVI_SUMMARY_MAX_MEMBERS = 100_000
# Notebooks are parsed whole to pull out their cell sources
TROVI_SUMMARY_MAX_NOTEBOOK_BYTES = 10 * 1024**2
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
OPENAI_API_BASE_URL = os.getenv(
    "OPENAI_API_BASE_URL", "https://ai.tejas.tacc.utexas.edu/"
)
OPENAI_MODEL_NAME = os.getenv("OPENAI_MODEL_NAME", "gpt-oss-20b")

# Celery Configuration
CELERY_BROKER_URL = os.getenv("CELERY_BROKER_URL", "redis://localhost:6379/0")
CELERY_RESULT_BACKEND = os.getenv("CELERY_RESULT_BACKEND", "redis://localhost:6379/0")
CELERY_ACCEPT_CONTENT = ["application/json"]
CELERY_TASK_SERIALIZER = "json"
CELERY_RESULT_SERIALIZER = "json"
CELERY_TIMEZONE = "UTC"
CELERY_BEAT_SCHEDULE = {
    # Moves the recent metrics window forward, and repairs drift from edits
    # made outside the API, such as in the admin
    "refresh-metrics": {"task": "RefreshMetrics", "schedule": crontab(minute=0)},
}
# Summaries download archives and call the LLM, so they get their own worker
# instead of delaying comment emails and crawls
CELERY_TASK_ROUTES = {"SummarizeVersion": {"queue": "summaries"}}
