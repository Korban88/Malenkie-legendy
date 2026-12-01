from typing import Literal

from pydantic import BaseModel, Field, model_validator


class StoryChoice(BaseModel):
    story_mode: Literal['new', 'continue'] | None = None
    source_story_id: int | None = Field(default=None, strict=True, gt=0, le=2147483647)

    @model_validator(mode='after')
    def validate_source(self):
        if (self.story_mode == 'continue') != (self.source_story_id is not None):
            raise ValueError('Only a continuation requires a source story')
        return self


class StoryGenerateRequest(StoryChoice):
    external_user_id: str = Field(..., description='Telegram/VK/Web user id')
    channel: str = 'telegram'
    child_id: int | None = None
    child_name: str | None = None
    age: int | None = Field(default=None, ge=2, le=12)
    gender: str = 'neutral'
    style: str = 'auto'
    image_style: str = 'watercolor'
    parent_note: str | None = None
    photo_enabled: bool = False
    photo_base64: str | None = None
    photo_consent: bool = False
    order_id: int | None = None
    episode_number: int | None = None
    purpose: str = 'bedtime'
    favorite_animal: str | None = None
    favorite_color: str | None = None
    hobby: str | None = None
    favorite_place: str | None = None
    telegram_payment_charge_id: str | None = None
    resume_pdf_only: bool = False
    resume_unstarted_only: bool = Field(default=False, strict=True)


class StoryGenerateResponse(BaseModel):
    story_id: int
    child_id: int
    episode_number: int
    status: str
    title: str | None
    story_text: str | None
    recap: list[str]
    memory: dict
    next_hook: str | None
    images_urls: list[str | None]
    pdf_url: str | None


class StoryListResponse(BaseModel):
    child_id: int
    stories: list[StoryGenerateResponse]
