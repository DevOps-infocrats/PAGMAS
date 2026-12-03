from datetime import date
from functools import lru_cache
from ipaddress import ip_network
from pathlib import Path
from urllib.parse import urlparse

from pydantic import AliasChoices, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_DIR = Path(__file__).resolve().parent.parent
PROJECT_DIR = BACKEND_DIR.parent
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1", "0.0.0.0"}


class Settings(BaseSettings):
    """All configuration comes from environment variables / backend/.env."""

    model_config = SettingsConfigDict(env_file=BACKEND_DIR / ".env", env_file_encoding="utf-8", extra="ignore")

    app_env: str = Field("development", pattern="^(development|production|test)$")
    secret_key: str = Field(..., min_length=32, description="JWT signing key – generate with scripts/generate_env.py")
    # Key rotation: tokens signed with the previous key stay valid until they expire.
    secret_key_previous: str | None = None

    # JWT session tokens
    jwt_algorithm: str = Field("HS256", pattern="^HS(256|384|512)$")
    jwt_issuer: str = Field("pratap-api", min_length=3, max_length=80)
    jwt_audience: str = Field("pratap-dashboard", min_length=3, max_length=80)

    database_url: str = f"sqlite:///{(BACKEND_DIR / 'var' / 'app.db').as_posix()}"
    data_dir: Path = PROJECT_DIR / "data"

    # HTTP / browser security
    cors_origins: list[str] = ["http://localhost:3000"]
    # Default: localhost + 127.0.0.1, plus "testserver" (Starlette TestClient) outside production.
    trusted_hosts: list[str] = []
    # Reverse proxies (the Next.js server / nginx) whose X-Forwarded-For header is trusted: IPs or CIDRs.
    trusted_proxies: list[str] = ["127.0.0.1", "::1"]
    session_ttl_minutes: int = Field(480, ge=5, le=24 * 60)
    cookie_secure: bool | None = None  # defaults to True in production
    login_max_attempts: int = 5  # per (e-mail, IP) per window; per IP: 4x
    login_account_max_attempts: int = 50  # per e-mail from all IPs together (backstop for distributed guessing)
    login_window_seconds: int = 15 * 60
    account_lockout_threshold: int = 10
    account_lockout_minutes: int = 30
    upload_max_mb: int = Field(60, ge=1, le=500)
    # Data uploads (master data / Escalation Matrix): a validated preview waits this long for "Confirm import"; the
    # staged file is deleted afterwards. A workbook may expand to at most this size when unzipped (the real master file
    # ~60 MB) and at most this ratio (real files ~9x) – a much larger expansion is a zip bomb, not a workbook.
    staging_ttl_minutes: int = Field(60, ge=5, le=24 * 60)
    zip_max_uncompressed_mb: int = Field(1024, ge=50, le=20_000)
    zip_max_ratio: int = Field(200, ge=10, le=10_000)
    # Successful imports kept (data rows + file) besides the active one; older ones are pruned
    keep_datasets: int = Field(3, ge=1, le=50)
    # Weekly / monthly availability of earlier uploads kept for this many months before the newest data date, so a file
    # that starts later (only the current week / month) still shows the earlier weeks and months (period_history)
    period_history_months: int = Field(6, ge=1, le=36)
    # Temporary password of users created by the bulk import on User Management (they change it after signing in)
    user_import_password: str = Field("bsnl@1234567", min_length=8, max_length=128)
    # Ticket Management: files of one work submission (PDF, Office, images)
    ticket_file_max_mb: int = Field(20, ge=1, le=200)  # per file
    ticket_upload_max_mb: int = Field(50, ge=1, le=500)  # all files of one submission together
    ticket_max_files: int = Field(10, ge=1, le=50)
    report_timezone: str = "Asia/Kolkata"  # timestamps printed on generated reports
    # The dashboard warns when the active data is older than this many days (a new master data file is due)
    stale_data_days: int = Field(3, ge=1, le=60)

    # Outgoing mail (SMTP). Nothing is sent unless an admin presses "Send Test Mail", or AMC_REPORT_EMAILS_ENABLED is
    # true and an enabled schedule is due. Settings are checked by app.mail.smtp.smtp_status(): a wrong value disables
    # sending (shown on Mail Configuration) instead of stopping the API.
    mail_server: str | None = None
    mail_port: str | None = None  # validated in smtp_status() so a typo cannot stop the API
    mail_use_ssl: bool = False  # implicit TLS (usually port 465)
    mail_use_tls: bool = False  # STARTTLS (usually port 587)
    mail_username: str | None = None
    mail_password: SecretStr | None = None
    mail_default_sender: str | None = None
    mail_timeout_seconds: int = Field(20, ge=3, le=120)
    # Reserved for approval e-mails (none exist in this app yet); it does NOT switch the AMC report e-mails.
    smtp_approval_emails_enabled: bool = False
    # Master switch of the scheduled AMC Conversion e-mails (off by default).
    amc_report_emails_enabled: bool = False
    # AMC Conversion month close: a month's Target / GP Ready / GP Achieved per state are frozen (amc_month_close) once
    # a file whose data date is at least this many days after the month end is loaded. Later files never change them.
    amc_month_close_enabled: bool = True
    amc_month_close_grace_days: int = 3
    # SME / COH tickets (app.tickets.units): GP-wise tickets generated from this day on get them; older ones stay as they are.
    ticket_sme_coh_from: date = date(2026, 12, 2)
    # Master switch of the scheduled O&M Daily Dashboard e-mails (off by default; separate from the AMC switch).
    # "Send test mail" works without it; scheduled sending needs it AND the setting switched on in Mail Configuration.
    om_daily_emails_enabled: bool = False
    # Timezone of the schedules: send times are wall-clock times in this zone.
    mail_timezone: str = "Asia/Kolkata"

    # Business rules (source-defined, see README "Metric definitions")
    healthy_threshold: float = 98.0
    penalty_threshold: float = 90.0  # "Penalty Prone Blocks <90%" in the O&M sheet

    # Administrator login managed from .env (see .env.example). The account is created on start-up
    # when missing; with ADMIN_SYNC_PASSWORD=true its password is reset to the .env value.
    # Prefer ADMIN_PASSWORD_HASH (python scripts/hash_password.py) over a plain ADMIN_PASSWORD.
    admin_email: str | None = Field(None, validation_alias=AliasChoices("ADMIN_EMAIL", "BOOTSTRAP_ADMIN_EMAIL"))
    admin_password: str | None = Field(None, validation_alias=AliasChoices("ADMIN_PASSWORD", "BOOTSTRAP_ADMIN_PASSWORD"))
    admin_password_hash: str | None = Field(None, validation_alias=AliasChoices("ADMIN_PASSWORD_HASH"))
    admin_name: str = Field("Administrator", validation_alias=AliasChoices("ADMIN_NAME"), max_length=120)
    admin_sync_password: bool = Field(False, validation_alias=AliasChoices("ADMIN_SYNC_PASSWORD"))

    @field_validator("secret_key", "secret_key_previous")
    @classmethod
    def _strong_key(cls, v: str | None) -> str | None:
        if v is None or v == "":
            return None
        if "change-me" in v.lower():
            raise ValueError("SECRET_KEY is still the placeholder – run scripts/generate_env.py")
        if len(v) < 32 or len(set(v)) < 16:
            raise ValueError("SECRET_KEY has too little entropy – run scripts/generate_env.py")
        return v

    @field_validator("mail_server", "mail_port", "mail_username", "mail_password", "mail_default_sender", mode="before")
    @classmethod
    def _blank_mail_is_none(cls, v: object) -> object:
        return None if isinstance(v, str) and not v.strip() else v

    @field_validator("admin_email", "admin_password", "admin_password_hash", mode="before")
    @classmethod
    def _blank_is_none(cls, v: object) -> object:
        return None if isinstance(v, str) and not v.strip() else v

    @field_validator("admin_password_hash")
    @classmethod
    def _argon2_hash(cls, v: str | None) -> str | None:
        if v is not None and not v.startswith("$argon2"):
            raise ValueError("ADMIN_PASSWORD_HASH must be an Argon2 hash – create it with scripts/hash_password.py")
        return v

    @field_validator("trusted_proxies")
    @classmethod
    def _proxy_networks(cls, v: list[str]) -> list[str]:
        for p in v:
            try:
                ip_network(p.strip(), strict=False)
            except ValueError:
                raise ValueError(f"TRUSTED_PROXIES entry {p!r} is not an IP address or CIDR network") from None
        return v

    @model_validator(mode="after")
    def _consistent(self) -> "Settings":
        if not self.trusted_hosts:
            self.trusted_hosts = ["localhost", "127.0.0.1"] + ([] if self.is_production else ["testserver"])
        if self.secret_key_previous and self.secret_key_previous == self.secret_key:
            raise ValueError("SECRET_KEY_PREVIOUS must differ from SECRET_KEY")
        if self.admin_password and self.admin_password_hash:
            raise ValueError("Set either ADMIN_PASSWORD or ADMIN_PASSWORD_HASH, not both")
        if self.is_production:
            if self.admin_password:
                raise ValueError("Plain ADMIN_PASSWORD is not allowed in production – remove ADMIN_PASSWORD and set ADMIN_PASSWORD_HASH (python scripts/hash_password.py)")
            if all((urlparse(o).hostname or "") in _LOCAL_HOSTS for o in self.cors_origins):
                raise ValueError('CORS_ORIGINS only lists localhost origins – set CORS_ORIGINS to the public dashboard origin, e.g. ["https://dashboard.example.in"]')
            if "testserver" in self.trusted_hosts:
                raise ValueError("TRUSTED_HOSTS contains 'testserver' – set TRUSTED_HOSTS without it (only the host names the API is reached by)")
            if self.cookie_secure is False:
                raise ValueError("COOKIE_SECURE=false is not allowed in production – set COOKIE_SECURE=true or remove it (HTTPS is required)")
        return self

    @property
    def is_production(self) -> bool:
        return self.app_env == "production"

    @property
    def secure_cookies(self) -> bool:
        return self.is_production if self.cookie_secure is None else self.cookie_secure

    @property
    def raw_dir(self) -> Path:
        return self.data_dir / "raw"

    @property
    def upload_dir(self) -> Path:
        return self.data_dir / "uploads"

    @property
    def staging_dir(self) -> Path:
        """Uploads waiting for "Confirm import" (validated, not imported yet) – never served, removed after the TTL."""
        return self.data_dir / "staging"

    @property
    def ticket_dir(self) -> Path:
        """Ticket attachments: inside DATA_DIR (git-ignored, never served as static files)."""
        return self.data_dir / "tickets"


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
