from functools import lru_cache
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


BASE_DIR = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file='.env', env_file_encoding='utf-8', extra='ignore')

    app_name: str = 'Malenkie Legendy Backend'
    public_base_url: str = 'http://31.129.108.93:8010'

    db_host: str = '127.0.0.1'
    db_port: int = 5433
    db_name: str = 'legend_db'
    db_user: str = 'legend_user'
    db_password: str = Field(default='')

    text_provider: str = 'openrouter'
    openrouter_api_key: str = ''
    # SAFETY: this field is validated against allowlist at application startup.
    # Never change this to an expensive model (claude-opus, gpt-4o, o1, etc.).
    openrouter_model: str = 'openai/gpt-4o-mini'
    backup_text_provider: str = 'template'

    openai_api_key: str = ''
    together_api_key: str = ''

    image_provider: str = 'together'
    stability_api_key: str = ''
    backup_image_provider: str = 'openai'

    stories_dir: str = str(BASE_DIR / 'backend' / 'storage' / 'stories')
    images_dir: str = str(BASE_DIR / 'backend' / 'storage' / 'images')

    # Private bot-to-backend secret (minimum 32 random characters; not a Telegram token).
    backend_internal_token: str = ''

    # Disabled unless an exact HTTPS origin and a separate verified-identity adapter are configured.
    web_checkout_origin: str = ''
    web_session_issuer_token: str = ''
    web_parent_invites_enabled: bool = False

    # Private, order-bound production inputs for the closed checkout. An
    # empty path never starts a worker and never enables a model provider.
    web_approved_books_dir: str = ''
    # Optional private writer/illustrator desk. No publisher or provider keys.
    web_editorial_workspace: str = ''

    # Separate test-shop readback, disabled unless explicitly enabled.
    web_yookassa_test_creation_enabled: bool = False
    web_yookassa_test_readback_enabled: bool = False
    web_yookassa_test_reconciliation_enabled: bool = False
    web_yookassa_test_account_id: str = ''
    web_yookassa_test_secret: str = ''

    # Enable only after offline registry migration and stopping all old writers.
    # This does not enable payment rotation or initiate any provider request.
    payment_identity_registry_required: bool = False

    keep_uploaded_photo: bool = False

    # TESTING: set to True to always generate episode 1 (disables series continuation).
    # Switch to False when ready for production.
    # Continuations are the default. For test-only first-episode replay set via .env.
    force_episode_one: bool = False

    @property
    def database_url(self) -> str:
        return (
            f"postgresql+psycopg://{self.db_user}:{self.db_password}@"
            f"{self.db_host}:{self.db_port}/{self.db_name}"
        )


@lru_cache
def get_settings() -> Settings:
    return Settings()
