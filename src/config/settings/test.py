"""Test settings. Uses a dedicated PostgreSQL database (Django prefixes it with test_)."""
import os
import secrets

os.environ.setdefault("DJANGO_SECRET_KEY", secrets.token_urlsafe(50))  # ephemeral, never persisted

# ENV-001: Test settings use TEST_DATABASE_URL if explicitly provided, else local test PostgreSQL
_test_db_url = os.environ.get("TEST_DATABASE_URL") or "postgres://fieldops:fieldops@127.0.0.1:5432/fieldops"
os.environ["DATABASE_URL"] = _test_db_url

from .base import *  # noqa: E402,F401,F403

TIME_ZONE = "UTC"
DEBUG = False
TESTING = True
PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]  # speed only; tests only
CACHES = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
CELERY_TASK_ALWAYS_EAGER = True
CELERY_TASK_EAGER_PROPAGATES = True
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
}
MEDIA_ROOT = BASE_DIR.parent / ".pytest_media"  # noqa: F405
ALLOWED_HOSTS = [
    "testserver",
    "localhost",
    ".onrender.com",
    "fieldops.onrender.com",
    "fieldops-qry5.onrender.com",
    "fieldops-vpd-nb4u.onrender.com",
    "fieldops-4rja.onrender.com",
]
AXES_ENABLED = True
RATE_LIMITING_ENABLED = True
REST_FRAMEWORK = {  # noqa: F405
    **REST_FRAMEWORK,  # noqa: F405
    "DEFAULT_THROTTLE_CLASSES": [],
    "DEFAULT_THROTTLE_RATES": {"anon": "10000/min", "user": "10000/min", "login": "10/min", "refresh": "10000/min", "token_resolve": "10000/min"},
}
LOGGING["root"]["level"] = "WARNING"  # noqa: F405
MIDDLEWARE = [m for m in MIDDLEWARE if "whitenoise" not in m]  # noqa: F405
WORKORDER_PROVISIONAL_CHECKLIST_ENABLED = True
READ_CACHE_ENABLED = False
