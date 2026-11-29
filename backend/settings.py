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
    github_token: SecretStr | None = Field(default=None, validation_alias="GITHUB_TOKEN")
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
    build_validator_image: str | None = Field(default=None, validation_alias="BUILD_VALIDATOR_IMAGE")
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
    signing_profile_dir: str = Field(
        default="artifacts/signing-profiles", validation_alias="SIGNING_PROFILE_DIR"
    )

    @field_validator("build_worker_image", "build_validator_image")
    @classmethod
    def validate_immutable_images(cls, value: str | None) -> str | None:
        if value and not is_immutable_image_reference(value):
            raise ValueError("Container images must use a local sha256 image ID or registry digest")
        return value

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    @property
    def allowed_origins(self) -> list[str]:
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]


settings = Settings()
