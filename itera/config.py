"""Immutable settings for the local review service."""

import os
import re
from collections.abc import Mapping
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError, field_validator, model_validator


class ConfigError(ValueError):
    pass


class DatabaseConfig(BaseModel):
    model_config = ConfigDict(frozen=True, hide_input_in_errors=True)

    host: Annotated[str, Field(pattern=r"^[A-Za-z0-9.:-]{1,253}$")] = Field(alias="DB_HOST")
    port: Annotated[int, Field(ge=1, le=65_535)] = Field(5432, alias="DB_PORT")
    name: Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_-]{0,62}$")] = Field(alias="DB_NAME")
    user: Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_-]{0,62}$")] = Field(alias="DB_USER")
    password: SecretStr = Field(alias="DB_PASSWORD")

    @field_validator("password")
    @classmethod
    def validate_password(cls, password: SecretStr) -> SecretStr:
        if not password.get_secret_value():
            raise ValueError("Database password is required")
        return password


class AppConfig(BaseModel):
    model_config = ConfigDict(frozen=True, hide_input_in_errors=True)

    environment: Literal["local"] = Field(alias="APP_ENV")
    service: Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]{0,62}$")] = Field("itera", alias="SERVICE_NAME")
    host: Literal["127.0.0.1", "::1"] = Field("127.0.0.1", alias="APP_HOST")
    port: Annotated[int, Field(ge=1, le=65_535)] = Field(8000, alias="APP_PORT")
    review_token: SecretStr = Field(alias="ITERA_REVIEW_TOKEN")
    approval_secret: SecretStr | None = Field(None, alias="ITERA_APPROVAL_SECRET")
    fixture_apply_enabled: bool = Field(False, alias="ITERA_FIXTURE_APPLY_ENABLED")
    build_version: Annotated[str, Field(pattern=r"^[0-9A-Za-z][0-9A-Za-z.+-]{0,39}$")] = Field(
        "dev", alias="ITERA_BUILD_VERSION",
    )
    build_commit: Annotated[str, Field(pattern=r"^(unknown|[0-9a-f]{7,40})$")] = Field(
        "unknown", alias="ITERA_BUILD_COMMIT",
    )
    database: DatabaseConfig | None = None

    @field_validator("review_token", "approval_secret")
    @classmethod
    def validate_token(cls, token: SecretStr | None) -> SecretStr | None:
        if token is not None and not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", token.get_secret_value()):
            raise ValueError("Use 32 to 128 URL-safe characters")
        return token

    @model_validator(mode="after")
    def validate_approval_settings(self) -> Self:
        if self.approval_secret is not None and (self.database is None or self.approval_secret == self.review_token):
            raise ValueError("ITERA_APPROVAL_SECRET requires PostgreSQL and a separate secret")
        if self.fixture_apply_enabled and self.approval_secret is None:
            raise ValueError("ITERA_FIXTURE_APPLY_ENABLED requires ITERA_APPROVAL_SECRET")
        return self

    @classmethod
    def load(cls, environment: Mapping[str, str] | None = None) -> "AppConfig":
        source = os.environ if environment is None else environment
        names = {field.alias for field in cls.model_fields.values() if field.alias}
        db_names = {field.alias for field in DatabaseConfig.model_fields.values() if field.alias}
        settings = {name: source[name] for name in names if name in source}
        db_settings = {name: source[name] for name in db_names if name in source}
        try:
            database = DatabaseConfig.model_validate(db_settings) if db_settings else None
            return cls.model_validate({**settings, "database": database})
        except ValidationError as error:
            invalid = ", ".join(sorted({
                str(item["loc"][0]) if item["loc"] else "approval settings" for item in error.errors(include_input=False)
            }))
            raise ConfigError(f"Missing or invalid runtime settings ({invalid})") from None
