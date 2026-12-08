from typing import Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="BARBEROPT_",
        hide_input_in_errors=True,
    )

    database_url: SecretStr
    environment: Literal["local", "production"] = "production"
    session_hours: int = Field(default=8, ge=1, le=24)

    @field_validator("database_url")
    @classmethod
    def validate_database_url(cls, value: SecretStr) -> SecretStr:
        try:
            url = make_url(value.get_secret_value())
        except ArgumentError:
            raise ValueError("invalid PostgreSQL connection configuration") from None
        if url.drivername != "postgresql+psycopg" or not url.database:
            raise ValueError("a postgresql+psycopg URL with a database is required")
        return value

    @property
    def secure_cookie(self) -> bool:
        return self.environment != "local"
