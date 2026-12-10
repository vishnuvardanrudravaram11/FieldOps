"""Base settings shared by every environment. All secrets/config come from the environment."""
import os
import sys
from datetime import timedelta
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

BASE_DIR = Path(__file__).resolve().parent.parent.parent  # .../src
if str(BASE_DIR / "apps") not in sys.path:
    sys.path.insert(0, str(BASE_DIR / "apps"))


def env(name: str, default: str | None = None, required: bool = False) -> str | None:
    value = os.environ.get(name, default)
    if required and not value:
        raise RuntimeError(f"Environment variable {name} is required.")
    return value


def env_bool(name: str, default: bool = False) -> bool:
    return str(os.environ.get(name, str(default))).strip().lower() in {"1", "true", "yes", "on"}


def env_int(name: str, default: int, *, minimum: int = 0) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return max(minimum, int(raw.strip()))
    except ValueError:
        return default


def env_list(name: str, default: str = "") -> list[str]:
    return [item.strip() for item in os.environ.get(name, default).split(",") if item.strip()]


def database_from_url(url: str) -> dict:
    parsed = urlparse(url)
    if parsed.scheme not in {"postgres", "postgresql"}:
        raise RuntimeError("DATABASE_URL must be a PostgreSQL URL (postgres://...). PostgreSQL is mandatory.")
    query = parse_qs(parsed.query)
    options = {"sslmode": query["sslmode"][0]} if "sslmode" in query else {}
    port = str(parsed.port or 5432)
    disable_prepared = env_bool("DB_DISABLE_PREPARED_STATEMENTS", port == "6543")
    if disable_prepared:
        options["prepare_threshold"] = None
    db_config = {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": parsed.path.lstrip("/"),
        "USER": unquote(parsed.username or ""),
        "PASSWORD": unquote(parsed.password or ""),
        "HOST": parsed.hostname or "localhost",
        "PORT": port,
        "CONN_MAX_AGE": env_int("DB_CONN_MAX_AGE", 60, minimum=0),
        "CONN_HEALTH_CHECKS": env_bool("DB_CONN_HEALTH_CHECKS", False),
        "ATOMIC_REQUESTS": False,  # transactions are explicit in the service layer
        "OPTIONS": options,
    }
    if disable_prepared or env_bool("DB_DISABLE_SERVER_SIDE_CURSORS", port == "6543"):
        db_config["DISABLE_SERVER_SIDE_CURSORS"] = True
    return db_config


SECRET_KEY = env("DJANGO_SECRET_KEY", required=True)
DEBUG = env_bool("DJANGO_DEBUG", False)
ALLOWED_HOSTS = env_list("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1,testserver")
for _host in (".onrender.com", "fieldops.onrender.com", "fieldops-qry5.onrender.com", "fieldops-vpd-nb4u.onrender.com", "fieldops-4rja.onrender.com"):
    if _host not in ALLOWED_HOSTS:
        ALLOWED_HOSTS.append(_host)

CSRF_TRUSTED_ORIGINS = env_list("DJANGO_CSRF_TRUSTED_ORIGINS")
for _origin in (
    "https://*.onrender.com",
    "https://fieldops.onrender.com",
    "https://fieldops-qry5.onrender.com",
    "https://fieldops-vpd-nb4u.onrender.com",
    "https://fieldops-4rja.onrender.com",
    "http://localhost:8000",
    "http://127.0.0.1:8000",
):
    if _origin not in CSRF_TRUSTED_ORIGINS:
        CSRF_TRUSTED_ORIGINS.append(_origin)
SITE_BASE_URL = env("SITE_BASE_URL", "http://localhost:8000")

INSTALLED_APPS = [
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    # third party
    "rest_framework",
    "rest_framework_simplejwt",
    "rest_framework_simplejwt.token_blacklist",
    "drf_spectacular",
    "django_filters",
    "corsheaders",
    "axes",
    # FieldOps Nexus foundation apps (HPE module ids are traceability only: see docs/TRACEABILITY.md)
    "apps.core",
    "apps.accounts",
    "apps.tenancy",
    "apps.rbac",
    "apps.audit",
    "apps.notifications",
    "apps.files",
    "apps.sites",
    "apps.assets",
    "apps.identification",
    "apps.incidents",
    "apps.workorders",
    "apps.inventory",
    "apps.maintenance",
    "apps.sla",
    "apps.contracts",
    "apps.checklists",
    "apps.portal",
    "apps.workspace",
    "apps.dashboards",
    "apps.ui",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.middleware.gzip.GZipMiddleware",
    "corsheaders.middleware.CorsMiddleware",
    "apps.core.middleware.AuthPrefixRewriteMiddleware",
    "apps.core.middleware.RequestIdMiddleware",
    "apps.core.csp.ContentSecurityPolicyMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "apps.core.middleware.SessionIdleTimeoutMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "apps.tenancy.middleware.TenantContextMiddleware",
    "apps.core.middleware.TimezoneMiddleware",
    "apps.core.middleware.SecurityCacheControlMiddleware",
    "axes.middleware.AxesMiddleware",
]

ROOT_URLCONF = "config.urls"
WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "apps.ui.context_processors.shell",
                "apps.core.csp.csp_nonce",
            ],
        },
    }
]

DATABASES = {"default": database_from_url(env("DATABASE_URL", required=True))}
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# --- Auth -------------------------------------------------------------------------------------
AUTH_USER_MODEL = "accounts.User"
# Email uniqueness is enforced case-insensitively by a functional UniqueConstraint (Lower(email)),
# which Django's W004 check cannot see.
SILENCED_SYSTEM_CHECKS = ["auth.W004"]
AUTHENTICATION_BACKENDS = [
    "axes.backends.AxesStandaloneBackend",  # login throttling / lockout (must be first)
    "django.contrib.auth.backends.ModelBackend",
]
PASSWORD_HASHERS = [
    "apps.accounts.hashers.FieldOpsArgon2PasswordHasher",
    "django.contrib.auth.hashers.Argon2PasswordHasher",
    "django.contrib.auth.hashers.PBKDF2PasswordHasher",
    "django.contrib.auth.hashers.PBKDF2SHA1PasswordHasher",
    "django.contrib.auth.hashers.ScryptPasswordHasher",
]
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator", "OPTIONS": {"min_length": 12}},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]
PASSWORD_RESET_TIMEOUT = 60 * 60 * 24 * 3  # invitation / activation links valid for 3 days
LOGIN_URL = "accounts:login"
LOGIN_REDIRECT_URL = "ui:home"
LOGOUT_REDIRECT_URL = "accounts:login"

# --- Rate limiting / throttling toggles (Default: True = enabled for security & brute-force protection)
RATE_LIMITING_ENABLED = env_bool("RATE_LIMITING_ENABLED", True)

# --- Login throttling (django-axes) -- see docs/DECISIONS.md D-023 and docs/INCIDENT_2026-10-03_LOGIN.md
# Number of reverse proxies in front of Django that append to X-Forwarded-For (Nginx locally = 1). 0 = ignore header.
TRUSTED_PROXY_COUNT = int(env("TRUSTED_PROXY_COUNT", "1" if env("RENDER", "") else "0"))
TRUST_CLOUDFLARE_HEADERS = env_bool("TRUST_CLOUDFLARE_HEADERS", bool(env("RENDER", "") or env("RENDER_EXTERNAL_HOSTNAME", "")))
AXES_ENABLED = env_bool("AXES_ENABLED", True)
AXES_HANDLER = "axes.handlers.database.AxesDatabaseHandler"
AXES_FAILURE_LIMIT = 5
AXES_COOLOFF_TIME = timedelta(minutes=15)
# ONE combined key (username AND ip). A flat list like ["username","ip_address"] would mean "lock on EITHER",
# letting one noisy client lock out everybody sharing its IP (or one username lock every IP).
AXES_LOCKOUT_PARAMETERS = [["username", "ip_address"]]
# Django's authenticate() receives the login identifier under the key "username" (our USERNAME_FIELD is email).
AXES_USERNAME_FORM_FIELD = "username"
AXES_USERNAME_CALLABLE = "apps.core.net.axes_username"  # lower-cased/stripped
AXES_CLIENT_IP_CALLABLE = "apps.core.net.client_ip"
AXES_LOCKOUT_TEMPLATE = "accounts/locked.html"
AXES_RESET_ON_SUCCESS = True
AXES_DISABLE_ACCESS_LOG = True  # Auth events are persisted in immutable AuditLog (accounts.signals)
# DEF-004 fix: ensure lockout returns HTTP 429 (Too Many Requests) consistently
AXES_HTTP_RESPONSE_CODE = 429
# Do not reset failure counter on a lockout response — prevents counter clearing after the first lockout
AXES_RESET_COOL_OFF_ON_FAILURE_DURING_LOCKOUT = False

# --- Sessions / cookies / security ------------------------------------------------------------
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
SESSION_COOKIE_AGE = 60 * 60 * 12
SESSION_IDLE_TIMEOUT_SECONDS = int(env("DJANGO_SESSION_IDLE_TIMEOUT_SECONDS", "300"))
SESSION_ENGINE = "django.contrib.sessions.backends.cached_db"
SESSION_CACHE_ALIAS = "default"
CSRF_COOKIE_SAMESITE = "Lax"
SECURE_CONTENT_TYPE_NOSNIFF = True
SECURE_REFERRER_POLICY = "same-origin"
X_FRAME_OPTIONS = "DENY"
CORS_ALLOWED_ORIGINS = env_list("DJANGO_CORS_ALLOWED_ORIGINS")
CORS_ALLOW_CREDENTIALS = False

# --- Cache / Redis ----------------------------------------------------------------------------
_raw_redis_url = env("REDIS_URL", "").strip()
_VALID_REDIS_SCHEMES = ("redis://", "rediss://", "unix://")

if _raw_redis_url and any(_raw_redis_url.startswith(s) for s in _VALID_REDIS_SCHEMES):
    REDIS_URL = _raw_redis_url
elif _raw_redis_url and ":" in _raw_redis_url and " " not in _raw_redis_url and not _raw_redis_url.startswith(("http://", "https://")):
    REDIS_URL = f"redis://{_raw_redis_url}"
else:
    REDIS_URL = ""

if REDIS_URL:
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.redis.RedisCache",
            "LOCATION": REDIS_URL,
            "KEY_PREFIX": "fieldops",
            "OPTIONS": {
                "socket_connect_timeout": 2,
                "socket_timeout": 2,
            },
        }
    }
else:
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "KEY_PREFIX": "fieldops",
        }
    }

# --- Shared login-throttle counter store --------------------------------------------------------
# The documented 10/min login rate limit (docs/AUTH_RBAC_FOUNDATION.md §9.3) must hold
# across workers and instances. Redis is used when configured; otherwise the database,
# so the counter stays shared even on deployments without a cache service. Before this
# existed the limit silently degraded to per-process memory when REDIS_URL was absent
# (QA run 2026-11-10, DEF-002: 13 rapid bad logins were all answered 401).
if REDIS_URL:
    CACHES["login_throttle"] = {
        "BACKEND": "django.core.cache.backends.redis.RedisCache",
        "LOCATION": REDIS_URL,
        "KEY_PREFIX": "fieldops-login-throttle",
    }
else:
    CACHES["login_throttle"] = {
        "BACKEND": "django.core.cache.backends.db.DatabaseCache",
        "LOCATION": "core_login_throttle",
        "KEY_PREFIX": "fieldops-login-throttle",
        "OPTIONS": {"MAX_ENTRIES": 50000, "CULL_FREQUENCY": 3},
    }

# --- Celery -----------------------------------------------------------------------------------
CELERY_BROKER_URL = env("CELERY_BROKER_URL", REDIS_URL or "memory://")
CELERY_RESULT_BACKEND = None
CELERY_TASK_ACKS_LATE = True
CELERY_TASK_TIME_LIMIT = 60 * 10
CELERY_TIMEZONE = "UTC"
CELERY_BROKER_CONNECTION_RETRY_ON_STARTUP = True
CELERY_TASK_DEFAULT_QUEUE = "default"
CELERY_TASK_ROUTES = {
    "apps.core.tasks.process_integration_events": {"queue": "integrations"},
}
CELERY_BEAT_SCHEDULE = {
    "clear-expired-sessions": {
        "task": "apps.core.tasks.clear_expired_sessions",
        "schedule": 60 * 60 * 24,
    },
    "generate-due-maintenance": {
        "task": "apps.maintenance.tasks.fan_out_maintenance",
        "schedule": 60 * 15,
    },
    "monitor-sla": {
        "task": "apps.sla.tasks.fan_out_sla_monitor",
        "schedule": 60,
    },
    "contract-renewal-alerts": {
        "task": "apps.contracts.tasks.fan_out_renewal_alerts",
        "schedule": 60 * 60 * 12,
    },
    "inventory-reorder-alerts": {
        "task": "apps.inventory.tasks.fan_out_reorder_alerts",
        "schedule": 60 * 60 * 6,
    },
    "process-scheduled-organization-deletions": {
        "task": "apps.tenancy.tasks.process_scheduled_deletions",
        "schedule": 60 * 60,
    },
    "process-integration-outbox": {
        "task": "apps.core.tasks.process_integration_events",
        "schedule": 30,
    },
    "archive-report-snapshots": {
        "task": "apps.dashboards.tasks.archive_periodic_report_snapshots",
        "schedule": 60 * 60 * 24,
    },
}

# --- Email ------------------------------------------------------------------------------------
EMAIL_BACKEND = env("EMAIL_BACKEND", "django.core.mail.backends.console.EmailBackend")
DEFAULT_FROM_EMAIL = env("DEFAULT_FROM_EMAIL", "FieldOps Nexus <no-reply@fieldops.local>")
EMAIL_HOST = env("EMAIL_HOST", "")
EMAIL_PORT = int(env("EMAIL_PORT", "587"))
EMAIL_HOST_USER = env("EMAIL_HOST_USER", "")
EMAIL_HOST_PASSWORD = env("EMAIL_HOST_PASSWORD", "")
EMAIL_USE_TLS = env_bool("EMAIL_USE_TLS", True)
EMAIL_TIMEOUT = int(env("EMAIL_TIMEOUT", "20"))  # never let a blocked SMTP port hang a worker
BREVO_API_KEY = env("BREVO_API_KEY", "")
BREVO_API_URL = env("BREVO_API_URL", "https://api.brevo.com/v3/smtp/email")

# --- I18N -------------------------------------------------------------------------------------
LANGUAGE_CODE = "en-us"
TIME_ZONE = env("TIME_ZONE", "Asia/Kolkata")
USE_I18N = True
USE_TZ = True

# --- Static / media ---------------------------------------------------------------------------
STATIC_URL = "/static/"
STATICFILES_DIRS = [BASE_DIR / "static"]
STATIC_ROOT = BASE_DIR.parent / "staticfiles"
MEDIA_URL = "/media/"
MEDIA_ROOT = Path(env("MEDIA_ROOT", str(BASE_DIR.parent / "media")))
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage"},
}
# Uploads (asset documents, work order / incident evidence, portal attachments). Local disk by default; set
# AWS_STORAGE_BUCKET_NAME to store them in an S3-compatible bucket (Supabase Storage in production: Render's disk is
# ephemeral). The bucket stays PRIVATE: files are only ever served through the permission-checked download view.
if env("AWS_STORAGE_BUCKET_NAME", ""):
    STORAGES["default"] = {
        "BACKEND": "storages.backends.s3.S3Storage",
        "OPTIONS": {
            "bucket_name": env("AWS_STORAGE_BUCKET_NAME"),
            "endpoint_url": env("AWS_S3_ENDPOINT_URL", "") or None,
            "region_name": env("AWS_S3_REGION_NAME", "") or None,
            "access_key": env("AWS_ACCESS_KEY_ID", ""),
            "secret_key": env("AWS_SECRET_ACCESS_KEY", ""),
            "addressing_style": "path",
            "signature_version": "s3v4",
            "default_acl": None,
            "querystring_auth": True,
            "file_overwrite": False,
        },
    }
UPLOAD_MAX_BYTES = int(env("UPLOAD_MAX_BYTES", str(10 * 1024 * 1024)))
DATA_UPLOAD_MAX_MEMORY_SIZE = 1 * 1024 * 1024
FILE_UPLOAD_PERMISSIONS = 0o640

# --- DRF / OpenAPI ----------------------------------------------------------------------------
REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "apps.accounts.auth.FieldOpsJWTAuthentication",
        "rest_framework.authentication.SessionAuthentication",
    ],
    "DEFAULT_PERMISSION_CLASSES": ["rest_framework.permissions.IsAuthenticated"],
    "DEFAULT_RENDERER_CLASSES": ["rest_framework.renderers.JSONRenderer"],
    "DEFAULT_PAGINATION_CLASS": "apps.core.api.StandardPagination",
    "PAGE_SIZE": 25,
    "DEFAULT_FILTER_BACKENDS": ["django_filters.rest_framework.DjangoFilterBackend"],
    "DEFAULT_SCHEMA_CLASS": "apps.core.schema.FieldOpsAutoSchema",
    "EXCEPTION_HANDLER": "apps.core.api.exception_handler",
    "NUM_PROXIES": max(TRUSTED_PROXY_COUNT, 0),
    "DEFAULT_THROTTLE_CLASSES": [
        "apps.core.throttling.SafeAnonRateThrottle",
        "apps.core.throttling.SafeUserRateThrottle",
    ] if RATE_LIMITING_ENABLED else [],
    "DEFAULT_THROTTLE_RATES": {
        "anon": "30/min" if RATE_LIMITING_ENABLED else "100000/min",
        "user": "600/min" if RATE_LIMITING_ENABLED else "100000/min",
        "login": "10/min",
        "refresh": "60/min",
        "token_resolve": "60/min",
    },
}
SIMPLE_JWT = {
    "ACCESS_TOKEN_LIFETIME": timedelta(minutes=15),
    "REFRESH_TOKEN_LIFETIME": timedelta(days=1),
    "ROTATE_REFRESH_TOKENS": True,
    "BLACKLIST_AFTER_ROTATION": True,
    "UPDATE_LAST_LOGIN": False,  # Updated once via user_logged_in signal cleanly
    "AUTH_HEADER_TYPES": ("Bearer",),
}
SPECTACULAR_SETTINGS = {
    "TITLE": "FieldOps Nexus API",
    "DESCRIPTION": "Multi-tenant Enterprise Asset, Maintenance & Field Service ERP. "
    "All tenant data is scoped to the caller's active organization.",
    "VERSION": "1.0.0",
    "SERVE_INCLUDE_SCHEMA": False,
    "SERVE_PERMISSIONS": ["rest_framework.permissions.AllowAny"],  # docs/schema list endpoint names only, never tenant data (D: public docs for testers)
    "COMPONENT_SPLIT_REQUEST": True,
    "PREPROCESSING_HOOKS": [
        "apps.core.schema.filter_api_v1_endpoints",
    ],
    "POSTPROCESSING_HOOKS": [
        "drf_spectacular.hooks.postprocess_schema_enums",
        "apps.core.schema.strip_unused_path_parameters",
    ],
    "ENUM_NAME_OVERRIDES": {
        "SiteStatusEnum": "apps.sites.models.Status",
        "MembershipStatusEnum": "apps.tenancy.models.Membership.Status",
        "OrganizationStatusEnum": "apps.tenancy.models.Organization.Status",
    },
}
ORGANIZATION_HEADER = "X-Organization"  # API clients select the active organization by slug

# --- Logging (structured JSON with request correlation) ---------------------------------------
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "filters": {"request_id": {"()": "apps.core.logging.RequestIdFilter"}},
    "formatters": {"json": {"()": "apps.core.logging.JsonFormatter"}},
    "handlers": {"console": {"class": "logging.StreamHandler", "formatter": "json", "filters": ["request_id"]}},
    "root": {"handlers": ["console"], "level": env("LOG_LEVEL", "INFO")},
    "loggers": {
        "django.request": {"handlers": ["console"], "level": "WARNING", "propagate": False},
        "django.security": {"handlers": ["console"], "level": "WARNING", "propagate": False},
    },
}

# --- Read Response & Aggregation Cache --------------------------------------------------------
READ_CACHE_ENABLED = env_bool("READ_CACHE_ENABLED", bool(REDIS_URL))
READ_CACHE_TTL = int(env("READ_CACHE_TTL", "25"))
