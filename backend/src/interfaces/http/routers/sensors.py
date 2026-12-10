"""Sensor telemetry ingestion and upstream-to-downstream escalation router."""

from __future__ import annotations

import hmac
import uuid
from datetime import UTC, datetime
from typing import Literal

from fastapi import APIRouter, Depends, Header, HTTPException, status
from pydantic import BaseModel, Field, field_validator

from domain.entities.alert import Alert
from domain.entities.risk_assessment import RiskAssessment
from domain.entities.sensor_reading import SensorReading
from domain.entities.zone import Zone
from domain.exceptions import ZoneNotFoundError
from domain.services.escalation_engine import EscalationEngine
from domain.services.risk_engine import RiskEngine
from domain.value_objects.risk_tier import RiskTier
from domain.value_objects.water_level import WaterLevel
from domain.value_objects.zone_thresholds import ZoneThresholds
from infrastructure.config import get_settings
from infrastructure.db.repositories import (
    AlertRepositoryImpl,
    RiskAssessmentRepositoryImpl,
    SensorReadingRepositoryImpl,
    ZoneRepositoryImpl,
    ZoneThresholdsRepositoryImpl,
)
from infrastructure.db.session import get_session
from interfaces.schemas.zones import SensorReadingSchema, WaterLevelSchema

router = APIRouter(prefix="/sensors", tags=["sensors"])
telemetry_router = APIRouter(tags=["telemetry"])

_DEFAULT_WARNING_LEVEL_CM = 150.0
_DEFAULT_CRITICAL_LEVEL_CM = 250.0
_DEFAULT_HEAVY_RAIN_MM = 40.0

_BOTTLE_WARNING_HEIGHT_CM = 5.0
_BOTTLE_CRITICAL_HEIGHT_CM = 10.0

_ESCALATION_MARKER = "Escalated due to heavy rain/high risk in "
_SENSOR_PREFIXES = ("ESP32 ", "Sensor reading ")

_CERTAINTY_URGENCY_BY_TIER: dict[RiskTier, tuple[str, str]] = {
    RiskTier.DANGER: ("Observed", "Immediate"),
    RiskTier.HIGH: ("Likely", "Expected"),
    RiskTier.MEDIUM: ("Possible", "Future"),
}

_latest_esp32_telemetry: dict[str, object] | None = None


class SensorTelemetryRequest(BaseModel):
    """Incoming water-level telemetry payload from a river gauge."""

    zone_id: str = Field(..., min_length=1, description="Target zone identifier.")
    water_level_cm: float = Field(..., ge=0.0, description="Observed water level in centimetres.")
    source: Literal["real", "test"] = Field(
        default="real",
        description="Reading source marker ('real' or 'test').",
    )


class EscalatedZoneSummary(BaseModel):
    """Summary of a downstream zone escalated by upstream sensor telemetry."""

    zone_id: str
    zone_name: str
    previous_tier: str
    new_tier: str
    alert_created: bool


class SensorTelemetryResponse(BaseModel):
    """Response returned after ingesting sensor telemetry."""

    reading: SensorReadingSchema
    sensor_health: str
    evaluated_tier: str
    escalated_downstream_zones: list[EscalatedZoneSummary]


class Esp32TelemetryRequest(BaseModel):
    """Incoming telemetry payload from ESP32 + HC-SR04 (17 cm bottle setup)."""

    device_id: str = Field(..., min_length=1, description="ESP32 device ID, e.g. 'esp32-bottle-01'.")
    distance_cm: float = Field(..., ge=0.0, description="Measured HC-SR04 distance to water surface in cm.")
    water_height_cm: float = Field(..., ge=0.0, description="Calculated water height in the 17 cm bottle in cm.")
    water_level_pct: float = Field(..., ge=0.0, description="Water level percentage in the bottle.")
    risk_level: Literal["LOW", "MEDIUM", "HIGH"] = Field(..., description="Risk level reported by ESP32.")
    zone_id: str = Field(default="zone-kalam", min_length=1, description="Target river zone ID.")

    @field_validator("risk_level", mode="before")
    @classmethod
    def _normalize_risk_level(cls, value: object) -> str:
        val = str(value).strip().upper()
        if val == "DANGER":
            return "HIGH"
        if val not in {"LOW", "MEDIUM", "HIGH"}:
            raise ValueError(f"risk_level must be LOW, MEDIUM, or HIGH, got {value!r}")
        return val


class Esp32TelemetryResponse(BaseModel):
    """Response returned for POST /telemetry and GET /telemetry/latest."""

    status: str
    device_id: str | None = None
    distance_cm: float | None = None
    water_height_cm: float
    water_level_pct: float
    risk_level: str
    reported_risk_level: str | None = None
    zone_id: str
    sensor_health: str
    timestamp: datetime | None = None
    escalated_downstream_zones: list[EscalatedZoneSummary] = Field(default_factory=list)


async def _verify_optional_api_key(
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
) -> None:
    """Enforce X-API-Key when SENSOR_API_KEY is configured; otherwise allow open demo mode."""
    configured = get_settings().sensor_api_key
    if configured is None:
        return
    expected = configured.get_secret_value().strip()
    if not expected:
        return
    if not x_api_key or not hmac.compare_digest(x_api_key, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing X-API-Key header.",
        )


def _db_safe_tier(tier: RiskTier) -> RiskTier:
    """Map RiskTier.DANGER to RiskTier.HIGH because Postgres DBRiskTier enum is LOW/MEDIUM/HIGH."""
    return RiskTier.HIGH if tier is RiskTier.DANGER else tier


def _evaluate_water_level(
    water_level_cm: float,
    thresholds: ZoneThresholds,
) -> tuple[RiskTier, str | None, float | None]:
    """Evaluate water level in cm against ZoneThresholds."""
    critical_cm = thresholds.water_critical_level.centimetres
    warning_cm = thresholds.water_warning_level.centimetres
    if water_level_cm >= critical_cm:
        return RiskTier.HIGH, "critical", critical_cm
    if water_level_cm >= warning_cm:
        return RiskTier.MEDIUM, "warning", warning_cm
    return RiskTier.LOW, None, None


def _evaluate_bottle_risk(water_height_cm: float) -> tuple[RiskTier, str | None, float | None]:
    """Evaluate 17 cm bottle water height against calibrated thresholds:
    - <= 5.0 cm -> LOW
    - 5.0 < height <= 10.0 cm -> MEDIUM
    - > 10.0 cm (15 cm+ critical) -> HIGH
    """
    if water_height_cm > _BOTTLE_CRITICAL_HEIGHT_CM:
        return RiskTier.HIGH, "critical", _BOTTLE_CRITICAL_HEIGHT_CM
    if water_height_cm > _BOTTLE_WARNING_HEIGHT_CM:
        return RiskTier.MEDIUM, "warning", _BOTTLE_WARNING_HEIGHT_CM
    return RiskTier.LOW, None, None


async def _sync_zone_alert(
    *,
    alert_repo: AlertRepositoryImpl,
    recent_alerts: list[Alert],
    zone_id: str,
    zone_name: str,
    tier: RiskTier,
    description: str,
    now: datetime,
) -> bool:
    """Create a new active Alert if the zone is MEDIUM+ and its latest alert has a different severity."""
    if tier.value < RiskTier.MEDIUM.value:
        return False

    db_severity = _db_safe_tier(tier)
    latest_for_zone = next((a for a in recent_alerts if a.zone_id == zone_id), None)
    if latest_for_zone is not None and latest_for_zone.severity == db_severity:
        return False

    certainty, urgency = _CERTAINTY_URGENCY_BY_TIER.get(tier, ("Possible", "Future"))
    alert = Alert(
        zone_id=zone_id,
        severity=db_severity,
        certainty=certainty,
        urgency=urgency,
        headline=f"{tier.name} risk alert for {zone_name}",
        description=description,
        sent_at=now,
    )
    saved = await alert_repo.add(alert)
    recent_alerts.insert(0, saved)
    return True


async def _load_zone_baselines(
    risk_repo: RiskAssessmentRepositoryImpl,
    zone_id: str,
) -> tuple[RiskAssessment | None, RiskAssessment | None, RiskAssessment | None]:
    """Return (latest_persisted, latest_non_escalated, latest_ml_base) for a zone."""
    history = await risk_repo.history_for_zone(zone_id, limit=25)
    latest = history[0] if history else None
    non_escalated = next(
        (a for a in history if _ESCALATION_MARKER not in a.explanation),
        None,
    )
    ml_base = next(
        (
            a
            for a in history
            if _ESCALATION_MARKER not in a.explanation
            and not a.explanation.startswith(_SENSOR_PREFIXES)
        ),
        None,
    )
    return latest, non_escalated, ml_base


async def _apply_telemetry_and_escalate(
    *,
    zone_repo: ZoneRepositoryImpl,
    risk_repo: RiskAssessmentRepositoryImpl,
    alert_repo: AlertRepositoryImpl,
    zone: Zone,
    water_level_cm: float,
    thresholds: ZoneThresholds,
    sensor_tier: RiskTier,
    sensor_note: str | None,
    now: datetime,
) -> tuple[RiskTier, list[EscalatedZoneSummary]]:
    """Evaluate sensor risk alongside ML baseline and run idempotent downstream escalation."""
    all_zones = await zone_repo.list_all()
    zones_by_id = {z.id: z for z in all_zones}
    latest_by_zone: dict[str, RiskAssessment | None] = {}
    ml_base_by_zone: dict[str, RiskAssessment | None] = {}
    base_assessments: dict[str, RiskAssessment] = {}

    for z in all_zones:
        latest, non_escalated, ml_base = await _load_zone_baselines(risk_repo, z.id)
        latest_by_zone[z.id] = latest
        ml_base_by_zone[z.id] = ml_base
        base_assessments[z.id] = non_escalated or RiskAssessment(
            zone_id=z.id,
            tier=RiskTier.LOW,
            probability=0.1,
            explanation="Baseline assessment prior to sensor telemetry.",
            computed_at=now,
        )

    latest_target = latest_by_zone.get(zone.id)
    ml_or_base = ml_base_by_zone.get(zone.id) or base_assessments[zone.id]
    base_tier = ml_or_base.tier
    evaluated_tier = base_tier
    recent_alerts = await alert_repo.list_active(limit=50)

    if sensor_tier > RiskTier.LOW and sensor_note is not None:
        effective_tier = max(base_tier, sensor_tier)
        sensor_prob = RiskEngine._probability(
            effective_tier,
            WaterLevel(water_level_cm),
            thresholds,
            rain_hit=False,
        )
        effective_prob = max(ml_or_base.probability, sensor_prob)
        explanation = f"{sensor_note} {ml_or_base.explanation}".strip()
        target_db_tier = _db_safe_tier(effective_tier)

        elevated_assessment = RiskAssessment(
            zone_id=zone.id,
            tier=target_db_tier,
            probability=effective_prob,
            explanation=explanation,
            computed_at=now,
            combined_rain_mm=ml_or_base.combined_rain_mm,
            expected_rain_mm=ml_or_base.expected_rain_mm,
            rainfall_anomaly_ratio=ml_or_base.rainfall_anomaly_ratio,
            top_contributing_features=ml_or_base.top_contributing_features,
        )
        if (
            latest_target is None
            or latest_target.tier != target_db_tier
            or not latest_target.explanation.startswith(_SENSOR_PREFIXES)
        ):
            await risk_repo.add(elevated_assessment)

        base_assessments[zone.id] = elevated_assessment
        evaluated_tier = effective_tier

        await _sync_zone_alert(
            alert_repo=alert_repo,
            recent_alerts=recent_alerts,
            zone_id=zone.id,
            zone_name=zone.name,
            tier=effective_tier,
            description=explanation,
            now=now,
        )
    else:
        base_assessments[zone.id] = ml_or_base
        if (
            latest_target is not None
            and latest_target.explanation.startswith(_SENSOR_PREFIXES)
            and latest_target.tier > _db_safe_tier(ml_or_base.tier)
        ):
            await risk_repo.add(
                RiskAssessment(
                    zone_id=zone.id,
                    tier=_db_safe_tier(ml_or_base.tier),
                    probability=ml_or_base.probability,
                    explanation=ml_or_base.explanation,
                    computed_at=now,
                    combined_rain_mm=ml_or_base.combined_rain_mm,
                    expected_rain_mm=ml_or_base.expected_rain_mm,
                    rainfall_anomaly_ratio=ml_or_base.rainfall_anomaly_ratio,
                    top_contributing_features=ml_or_base.top_contributing_features,
                )
            )

    escalation_engine = EscalationEngine()
    escalation_engine.build_graph(all_zones)
    final_assessments = escalation_engine.propagate(base_assessments)

    escalated_downstream: list[EscalatedZoneSummary] = []
    for z_id, final_assessment in final_assessments.items():
        if z_id == zone.id:
            continue
        prior_base = base_assessments[z_id]
        latest_down = latest_by_zone.get(z_id)
        ml_down = ml_base_by_zone.get(z_id) or prior_base
        target_down_tier = _db_safe_tier(final_assessment.tier)

        if final_assessment.tier > prior_base.tier:
            if (
                latest_down is None
                or latest_down.tier != target_down_tier
                or _ESCALATION_MARKER not in latest_down.explanation
            ):
                await risk_repo.add(
                    RiskAssessment(
                        zone_id=z_id,
                        tier=target_down_tier,
                        probability=final_assessment.probability,
                        explanation=final_assessment.explanation,
                        computed_at=now,
                        combined_rain_mm=ml_down.combined_rain_mm,
                        expected_rain_mm=ml_down.expected_rain_mm,
                        rainfall_anomaly_ratio=ml_down.rainfall_anomaly_ratio,
                        top_contributing_features=ml_down.top_contributing_features,
                    )
                )

            down_zone = zones_by_id.get(z_id)
            down_name = down_zone.name if down_zone is not None else z_id
            alert_created = await _sync_zone_alert(
                alert_repo=alert_repo,
                recent_alerts=recent_alerts,
                zone_id=z_id,
                zone_name=down_name,
                tier=final_assessment.tier,
                description=final_assessment.explanation,
                now=now,
            )
            escalated_downstream.append(
                EscalatedZoneSummary(
                    zone_id=z_id,
                    zone_name=down_name,
                    previous_tier=prior_base.tier.name,
                    new_tier=target_down_tier.name,
                    alert_created=alert_created,
                )
            )
        elif (
            latest_down is not None
            and _ESCALATION_MARKER in latest_down.explanation
            and latest_down.tier > target_down_tier
        ):
            await risk_repo.add(
                RiskAssessment(
                    zone_id=z_id,
                    tier=target_down_tier,
                    probability=ml_down.probability,
                    explanation=ml_down.explanation,
                    computed_at=now,
                    combined_rain_mm=ml_down.combined_rain_mm,
                    expected_rain_mm=ml_down.expected_rain_mm,
                    rainfall_anomaly_ratio=ml_down.rainfall_anomaly_ratio,
                    top_contributing_features=ml_down.top_contributing_features,
                )
            )

    return evaluated_tier, escalated_downstream


@router.post(
    "/telemetry",
    response_model=SensorTelemetryResponse,
    dependencies=[Depends(_verify_optional_api_key)],
)
async def ingest_sensor_telemetry(payload: SensorTelemetryRequest) -> SensorTelemetryResponse:
    """Ingest a real-time sensor reading, evaluate thresholds, and escalate downstream zones."""
    now = datetime.now(UTC)

    async with get_session() as session:
        zone_repo = ZoneRepositoryImpl(session)
        sensor_repo = SensorReadingRepositoryImpl(session)
        thresholds_repo = ZoneThresholdsRepositoryImpl(session)
        risk_repo = RiskAssessmentRepositoryImpl(session)
        alert_repo = AlertRepositoryImpl(session)

        zone = await zone_repo.get_by_id(payload.zone_id)
        if zone is None:
            raise ZoneNotFoundError(payload.zone_id)

        reading = SensorReading(
            id=str(uuid.uuid4()),
            zone_id=zone.id,
            water_level=WaterLevel(payload.water_level_cm),
            timestamp=now,
            source=payload.source,
        )
        saved_reading = await sensor_repo.add(reading)

        thresholds = await thresholds_repo.get_by_zone_id(zone.id)
        if thresholds is None:
            thresholds = ZoneThresholds(
                water_warning_level=WaterLevel(_DEFAULT_WARNING_LEVEL_CM),
                water_critical_level=WaterLevel(_DEFAULT_CRITICAL_LEVEL_CM),
                heavy_rain_threshold_mm=_DEFAULT_HEAVY_RAIN_MM,
            )

        sensor_tier, threshold_label, threshold_cm = _evaluate_water_level(
            payload.water_level_cm,
            thresholds,
        )
        sensor_note = (
            f"Sensor reading {payload.water_level_cm:.1f}cm exceeded {threshold_label} "
            f"threshold ({threshold_cm:.1f}cm)."
            if sensor_tier > RiskTier.LOW and threshold_label is not None and threshold_cm is not None
            else None
        )

        evaluated_tier, escalated_downstream = await _apply_telemetry_and_escalate(
            zone_repo=zone_repo,
            risk_repo=risk_repo,
            alert_repo=alert_repo,
            zone=zone,
            water_level_cm=payload.water_level_cm,
            thresholds=thresholds,
            sensor_tier=sensor_tier,
            sensor_note=sensor_note,
            now=now,
        )

        await session.commit()

        return SensorTelemetryResponse(
            reading=SensorReadingSchema(
                id=saved_reading.id,
                zone_id=saved_reading.zone_id,
                water_level=WaterLevelSchema.from_vo(saved_reading.water_level),
                source=saved_reading.source,
                timestamp=saved_reading.timestamp,
            ),
            sensor_health="online",
            evaluated_tier=_db_safe_tier(evaluated_tier).name,
            escalated_downstream_zones=escalated_downstream,
        )


@telemetry_router.post(
    "/telemetry",
    response_model=Esp32TelemetryResponse,
    dependencies=[Depends(_verify_optional_api_key)],
)
async def ingest_esp32_telemetry(payload: Esp32TelemetryRequest) -> Esp32TelemetryResponse:
    """Ingest live ESP32 + HC-SR04 telemetry using 17 cm bottle risk thresholds."""
    global _latest_esp32_telemetry
    now = datetime.now(UTC)
    sensor_tier, threshold_label, threshold_cm = _evaluate_bottle_risk(payload.water_height_cm)
    bottle_thresholds = ZoneThresholds(
        water_warning_level=WaterLevel(_BOTTLE_WARNING_HEIGHT_CM),
        water_critical_level=WaterLevel(_BOTTLE_CRITICAL_HEIGHT_CM),
        heavy_rain_threshold_mm=_DEFAULT_HEAVY_RAIN_MM,
    )
    sensor_note = (
        f"ESP32 {payload.device_id} water_height_cm={payload.water_height_cm:.1f}cm "
        f"exceeded {threshold_label} threshold ({threshold_cm:.1f}cm)."
        if sensor_tier > RiskTier.LOW and threshold_label is not None and threshold_cm is not None
        else None
    )

    evaluated_tier = sensor_tier
    escalated_downstream: list[EscalatedZoneSummary] = []

    async with get_session() as session:
        zone_repo = ZoneRepositoryImpl(session)
        sensor_repo = SensorReadingRepositoryImpl(session)
        risk_repo = RiskAssessmentRepositoryImpl(session)
        alert_repo = AlertRepositoryImpl(session)

        zone = await zone_repo.get_by_id(payload.zone_id)
        if zone is not None:
            reading = SensorReading(
                id=str(uuid.uuid4()),
                zone_id=zone.id,
                water_level=WaterLevel(payload.water_height_cm),
                timestamp=now,
                source="real",
            )
            await sensor_repo.add(reading)

            evaluated_tier, escalated_downstream = await _apply_telemetry_and_escalate(
                zone_repo=zone_repo,
                risk_repo=risk_repo,
                alert_repo=alert_repo,
                zone=zone,
                water_level_cm=payload.water_height_cm,
                thresholds=bottle_thresholds,
                sensor_tier=sensor_tier,
                sensor_note=sensor_note,
                now=now,
            )

            await session.commit()

    response = Esp32TelemetryResponse(
        status="ok",
        device_id=payload.device_id,
        distance_cm=payload.distance_cm,
        water_height_cm=payload.water_height_cm,
        water_level_pct=payload.water_level_pct,
        risk_level=_db_safe_tier(evaluated_tier).name,
        reported_risk_level=payload.risk_level,
        zone_id=payload.zone_id,
        sensor_health="online",
        timestamp=now,
        escalated_downstream_zones=escalated_downstream,
    )
    _latest_esp32_telemetry = response.model_dump()
    return response


@telemetry_router.get("/telemetry/latest", response_model=Esp32TelemetryResponse)
async def get_latest_esp32_telemetry() -> Esp32TelemetryResponse:
    """Return the latest received ESP32 telemetry reading cleanly without errors."""
    if _latest_esp32_telemetry is not None:
        return Esp32TelemetryResponse(**_latest_esp32_telemetry)

    async with get_session() as session:
        sensor_repo = SensorReadingRepositoryImpl(session)
        recent = await sensor_repo.list_for_zone("zone-kalam", limit=1)
        if recent and recent[0].source == "real":
            latest = recent[0]
            height_cm = latest.water_level.centimetres
            tier, _, _ = _evaluate_bottle_risk(height_cm)
            pct = round(min(100.0, max(0.0, (height_cm / 17.0) * 100.0)), 1)
            return Esp32TelemetryResponse(
                status="ok",
                device_id="esp32-bottle-01",
                distance_cm=round(max(0.0, 17.0 - height_cm), 2),
                water_height_cm=height_cm,
                water_level_pct=pct,
                risk_level=tier.name,
                reported_risk_level=tier.name,
                zone_id=latest.zone_id,
                sensor_health="online",
                timestamp=latest.timestamp,
                escalated_downstream_zones=[],
            )

    return Esp32TelemetryResponse(
        status="waiting",
        device_id=None,
        distance_cm=None,
        water_height_cm=0.0,
        water_level_pct=0.0,
        risk_level="LOW",
        reported_risk_level=None,
        zone_id="zone-kalam",
        sensor_health="offline",
        timestamp=None,
        escalated_downstream_zones=[],
    )
