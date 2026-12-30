import json
import math
import re

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from backend.builds.images import is_immutable_image_reference


class Settings(BaseSettings):
    app_env: str = "development"
    database_url: str = "sqlite:///./playpublish.db"
    cors_origins: str = "http://localhost:5173,http://127.0.0.1:5173"
    auth_username: str | None = Field(default=None, validation_alias="APP_USERNAME")
    auth_password: SecretStr | None = Field(default=None, validation_alias="APP_PASSWORD")
    auth_secret: SecretStr | None = Field(default=None, validation_alias="APP_AUTH_SECRET")
    session_idle_minutes: int = Field(
        default=30, ge=5, le=1440, validation_alias="SESSION_IDLE_MINUTES"
    )
    session_absolute_hours: int = Field(
        default=12, ge=1, le=168, validation_alias="SESSION_ABSOLUTE_HOURS"
    )
    # auto: Secure cookies whenever the request arrived over HTTPS (directly or via a
    # trusted proxy). Set true for every non-loopback deployment.
    session_cookie_secure: str = Field(
        default="auto", pattern="^(auto|true|false)$", validation_alias="SESSION_COOKIE_SECURE"
    )
    api_token_auth_enabled: bool = Field(default=True, validation_alias="API_TOKEN_AUTH_ENABLED")
    login_client_limit: int = Field(
        default=10, ge=3, le=1000, validation_alias="LOGIN_CLIENT_LIMIT"
    )
    login_client_window_seconds: int = Field(
        default=300, ge=30, le=86400, validation_alias="LOGIN_CLIENT_WINDOW_SECONDS"
    )
    login_account_limit: int = Field(
        default=50, ge=5, le=10000, validation_alias="LOGIN_ACCOUNT_LIMIT"
    )
    login_account_window_seconds: int = Field(
        default=900, ge=60, le=86400, validation_alias="LOGIN_ACCOUNT_WINDOW_SECONDS"
    )
    # Comma-separated proxy addresses or CIDR ranges whose X-Forwarded-For/Proto headers
    # are trusted. Empty (default): forwarded headers are ignored.
    trusted_proxies: str = Field(default="", max_length=2000, validation_alias="TRUSTED_PROXIES")
    # Host header allowlist. Defaults cover the loopback deployment only.
    allowed_hosts: str = Field(
        default="localhost,127.0.0.1,::1,api,testserver",
        max_length=2000,
        validation_alias="ALLOWED_HOSTS",
    )
    max_request_body_mb: int = Field(
        default=32, ge=1, le=8192, validation_alias="MAX_REQUEST_BODY_MB"
    )
    expose_api_docs: bool = Field(default=False, validation_alias="EXPOSE_API_DOCS")
    github_token: SecretStr | None = Field(default=None, validation_alias="GITHUB_TOKEN")
    ai_mode: str = Field(default="mock", pattern="^(mock|openai)$", validation_alias="AI_MODE")
    openai_api_key: SecretStr | None = Field(default=None, validation_alias="OPENAI_API_KEY")
    openai_model: str = Field(
        default="gpt-6-luna", min_length=1, max_length=100, validation_alias="OPENAI_MODEL"
    )
    ai_timeout_seconds: int = Field(default=45, gt=0, le=180, validation_alias="AI_TIMEOUT_SECONDS")
    ai_max_retries: int = Field(default=2, ge=0, le=5, validation_alias="AI_MAX_RETRIES")
    ai_max_generation_cost_usd: float = Field(
        default=0.10, gt=0, le=100, validation_alias="AI_MAX_GENERATION_COST_USD"
    )
    ai_monthly_budget_usd: float = Field(
        default=5.0, gt=0, le=10000, validation_alias="AI_MONTHLY_BUDGET_USD"
    )
    ai_input_price_per_million_usd: float = Field(
        default=0.10, ge=0, le=10000, validation_alias="AI_INPUT_PRICE_PER_MILLION_USD"
    )
    ai_output_price_per_million_usd: float = Field(
        default=0.50, ge=0, le=10000, validation_alias="AI_OUTPUT_PRICE_PER_MILLION_USD"
    )
    ai_model_pricing_json: str = Field(
        default="{}", max_length=4000, validation_alias="AI_MODEL_PRICING_JSON"
    )
    github_timeout_seconds: int = Field(default=12, gt=0, le=60)
    max_repository_size_mb: int = Field(default=250, gt=0, le=2048)
    max_analysis_files: int = Field(default=2500, gt=0, le=10000)
    max_analysis_bytes: int = Field(default=20971520, gt=0, le=104857600)
    analysis_timeout_seconds: int = Field(
        default=600, gt=30, le=3600, validation_alias="ANALYSIS_TIMEOUT_SECONDS"
    )
    build_worker_image: str | None = Field(default=None, validation_alias="BUILD_WORKER_IMAGE")
    build_worker_network: str = Field(
        default="none",
        pattern=r"^(none|restricted:[A-Za-z0-9_.-]{1,60})$",
        validation_alias="BUILD_WORKER_NETWORK",
    )
    # Allow-listing HTTP(S) egress proxy reachable on the restricted build network, used only
    # by the dependency warm-up pass (the real build always runs Gradle offline).
    build_worker_proxy: str | None = Field(
        default=None,
        pattern=r"^http://[a-z0-9][a-z0-9.-]{0,120}:[0-9]{2,5}$",
        validation_alias="BUILD_WORKER_PROXY",
    )
    build_validator_image: str | None = Field(
        default=None, validation_alias="BUILD_VALIDATOR_IMAGE"
    )
    build_worker_memory_mb: int = Field(
        default=4096, gt=512, le=32768, validation_alias="BUILD_WORKER_MEMORY_MB"
    )
    build_worker_cpus: float = Field(default=2.0, gt=0, le=32, validation_alias="BUILD_WORKER_CPUS")
    build_timeout_seconds: int = Field(
        default=1800, gt=30, le=14400, validation_alias="BUILD_TIMEOUT_SECONDS"
    )
    max_build_repository_mb: int = Field(
        default=500, gt=0, le=4096, validation_alias="MAX_BUILD_REPOSITORY_MB"
    )
    max_build_artifact_mb: int = Field(
        default=1024, gt=0, le=4096, validation_alias="MAX_BUILD_ARTIFACT_MB"
    )
    max_build_cache_mb: int = Field(
        default=2048, gt=128, le=16384, validation_alias="MAX_BUILD_CACHE_MB"
    )
    build_artifact_dir: str = Field(
        default="artifacts/builds", validation_alias="BUILD_ARTIFACT_DIR"
    )
    max_artifact_storage_mb: int = Field(
        default=10240, gt=0, le=1048576, validation_alias="MAX_ARTIFACT_STORAGE_MB"
    )
    artifact_retention_days: int = Field(
        default=90, gt=0, le=3650, validation_alias="ARTIFACT_RETENTION_DAYS"
    )
    # JSON object binding PLAYPUBLISH_SIGNING_* references to application IDs or package names.
    signing_secret_bindings: str = Field(
        default="{}", max_length=20000, validation_alias="SIGNING_SECRET_BINDINGS"
    )
    signing_profile_dir: str = Field(
        default="artifacts/signing-profiles", validation_alias="SIGNING_PROFILE_DIR"
    )
    creative_asset_dir: str = Field(
        default="artifacts/creative-assets", validation_alias="CREATIVE_ASSET_DIR"
    )
    max_creative_asset_storage_mb: int = Field(
        default=10240, gt=0, le=1048576, validation_alias="MAX_CREATIVE_ASSET_STORAGE_MB"
    )
    creative_font_path: str | None = Field(default=None, validation_alias="CREATIVE_FONT_PATH")
    google_play_mode: str = Field(
        default="mock", pattern="^(mock|dry_run|live)$", validation_alias="GOOGLE_PLAY_MODE"
    )
    google_play_credentials_file: str | None = Field(
        default=None, validation_alias="GOOGLE_PLAY_CREDENTIALS_FILE"
    )
    google_play_live_test_packages: str = Field(
        default="", max_length=4000, validation_alias="GOOGLE_PLAY_LIVE_TEST_PACKAGES"
    )
    google_play_request_timeout_seconds: int = Field(
        default=120, ge=10, le=300, validation_alias="GOOGLE_PLAY_REQUEST_TIMEOUT_SECONDS"
    )
    google_play_allow_production: bool = Field(
        default=False, validation_alias="GOOGLE_PLAY_ALLOW_PRODUCTION"
    )
    console_browser_profile_dir: str = Field(
        default="artifacts/console-browser-profiles", validation_alias="CONSOLE_BROWSER_PROFILE_DIR"
    )
    console_browser_evidence_dir: str = Field(
        default="artifacts/console-browser-evidence",
        validation_alias="CONSOLE_BROWSER_EVIDENCE_DIR",
    )
    console_browser_timeout_seconds: int = Field(
        default=600, ge=30, le=3600, validation_alias="CONSOLE_BROWSER_TIMEOUT_SECONDS"
    )
    console_browser_live_enabled: bool = Field(
        default=False, validation_alias="CONSOLE_BROWSER_LIVE_ENABLED"
    )
    # Subresource hosts Play Console and Google sign-in load (static assets, avatars,
    # first-party API endpoints, Google's own abuse protection). Top-level navigation is
    # still limited to play.google.com/console and accounts.google.com. Not verified
    # against a live Console session; extend only with reviewed Google-owned hosts.
    console_browser_allowed_resource_hosts: str = Field(
        default=(
            "www.gstatic.com,ssl.gstatic.com,fonts.gstatic.com,fonts.googleapis.com,"
            "apis.google.com,www.google.com,www.recaptcha.net,play.googleapis.com,"
            "www.googleapis.com,content.googleapis.com"
        ),
        max_length=4000,
        validation_alias="CONSOLE_BROWSER_ALLOWED_RESOURCE_HOSTS",
    )
    console_browser_allowed_resource_suffixes: str = Field(
        default=".gstatic.com,.googleusercontent.com,.clients6.google.com",
        max_length=2000,
        validation_alias="CONSOLE_BROWSER_ALLOWED_RESOURCE_SUFFIXES",
    )
    orchestration_storage_dir: str = Field(
        default="artifacts/orchestration", validation_alias="ORCHESTRATION_STORAGE_DIR"
    )
    orchestration_max_active_runs: int = Field(
        default=4, ge=1, le=100, validation_alias="ORCHESTRATION_MAX_ACTIVE_RUNS"
    )
    orchestration_max_concurrent_steps: int = Field(
        default=4, ge=1, le=64, validation_alias="ORCHESTRATION_MAX_CONCURRENT_STEPS"
    )
    orchestration_max_concurrent_builds: int = Field(
        default=1, ge=1, le=16, validation_alias="ORCHESTRATION_MAX_CONCURRENT_BUILDS"
    )
    orchestration_max_browser_sessions: int = Field(
        default=1, ge=1, le=8, validation_alias="ORCHESTRATION_MAX_BROWSER_SESSIONS"
    )
    orchestration_min_free_disk_mb: int = Field(
        default=1024, ge=0, le=10_485_760, validation_alias="ORCHESTRATION_MIN_FREE_DISK_MB"
    )
    orchestration_step_lease_seconds: int = Field(
        default=60, ge=10, le=3600, validation_alias="ORCHESTRATION_STEP_LEASE_SECONDS"
    )
    orchestration_run_timeout_seconds: int = Field(
        default=86_400, ge=60, le=2_592_000, validation_alias="ORCHESTRATION_RUN_TIMEOUT_SECONDS"
    )

    @staticmethod
    def _host_list(value: str) -> frozenset[str]:
        return frozenset(
            item.strip().casefold().rstrip(".")
            for item in value.split(",")
            if re.fullmatch(r"\.?[a-z0-9.-]{1,253}", item.strip().casefold())
        )

    @property
    def console_browser_resource_hosts(self) -> frozenset[str]:
        return self._host_list(self.console_browser_allowed_resource_hosts)

    @property
    def console_browser_resource_host_suffixes(self) -> tuple[str, ...]:
        return tuple(
            item if item.startswith(".") else "." + item
            for item in self._host_list(self.console_browser_allowed_resource_suffixes)
        )

    @field_validator("build_worker_image", "build_validator_image")
    @classmethod
    def validate_immutable_images(cls, value: str | None) -> str | None:
        if value and not is_immutable_image_reference(value):
            raise ValueError("Container images must use a local sha256 image ID or registry digest")
        return value

    @field_validator("ai_model_pricing_json")
    @classmethod
    def validate_model_pricing(cls, value: str) -> str:
        try:
            pricing = json.loads(value)
        except json.JSONDecodeError as exc:
            raise ValueError("AI_MODEL_PRICING_JSON must contain a JSON object") from exc
        if not isinstance(pricing, dict) or len(pricing) > 50:
            raise ValueError("AI_MODEL_PRICING_JSON must map model names to price objects")
        for model, prices in pricing.items():
            if not isinstance(model, str) or not model or not isinstance(prices, dict):
                raise ValueError("AI model price entries must be JSON objects keyed by model name")
            for key in ("input", "output"):
                amount = prices.get(key)
                if (
                    not isinstance(amount, (int, float))
                    or not math.isfinite(amount)
                    or amount < 0
                    or amount > 10000
                ):
                    raise ValueError(
                        "AI model input/output prices must be finite non-negative numbers"
                    )
        return value

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    @property
    def allowed_origins(self) -> list[str]:
        return [
            origin.strip().rstrip("/")
            for origin in self.cors_origins.split(",")
            if origin.strip() and origin.strip() != "*"
        ]

    @property
    def allowed_host_list(self) -> list[str]:
        return [host.strip() for host in self.allowed_hosts.split(",") if host.strip()]


settings = Settings()
