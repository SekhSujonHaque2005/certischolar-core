"""Base Django settings for CertiScholar Core."""
import os
import sys
from pathlib import Path

import dj_database_url
from corsheaders.defaults import default_headers

BASE_DIR = Path(__file__).resolve().parent.parent.parent


def _load_dotenv(path: Path) -> None:
    if "pytest" in sys.modules or not path.is_file():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key:
            os.environ.setdefault(key, val)


_load_dotenv(BASE_DIR / ".env")

TESTING = "pytest" in sys.modules
DEBUG = TESTING or os.getenv("DJANGO_DEBUG", "").strip().lower() in {"1", "true", "yes"}
DJANGO_ADMIN_ENABLED = os.getenv("DJANGO_ADMIN_ENABLED", "true" if DEBUG else "false").strip().lower() in {"1", "true", "yes"}

def _csv_env(name: str, default: str = "") -> list[str]:
    raw = os.getenv(name, default)
    return [item.strip() for item in raw.split(",") if item.strip()]


SECRET_KEY = os.getenv("DJANGO_SECRET_KEY", "").strip()
if not SECRET_KEY:
    if DEBUG:
        SECRET_KEY = "dev-only-insecure-secret-key-change-me"
    else:
        raise RuntimeError("DJANGO_SECRET_KEY must be set when DJANGO_DEBUG is false")

ALLOWED_HOSTS = _csv_env("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1")
if _render_host := os.getenv("RENDER_EXTERNAL_HOSTNAME", "").strip():
    if _render_host not in ALLOWED_HOSTS:
        ALLOWED_HOSTS.append(_render_host)
CSRF_TRUSTED_ORIGINS = _csv_env("DJANGO_CSRF_TRUSTED_ORIGINS")
CORS_ALLOWED_ORIGINS = _csv_env("DJANGO_CORS_ALLOWED_ORIGINS")
CORS_ALLOW_HEADERS = (*default_headers, "if-match", "idempotency-key")
CORS_EXPOSE_HEADERS = ["ETag", "Idempotency-Replayed", "Location", "X-Request-ID", "Content-Disposition", "X-Document-Mime"]

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "apps.identity",  # Register the schema-checking runserver ahead of staticfiles.
    "django.contrib.staticfiles",
    "corsheaders",
    "rest_framework",
    "apps.institutions",
    "apps.exchange",
    "apps.marketplace",
    "apps.schemes",
    "apps.documents",
    "apps.evaluations",
    "apps.committees",
    "apps.intelligence",
    "apps.notifications",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "certischolar.api.APIBoundaryMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "corsheaders.middleware.CorsMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

DATA_UPLOAD_MAX_MEMORY_SIZE = 256 * 1024
DATA_UPLOAD_MAX_NUMBER_FIELDS = 50
DATA_UPLOAD_MAX_NUMBER_FILES = 1
FILE_UPLOAD_MAX_MEMORY_SIZE = 256 * 1024

ROOT_URLCONF = "certischolar.urls"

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

WSGI_APPLICATION = "certischolar.wsgi.application"
ASGI_APPLICATION = "certischolar.asgi.application"

DATABASE_URL = os.getenv("TEST_DATABASE_URL" if TESTING else "DATABASE_URL", "").strip()
if DATABASE_URL:
    DATABASES = {
        "default": dj_database_url.parse(
            DATABASE_URL,
            conn_max_age=600,
            conn_health_checks=True,
        )
    }
elif DEBUG:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": BASE_DIR / "db.sqlite3",
        }
    }
else:
    raise RuntimeError("DATABASE_URL is required in production.")

AUTH_USER_MODEL = "identity.User"

PASSWORD_HASHERS = [
    "django.contrib.auth.hashers.Argon2PasswordHasher",
    "django.contrib.auth.hashers.PBKDF2PasswordHasher",
    "django.contrib.auth.hashers.PBKDF2SHA1PasswordHasher",
]

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator", "OPTIONS": {"min_length": 8}},
]

LANGUAGE_CODE = "en-us"
TIME_ZONE = "Asia/Kolkata"
USE_I18N = True
USE_TZ = True

STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
if DEBUG:
    STATIC_ROOT.mkdir(parents=True, exist_ok=True)
STORAGES = {
    "staticfiles": {
        "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage" if TESTING
        else "whitenoise.storage.CompressedManifestStaticFilesStorage",
    },
}

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
if not DEBUG:
    if DATABASES["default"]["ENGINE"] != "django.db.backends.postgresql":
        raise RuntimeError("Core requires PostgreSQL in production.")
    SECURE_SSL_REDIRECT = True
    SECURE_REDIRECT_EXEMPT = [r"^healthz$", r"^readyz$"]
    SECURE_HSTS_SECONDS = 31_536_000
    SECURE_HSTS_INCLUDE_SUBDOMAINS = os.getenv("DJANGO_HSTS_INCLUDE_SUBDOMAINS", "").lower() in {"1", "true", "yes"}
    SECURE_HSTS_PRELOAD = os.getenv("DJANGO_HSTS_PRELOAD", "").lower() in {"1", "true", "yes"}
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {"api": {"format": "%(asctime)s %(levelname)s %(name)s %(message)s"}},
    "handlers": {"api_console": {"class": "logging.StreamHandler", "formatter": "api"}},
    "loggers": {"certischolar.api": {"handlers": ["api_console"], "level": "INFO", "propagate": False}},
}

CORE_INTERNAL_SECRET = os.getenv("CORE_INTERNAL_SECRET", "").strip()
AUTH_JWT_SECRET = os.getenv("AUTH_JWT_SECRET", "").strip()
AUTH_PORTAL_ISSUER = os.getenv("AUTH_PORTAL_ISSUER", "https://auth.test" if TESTING else "").strip()
OIDC_REQUIRED_ACR = os.getenv("OIDC_REQUIRED_ACR", "").strip()
OIDC_ISSUER = os.getenv("OIDC_ISSUER", "").strip()
REGISTRATION_NOTICE_VERSION = os.getenv("REGISTRATION_NOTICE_VERSION", "local-preview" if DEBUG else "").strip()
REQUIRE_APPROVED_SCHEME_POLICY = not DEBUG
INTERNAL_ENGINE_SECRET = os.getenv("INTERNAL_ENGINE_SECRET", "").strip()
OUTBOX_ENCRYPTION_KEY = os.getenv("OUTBOX_ENCRYPTION_KEY", "").strip()
DOCUMENT_STORAGE = os.getenv("DOCUMENT_STORAGE", "database" if DEBUG else "disabled").strip()
DOCUMENT_S3_BUCKET = os.getenv("DOCUMENT_S3_BUCKET", "").strip()
DOCUMENT_S3_ENDPOINT = os.getenv("DOCUMENT_S3_ENDPOINT", "").strip()
DOCUMENT_S3_REGION = os.getenv("DOCUMENT_S3_REGION", "").strip()
DOCUMENT_S3_KMS_KEY = os.getenv("DOCUMENT_S3_KMS_KEY", "").strip()
DOCUMENT_B2_BUCKET = os.getenv("DOCUMENT_B2_BUCKET", "").strip()
DOCUMENT_B2_REGION = os.getenv("DOCUMENT_B2_REGION", "").strip()
DOCUMENT_B2_KEY_ID = os.getenv("DOCUMENT_B2_KEY_ID", "").strip()
DOCUMENT_B2_APPLICATION_KEY = os.getenv("DOCUMENT_B2_APPLICATION_KEY", "").strip()
DOCUMENT_CLAMD_SOCKET = os.getenv("DOCUMENT_CLAMD_SOCKET", "").strip()
DOCUMENT_SCAN_REQUIRED = os.getenv("DOCUMENT_SCAN_REQUIRED", "true").strip().lower() not in {"0", "false", "no"}
DOCUMENT_OCR_ENABLED = os.getenv("DOCUMENT_OCR_ENABLED", "").strip().lower() in {"1", "true", "yes"}
DOCUMENT_OCR_LANGUAGES = os.getenv("DOCUMENT_OCR_LANGUAGES", "eng+hin+pan").strip()
DOCUMENT_OCR_MODEL_DIR = os.getenv("DOCUMENT_OCR_MODEL_DIR", "").strip()
DOCUMENT_CREDENTIAL_TRUST_CONFIG = os.getenv("DOCUMENT_CREDENTIAL_TRUST_CONFIG", "").strip()
AI_SPACE_URL = os.getenv("AI_SPACE_URL", "").strip().rstrip("/")
AI_SERVICE_SECRET = os.getenv("AI_SERVICE_SECRET", "").strip()
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "").strip()
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
HF_API_TOKEN = os.getenv("HF_API_TOKEN", "").strip()
ONBOARDING_VERIFICATION_REQUIRED = os.getenv("ONBOARDING_VERIFICATION_REQUIRED", "true").strip().lower() not in {"0", "false", "no"}
SCHEME_SELF_APPROVAL_ALLOWED = os.getenv("SCHEME_SELF_APPROVAL_ALLOWED", "").strip().lower() in {"1", "true", "yes"}
DOCUMENT_VERIFICATION_SANDBOX = os.getenv("DOCUMENT_VERIFICATION_SANDBOX", "").strip().lower() in {"1", "true", "yes"}
if DOCUMENT_VERIFICATION_SANDBOX and not DEBUG:
    raise RuntimeError("The verification sandbox requires a local development configuration.")
PARTNER_EXCHANGE_SANDBOX = os.getenv("PARTNER_EXCHANGE_SANDBOX", "").strip().lower() in {"1", "true", "yes"}
if PARTNER_EXCHANGE_SANDBOX and not DEBUG:
    raise RuntimeError("The partner sandbox requires a local development configuration.")
SOURCE_INGESTION_SANDBOX = os.getenv("SOURCE_INGESTION_SANDBOX", "").strip().lower() in {"1", "true", "yes"}
if SOURCE_INGESTION_SANDBOX and not DEBUG:
    raise RuntimeError("The source ingestion sandbox requires a local development configuration.")
STUDENT_PORTAL_URL = os.getenv("STUDENT_PORTAL_URL", "").strip()
REVIEWER_PORTAL_URL = os.getenv("REVIEWER_PORTAL_URL", "").strip()
COMMITTEE_PORTAL_URL = os.getenv("COMMITTEE_PORTAL_URL", "").strip()
NOTIFY_REDIS_URL = "" if TESTING else os.getenv("NOTIFY_REDIS_URL", "").strip()
NOTIFY_DISPATCH_STREAM = os.getenv("NOTIFY_DISPATCH_STREAM", "certischolar:notify:dispatch").strip()
NOTIFY_SERVICE_URL = "" if TESTING else os.getenv("NOTIFY_SERVICE_URL", "").strip().rstrip("/")
NOTIFY_DIRECT_CRITICAL_EMAIL = os.getenv("NOTIFY_DIRECT_CRITICAL_EMAIL", "").strip().lower() in {"1", "true", "yes"}
NOTIFY_FROM_EMAIL = (os.getenv("FROM_EMAIL", "") or "noreply@certischolar.company").strip()
NOTIFY_FROM_NAME = (os.getenv("FROM_NAME", "") or "CertiScholar").strip()
BREVO_API_KEY = "" if TESTING else os.getenv("BREVO_API_KEY", "").strip()
BREVO_BASE_URL = (os.getenv("BREVO_BASE_URL", "") or "https://api.brevo.com/v3").strip().rstrip("/")
BREVO_FROM_EMAIL = (os.getenv("BREVO_FROM_EMAIL", "") or os.getenv("BREVO_SENDER_EMAIL", "") or NOTIFY_FROM_EMAIL).strip()
BREVO_FROM_NAME = (os.getenv("BREVO_FROM_NAME", "") or os.getenv("BREVO_SENDER_NAME", "") or NOTIFY_FROM_NAME).strip()
MAILJET_API_KEY = "" if TESTING else os.getenv("MAILJET_API_KEY", "").strip()
MAILJET_SECRET_KEY = "" if TESTING else os.getenv("MAILJET_SECRET_KEY", "").strip()
MAILJET_BASE_URL = (os.getenv("MAILJET_BASE_URL", "") or "https://api.mailjet.com/v3.1").strip().rstrip("/")
MAILJET_FROM_EMAIL = (os.getenv("MAILJET_FROM_EMAIL", "") or os.getenv("MAILJET_SENDER_EMAIL", "") or NOTIFY_FROM_EMAIL).strip()
MAILJET_FROM_NAME = (os.getenv("MAILJET_FROM_NAME", "") or os.getenv("MAILJET_SENDER_NAME", "") or NOTIFY_FROM_NAME).strip()
RESEND_API_KEY = "" if TESTING else os.getenv("RESEND_API_KEY", "").strip()
RESEND_BASE_URL = (os.getenv("RESEND_BASE_URL", "") or "https://api.resend.com").strip().rstrip("/")
RESEND_FROM_EMAIL = (os.getenv("RESEND_FROM_EMAIL", "") or os.getenv("RESEND_SENDER_EMAIL", "") or NOTIFY_FROM_EMAIL).strip()
RESEND_FROM_NAME = (os.getenv("RESEND_FROM_NAME", "") or os.getenv("RESEND_SENDER_NAME", "") or NOTIFY_FROM_NAME).strip()
BREVO_WEBHOOK_SECRET = os.getenv("BREVO_WEBHOOK_SECRET", "").strip()
RESEND_WEBHOOK_SECRET = os.getenv("RESEND_WEBHOOK_SECRET", "").strip()

REST_FRAMEWORK = {
    "DEFAULT_RENDERER_CLASSES": [
        "rest_framework.renderers.JSONRenderer",
    ],
}
