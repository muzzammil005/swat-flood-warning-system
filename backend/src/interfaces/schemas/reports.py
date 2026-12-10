"""Report-related Pydantic schemas for HTTP responses.

Temporary MVP schemas for demo deadline.
Will be refined and moved to proper DTO layer after demo.
"""

from __future__ import annotations

import re
from datetime import datetime  # noqa: TC003  (Pydantic V2 needs runtime for from_attributes=True)

from pydantic import BaseModel, ConfigDict, Field, field_validator

_PK_PHONE_RE = re.compile(r"^(?:\+92|92|0)(3\d{9})$")
_REPORTER_META_RE = re.compile(
    r"\n?\[Reporter:\s*(?P<name>[^|\]]+?)\s*(?:\|\s*Phone:\s*(?P<phone>[^\]]+?))?\s*\]\s*$"
)


def normalize_pk_phone(value: str) -> str:
    """Validate and normalize a Pakistani mobile number to +923XXXXXXXXX."""
    cleaned = re.sub(r"[\s\-()]+", "", value.strip())
    match = _PK_PHONE_RE.fullmatch(cleaned)
    if not match:
        raise ValueError(
            "Enter a valid Pakistani mobile number (e.g. 03001234567 or +923001234567)."
        )
    return f"+92{match.group(1)}"


class CommunityReportCreateRequest(BaseModel):
    """Request schema for submitting a community report."""
    report_type: str = Field(..., description="Type of report: flooding, blocked_drain, high_river_level, etc.")
    description: str = Field(..., min_length=1, description="Detailed description of the issue")
    reporter_name: str = Field(..., min_length=2, description="Reporter full name (required)")
    reporter_phone: str = Field(..., min_length=10, description="Pakistani mobile number (required)")
    zone_id: str | None = Field(None, description="Zone ID (if known)")
    latitude: float | None = Field(None, description="Latitude coordinate (if zone_id not provided)")
    longitude: float | None = Field(None, description="Longitude coordinate (if zone_id not provided)")

    @field_validator("reporter_name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        name = value.strip()
        if len(name) < 2:
            raise ValueError("Reporter name is required (at least 2 characters).")
        return name

    @field_validator("reporter_phone")
    @classmethod
    def _validate_phone(cls, value: str) -> str:
        return normalize_pk_phone(value)
    
    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "report_type": "flooding",
                "description": "Water level rising rapidly near bridge",
                "reporter_name": "Ali Khan",
                "reporter_phone": "+923001234567",
                "latitude": 35.1234,
                "longitude": 72.5678
            }
        }
    )


class CommunityReportUpdateRequest(BaseModel):
    """Request schema for updating a report status."""
    status: str = Field(..., description="New status: Approved or Rejected")
    admin_notes: str | None = Field(None, description="Optional admin notes")
    
    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "status": "Approved",
                "admin_notes": "Verified with local authorities"
            }
        }
    )


class CommunityReportResponse(BaseModel):
    """Response schema for a community report."""
    id: str
    zone_id: str
    report_type: str
    description: str
    reporter_name: str | None = None
    reporter_phone: str | None = None
    latitude: float | None = None
    longitude: float | None = None
    submitted_at: datetime
    status: str
    admin_notes: str | None = None
    
    model_config = ConfigDict(from_attributes=True)
    
    @classmethod
    def from_entity(cls, report) -> CommunityReportResponse:
        """Create response from domain entity."""
        
        observation = report.observation
        report_type = "general"
        description = observation
        reporter_name: str | None = None
        reporter_phone: str | None = None

        meta_match = _REPORTER_META_RE.search(observation)
        if meta_match:
            raw_name = meta_match.group("name")
            raw_phone = meta_match.group("phone")
            reporter_name = raw_name.strip() if raw_name else None
            reporter_phone = raw_phone.strip() if raw_phone else None
            observation = observation[:meta_match.start()].strip()
            description = observation

        if observation.startswith("[") and "]" in observation:
            end_bracket = observation.find("]")
            report_type = observation[1:end_bracket]
            description = observation[end_bracket + 1:].strip()

        return cls(
            id=report.id,
            zone_id=report.zone_id,
            report_type=report_type,
            description=description,
            reporter_name=reporter_name,
            reporter_phone=reporter_phone,
            latitude=None,
            longitude=None,
            submitted_at=report.submitted_at,
            status=report.status,
            admin_notes=None,
        )


class CommunityReportListResponse(BaseModel):
    """Response schema for list of community reports."""
    reports: list[CommunityReportResponse]
    reports_by_zone: dict[str, list[CommunityReportResponse]] | None = None
    
    model_config = ConfigDict(from_attributes=True)
