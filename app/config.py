from pathlib import Path
from zoneinfo import ZoneInfo

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", hide_input_in_errors=True)

    spotify_client_id: str = ""
    spotify_redirect_uri: str = "http://127.0.0.1:8765/callback"
    spotify_token_key: SecretStr | None = None
    spotify_source: bool = False
    telegram_bot_token: SecretStr | None = None
    telegram_proxy: SecretStr | None = None
    telegram_group_id: int = 0
    telegram_admin_ids: str = ""
    database_url: str = "sqlite+aiosqlite:///data/archive.sqlite3"
    state_path: Path = Path("data")
    audio_library_path: Path = Path("audio")
    sync_timezone: str = "Asia/Tehran"
    sync_hour: int = Field(3, ge=0, le=23)
    sync_minute: int = Field(0, ge=0, le=59)
    audio_threshold: float = Field(90, ge=0, le=100)
    audio_ambiguity_margin: float = Field(5, gt=0, le=100)
    log_level: str = "INFO"

    @field_validator("sync_timezone")
    @classmethod
    def validate_timezone(cls, value: str) -> str:
        ZoneInfo(value)
        return value

    @property
    def admins(self) -> set[int]:
        return {int(part.strip()) for part in self.telegram_admin_ids.split(",") if part.strip()}

    def validate_bot(self) -> None:
        from app.errors import ArchiveError

        missing = []
        if not self.telegram_bot_token or not self.telegram_bot_token.get_secret_value().strip():
            missing.append("TELEGRAM_BOT_TOKEN")
        if self.telegram_group_id >= 0:
            missing.append("TELEGRAM_GROUP_ID")
        try:
            admins = self.admins
        except ValueError:
            admins = set()
        if not admins or min(admins) <= 0:
            missing.append("TELEGRAM_ADMIN_IDS")
        if missing:
            raise ArchiveError("Missing or invalid settings: " + ", ".join(missing))
