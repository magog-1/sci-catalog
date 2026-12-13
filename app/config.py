from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import URL


class AppSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="APP_", env_file=".env", extra="ignore"
    )

    name: str = "Система каталогизации данных научной организации"
    host: str = "0.0.0.0"
    port: int = Field(default=8000, ge=1, le=65535)
    log_level: str = "INFO"
    session_secret_key: str = Field(repr=False, min_length=32)
    session_secure_cookie: bool = False
    session_max_age_seconds: int = Field(default=28800, ge=300)
    dependency_wait_attempts: int = Field(default=30, ge=1)
    dependency_wait_delay_seconds: float = Field(default=2, gt=0)


class DatabaseSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="POSTGRES_", env_file=".env", extra="ignore"
    )

    host: str = "localhost"
    port: int = Field(default=5432, ge=1, le=65535)
    name: str = Field(default="sci_catalog", validation_alias="POSTGRES_DB")
    user: str = "sci_catalog"
    password: str = Field(repr=False)
    connect_timeout_seconds: int = Field(default=2, ge=1, le=10)

    @property
    def sqlalchemy_url(self) -> str:
        return URL.create(
            "postgresql+psycopg",
            username=self.user,
            password=self.password,
            host=self.host,
            port=self.port,
            database=self.name,
        ).render_as_string(hide_password=False)


class ElasticsearchSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="ELASTICSEARCH_", env_file=".env", extra="ignore"
    )

    scheme: str = "http"
    host: str = "localhost"
    port: int = Field(default=9200, ge=1, le=65535)
    request_timeout_seconds: float = Field(default=2, gt=0, le=10)

    @property
    def url(self) -> str:
        return f"{self.scheme}://{self.host}:{self.port}"


class StorageSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="DATA_", env_file=".env", extra="ignore"
    )

    encryption_key: str = Field(default="", repr=False)
    storage_path: str = "/app/storage"
    max_upload_size_bytes: int = Field(default=100 * 1024 * 1024, ge=1)


class BackupSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="BACKUP_", env_file=".env", extra="ignore"
    )

    storage_path: str = "/app/backups"
    pg_dump_timeout_seconds: int = Field(default=300, ge=1, le=3600)
    pg_restore_timeout_seconds: int = Field(default=300, ge=1, le=3600)


class RetentionSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="RETENTION_", env_file=".env", extra="ignore"
    )

    auto_archive_enabled: bool = True
    auto_archive_interval_seconds: float = Field(default=86400, ge=1)


class ImportSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="IMPORT_", env_file=".env", extra="ignore"
    )

    user_agent: str = "SciCatalog/1.0 (scientific catalog course project)"
    connect_timeout_seconds: float = Field(default=5, gt=0, le=30)
    read_timeout_seconds: float = Field(default=30, gt=0, le=120)
    max_attempts: int = Field(default=3, ge=1, le=5)
    retry_delay_seconds: float = Field(default=1, ge=0, le=30)
    request_delay_seconds: float = Field(default=3, ge=0, le=30)
    ui_max_records: int = Field(default=25, ge=1, le=100)
    max_records: int = Field(default=300, ge=1, le=1000)
    max_files: int = Field(default=30, ge=1, le=1000)
    openalex_mailto: str = Field(default="", validation_alias="OPENALEX_MAILTO")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app: AppSettings = Field(default_factory=AppSettings)
    database: DatabaseSettings = Field(default_factory=DatabaseSettings)
    elasticsearch: ElasticsearchSettings = Field(default_factory=ElasticsearchSettings)
    storage: StorageSettings = Field(default_factory=StorageSettings)
    backup: BackupSettings = Field(default_factory=BackupSettings)
    retention: RetentionSettings = Field(default_factory=RetentionSettings)
    imports: ImportSettings = Field(default_factory=ImportSettings)


@lru_cache
def get_settings() -> Settings:
    return Settings()
