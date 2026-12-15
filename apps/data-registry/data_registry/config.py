from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import PositiveFloat, PositiveInt, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="REGISTRY_", env_file=".env", extra="ignore")

    environment: str = "development"
    database_url: str = "postgresql+psycopg://registry:registry@127.0.0.1:5432/registry"
    admin_api_key: SecretStr = SecretStr("development-only-change-me")
    admin_session_lifetime_seconds: int = 1800
    admin_totp_setup_lifetime_seconds: int = 600
    token_pepper: SecretStr = SecretStr("development-only-change-me-too")
    sso_enabled: bool = False
    sso_issuer: str = "https://id.icyseascolab.io/realms/icyseas"
    sso_client_id: str = "courier-desktop"
    sso_session_lifetime_seconds: PositiveInt = 43_200
    session_lifetime_seconds: int = 3600
    refresh_lifetime_seconds: int = 2_592_000
    s3_internal_endpoint_url: str = "http://127.0.0.1:8333"
    s3_public_endpoint_url: str = "http://127.0.0.1:8333"
    s3_region: str = "us-east-1"
    s3_bucket: str = "icy-seas-incoming"
    s3_access_key_id: SecretStr = SecretStr("development")
    s3_secret_access_key: SecretStr = SecretStr("development")
    upload_url_lifetime_seconds: int = 900
    verification_poll_seconds: PositiveFloat = 1.0
    verification_lease_seconds: PositiveInt = 300
    verification_max_attempts: PositiveInt = 3
    publication_backend: Literal["disabled", "disk", "seaweedfs"] = "disabled"
    publication_disk_root: Path = Path("/published")
    publication_s3_prefix: str = "courier-materialized"
    publication_poll_seconds: PositiveFloat = 5.0
    publication_lease_seconds: PositiveInt = 300
    publication_max_attempts: PositiveInt = 3
    working_copies_enabled: bool = False
    working_copy_root: Path = Path("/exports/working-copies")
    hash_algorithm: str = "sha256"
    maximum_transfer_files: int = 100_000
    maximum_request_body_bytes: int = 64 * 1024 * 1024
    authentication_requests_per_minute: int = 30
    admin_requests_per_minute: int = 120
    admin_authentication_requests_per_minute: int = 10
    client_requests_per_minute: int = 600
    rate_limit_maximum_clients: int = 2_048
    admin_allowed_networks: str = "127.0.0.1/32,::1/128,100.64.0.0/10"
    trusted_proxy_networks: str = ""
    require_https: bool = False

    @model_validator(mode="after")
    def reject_development_secrets_outside_development(self) -> "Settings":
        if self.publication_backend == "seaweedfs" and any(
            part in {"", ".", ".."} or any(character in part for character in ("\\", ":", "\x00"))
            for part in self.publication_s3_prefix.split("/")
        ):
            raise ValueError("publication_s3_prefix must be a normalized relative prefix")
        if self.publication_backend == "disk" and not self.publication_disk_root.is_absolute():
            raise ValueError("publication_disk_root must be absolute")
        if not self.working_copy_root.is_absolute():
            raise ValueError("working_copy_root must be an absolute path")
        self.hash_algorithm = self.hash_algorithm.lower()
        if self.hash_algorithm not in {"sha256", "xxhash3", "blake3"}:
            raise ValueError("hash_algorithm must be sha256, xxhash3, or blake3")
        if self.environment != "development":
            defaults = {
                "development-only-change-me",
                "development-only-change-me-too",
                "development",
            }
            if (
                self.admin_api_key.get_secret_value() in defaults
                or self.token_pepper.get_secret_value() in defaults
                or self.s3_access_key_id.get_secret_value() in defaults
                or self.s3_secret_access_key.get_secret_value() in defaults
            ):
                raise ValueError("development secrets are forbidden outside development")
            if not self.require_https:
                raise ValueError("HTTPS is required outside development")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
