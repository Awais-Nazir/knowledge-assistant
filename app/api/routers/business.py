import re
from datetime import UTC, datetime
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, EmailStr, Field, HttpUrl, field_validator
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_active_user
from app.core.database import get_db
from app.core.exceptions import AppException
from app.models.bot import Bot
from app.models.business import BusinessProfile
from app.models.document import Document, DocumentStatus
from app.models.user import User
from app.services.hosted_chat import ready_sources

router = APIRouter(prefix="/business", tags=["business setup"])


class ProfileInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=2, max_length=120)
    description: str | None = Field(default=None, max_length=1200)
    industry: Literal[
        "admissions",
        "education",
        "healthcare",
        "retail",
        "services",
        "hospitality",
        "other",
        "technology",
        "real_estate",
        "finance",
        "manufacturing",
        "construction",
        "logistics",
        "personal_services",
        "nonprofit",
    ]
    contact_email: EmailStr | None = None
    phone: str | None = Field(default=None, max_length=32)
    whatsapp: str | None = Field(default=None, max_length=32)
    website: HttpUrl | None = None
    languages: list[Literal["en", "ur", "roman-ur"]] | None = Field(
        default=None, min_length=1, max_length=3
    )
    booking_zone: str | None = Field(default=None, max_length=64)
    time_zone: str | None = Field(default=None, max_length=64)

    @field_validator("name", mode="before")
    @classmethod
    def clean_name(cls, value):
        return value.strip() if isinstance(value, str) else value

    @field_validator("description", mode="before")
    @classmethod
    def clean_description(cls, value):
        if isinstance(value, str):
            value = value.strip()
            if "\x00" in value:
                raise ValueError("Remove invalid characters from the description.")
            return value or None
        return value

    @field_validator("contact_email", "website", mode="before")
    @classmethod
    def empty_to_none(cls, value):
        return None if value == "" else value

    @field_validator("website")
    @classmethod
    def public_website(cls, value):
        if value and (len(str(value)) > 500 or value.username or value.password):
            raise ValueError(
                "Use a website URL without credentials, up to 500 characters."
            )
        return value

    @field_validator("phone", "whatsapp")
    @classmethod
    def phone_number(cls, value):
        if not value:
            return None
        if not re.fullmatch(r"[+0-9 ()-]+", value):
            raise ValueError("Use a phone number, not a link.")
        value = re.sub(r"[ ()-]", "", value)
        if value.startswith("0"):
            value = "+92" + value[1:]
        if not re.fullmatch(r"\+[1-9][0-9]{7,14}", value):
            raise ValueError("Use an international number, for example +923001234567.")
        return value

    @field_validator("languages")
    @classmethod
    def unique_languages(cls, value):
        return list(dict.fromkeys(value)) if value else value

    @field_validator("time_zone", "booking_zone")
    @classmethod
    def valid_zone(cls, value):
        if value is None:
            return value
        try:
            ZoneInfo(value)
        except (ValueError, ZoneInfoNotFoundError):
            raise ValueError("Choose a valid time zone.") from None
        return value


async def setup_status(db, owner):
    profile = await db.get(BusinessProfile, owner.id)
    bot = await db.scalar(select(Bot).where(Bot.user_id == owner.id))
    ready = await db.scalar(
        select(func.count())
        .select_from(Document)
        .where(Document.user_id == owner.id, Document.status == DocumentStatus.READY)
    )
    total = await db.scalar(
        select(func.count()).select_from(Document).where(Document.user_id == owner.id)
    )
    selected = len(await ready_sources(db, bot)) if bot else 0
    tested = bool(
        profile
        and bot
        and profile.tested_revision
        and profile.tested_revision == bot.publication_revision
    )
    return {
        "profile": None
        if profile is None
        else {
            field: getattr(profile, field)
            for field in (
                "name",
                "industry",
                "description",
                "contact_email",
                "phone",
                "whatsapp",
                "website",
                "languages",
            )
        },
        "public_contacts": (bot.handoff_contacts or {}) if bot else {},
        "booking_zone": (bot.booking_zone if bot else None) or owner.time_zone,
        "time_zone": owner.time_zone,
        "setup": {
            "business_saved": profile is not None,
            "total_sources": total,
            "ready_sources": ready,
            "selected_sources": selected,
            "answer_tested": tested,
            "published": bool(
                bot
                and bot.is_enabled
                and (bot.hosted_link_enabled or bot.widget_enabled)
                and selected
            ),
            "completed_at": profile.completed_at if profile else None,
        },
    }


@router.get("")
async def read_business(
    db: AsyncSession = Depends(get_db),
    owner: User = Depends(get_current_active_user),
):
    return await setup_status(db, owner)


@router.put("")
async def save_business(
    data: ProfileInput,
    db: AsyncSession = Depends(get_db),
    owner: User = Depends(get_current_active_user),
):
    await db.execute(select(User.id).where(User.id == owner.id).with_for_update())
    profile = await db.get(BusinessProfile, owner.id)
    # Retain legacy input compatibility, but business edits cannot change billing
    # window timing. The authenticated account timezone remains server-owned.
    values = data.model_dump(
        exclude={"time_zone", "languages", "booking_zone"}, exclude_unset=True
    )
    if data.languages is not None:
        values["languages"] = data.languages
    if "contact_email" in data.model_fields_set or profile is None:
        values["contact_email"] = (
            str(data.contact_email) if data.contact_email else None
        )
    if "website" in data.model_fields_set or profile is None:
        values["website"] = str(data.website) if data.website else None
    if profile is None:
        values.setdefault("languages", ["en"])
        profile = BusinessProfile(user_id=owner.id, **values)
        db.add(profile)
        bot = await db.scalar(
            select(Bot).where(Bot.user_id == owner.id).with_for_update()
        )
        if bot and not bot.display_name:
            bot.display_name = data.name[:100]
    else:
        for field, value in values.items():
            setattr(profile, field, value)
    bot = await db.scalar(select(Bot).where(Bot.user_id == owner.id).with_for_update())
    if bot and data.booking_zone:
        bot.booking_zone = data.booking_zone
    if bot and bot.handoff_contacts:
        # A changed number or address must be explicitly shared again.
        saved = {
            "email": profile.contact_email,
            "phone": profile.phone,
            "whatsapp": profile.whatsapp,
        }
        bot.handoff_contacts = {
            key: value
            for key, value in bot.handoff_contacts.items()
            if saved.get(key) == value
        }
    await db.flush()
    state = await setup_status(db, owner)
    await db.commit()
    return state


@router.post("/complete")
async def complete_setup(
    db: AsyncSession = Depends(get_db),
    owner: User = Depends(get_current_active_user),
):
    await db.execute(select(Bot.id).where(Bot.user_id == owner.id).with_for_update())
    state = await setup_status(db, owner)
    if not state["profile"] or not state["setup"]["answer_tested"]:
        raise AppException("Save your business and test an answer first.", 422)
    if not state["setup"]["published"]:
        raise AppException("Publish your shared link or website widget first.", 422)
    profile = await db.get(BusinessProfile, owner.id)
    profile.completed_at = profile.completed_at or datetime.now(UTC)
    await db.commit()
    return await setup_status(db, owner)
