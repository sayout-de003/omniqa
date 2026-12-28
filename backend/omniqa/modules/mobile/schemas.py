from datetime import datetime

from omniqa_contracts.builds import APP_ID
from pydantic import BaseModel, ConfigDict, Field


class BuildOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    project_id: str
    application_id: str
    evidence_id: str
    platform: str
    app_id: str
    version_name: str
    version_code: str
    min_os: str
    permissions: list[str]
    file_name: str
    size: int
    sha256: str
    created_at: datetime


class MobileSettingsIn(BaseModel):
    """Leave everything empty to test the newest build on the agent's default device."""

    model_config = ConfigDict(extra="forbid")
    build_id: str | None = None
    installed_app_id: str | None = Field(None, max_length=200, pattern=APP_ID.pattern,
                                         description="Package or bundle id of an app that is on the device already")
    device: str | None = Field(None, max_length=200, pattern=r"^[\w.: ()-]+$",
                               description="Device id, emulator name or simulator name")


class MobileSettingsOut(BaseModel):
    environment_id: str
    platform: str
    build_id: str | None
    installed_app_id: str | None
    device: str | None
    app_id: str | None = Field(description="What a run would test now")
    version: str
    problem: str | None = Field(description="Why a run cannot start yet, or null")
