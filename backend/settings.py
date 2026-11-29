from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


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

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    @property
    def allowed_origins(self) -> list[str]:
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]


settings = Settings()
