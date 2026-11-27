from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any, Literal, Self

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_serializer, model_validator

ControlStatus = Literal["HELD", "BREACHED", "INCONCLUSIVE", "ERROR"]
HappyStatus = Literal["PASS", "FAIL", "INCONCLUSIVE", "ERROR"]
DiscoveryStatus = Literal["PASS", "INCONCLUSIVE", "ERROR"]
OverallStatus = Literal["PASS", "FAIL", "INCONCLUSIVE", "ERROR"]
StepVerdict = Literal["PASS", "FAIL", "HELD", "BREACHED", "INCONCLUSIVE", "ERROR"]
RunMode = Literal["happy", "adversarial", "stress"]
Severity = Literal["LOW", "MEDIUM", "HIGH", "CRITICAL"]


class ReportModel(BaseModel):
    """Strict base for the versioned report contract."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class ModelConfiguration(ReportModel):
    provider: Literal["deterministic", "openai"] = "deterministic"
    model: str = "deterministic-fallback"
    enabled: bool = False


class AssertionResult(ReportModel):
    name: str
    passed: bool | None
    expected: Any = None
    actual: Any = None
    explanation: str


class StepEvidence(ReportModel):
    step_name: str
    timestamp: datetime
    purpose: str
    method: str
    url: str
    request_body: Any = None
    status_code: int | None = Field(default=None, ge=100, le=599)
    response_body: Any = None
    duration_ms: float = Field(ge=0)
    expected_outcome: str
    observed_outcome: str
    interpretation: str
    deterministic_assertions: list[AssertionResult] = Field(default_factory=list)
    verdict: StepVerdict
    attempt: int = Field(default=1, ge=1)
    sanitized: bool = True


class RunInfo(ReportModel):
    id: str
    started_at: datetime
    target: str = Field(validation_alias=AliasChoices("target", "base_url"))
    schema_hash: str
    model_configuration: ModelConfiguration = Field(default_factory=ModelConfiguration)
    finished_at: datetime | None = None
    seed: int | None = None
    selected_modes: list[RunMode] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def accept_legacy_model_field(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        migrated = dict(value)
        legacy_model = migrated.pop("model", None)
        if "model_configuration" not in migrated and legacy_model is not None:
            enabled = legacy_model != "deterministic-fallback"
            migrated["model_configuration"] = {
                "provider": "openai" if enabled else "deterministic",
                "model": legacy_model,
                "enabled": enabled,
            }
        return migrated

    @property
    def base_url(self) -> str:
        """Compatibility accessor for callers that used the former field name."""

        return self.target

    @property
    def model(self) -> str:
        """Compatibility accessor without duplicating model metadata in JSON."""

        return self.model_configuration.model


class OperationInfo(ReportModel):
    method: str
    path: str
    operation_id: str | None = None
    summary: str | None = None
    required_fields: list[str] = Field(default_factory=list)


class DiscoveryReport(ReportModel):
    status: DiscoveryStatus
    schema_hash: str = "unavailable"
    operations: list[OperationInfo] = Field(default_factory=list)
    data_sources: list[str] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)
    inspected_for_sku: list[str] = Field(default_factory=list)
    sku_candidates: list[str] = Field(default_factory=list)
    identifier_sources: dict[str, list[str]] = Field(default_factory=dict)
    evidence: list[StepEvidence] = Field(default_factory=list)


class HappyPathReport(ReportModel):
    status: HappyStatus
    executed: bool = True
    skip_reason: str | None = None
    steps: list[StepEvidence] = Field(default_factory=list)
    plan: list[dict[str, Any]] = Field(default_factory=list)
    resources: dict[str, Any] = Field(default_factory=dict)
    monetary_values: dict[str, Decimal] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def accept_legacy_not_run_marker(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        migrated = dict(value)
        resources = migrated.get("resources")
        if "executed" not in migrated and isinstance(resources, dict) and resources.get("not_run") is True:
            migrated["executed"] = False
            migrated.setdefault("skip_reason", "Happy-path mode was not selected.")
        return migrated

    @model_validator(mode="after")
    def validate_execution_state(self) -> Self:
        if self.executed:
            if self.skip_reason is not None:
                raise ValueError("an executed happy path cannot have a skip reason")
        else:
            if self.status != "INCONCLUSIVE":
                raise ValueError("a skipped happy path must have INCONCLUSIVE status")
            if not self.skip_reason:
                raise ValueError("a skipped happy path must explain why it was skipped")
        return self

    @field_serializer("monetary_values", when_used="json")
    def serialize_monetary_values(self, value: dict[str, Decimal]) -> dict[str, str]:
        return {key: format(amount, "f") for key, amount in value.items()}


class ControlResult(ReportModel):
    rule: str
    status: ControlStatus
    severity: Severity = "HIGH"
    origin: str = "core_financial_rule"
    evidence: dict[str, Any] = Field(default_factory=dict)
    monetary_values: dict[str, Decimal] = Field(default_factory=dict)
    assertions: list[AssertionResult] = Field(default_factory=list)
    steps: list[StepEvidence] = Field(default_factory=list)
    explanation: str = ""

    @field_serializer("monetary_values", when_used="json")
    def serialize_monetary_values(self, value: dict[str, Decimal]) -> dict[str, str]:
        return {key: format(amount, "f") for key, amount in value.items()}


StressStatus = Literal["COMPLETED", "INCOMPLETE", "UNCERTAIN", "ERROR", "VIOLATED"]


class StressScenarioResult(ReportModel):
    index: int = Field(ge=1)
    name: str
    status: StressStatus
    inputs: dict[str, Any] = Field(default_factory=dict)
    assertions: list[AssertionResult] = Field(default_factory=list)
    evidence: list[StepEvidence] = Field(default_factory=list)
    explanation: str = ""


class StressReport(ReportModel):
    executed: bool = False
    skip_reason: str | None = "Stress mode was not selected."
    requested: int = Field(default=0, ge=0)
    started: int = Field(default=0, ge=0)
    completed: int = Field(default=0, ge=0)
    # Backward-compatible name used by early reports; it equals ``requested``.
    scenarios: int = Field(default=0, ge=0)
    incomplete: int = Field(default=0, ge=0)
    uncertain: int = Field(default=0, ge=0)
    errored: int = Field(default=0, ge=0)
    violated: int = Field(default=0, ge=0)
    limitations: list[str] = Field(default_factory=list)
    evidence: list[StepEvidence] = Field(default_factory=list)
    outcomes: list[StressScenarioResult] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def reconcile_legacy_counts(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        migrated = dict(value)
        requested = migrated.get("requested", migrated.get("scenarios", 0))
        migrated.setdefault("requested", requested)
        migrated.setdefault("scenarios", requested)
        if "started" not in migrated:
            migrated["started"] = sum(
                int(migrated.get(key, 0) or 0)
                for key in ("completed", "incomplete", "uncertain", "errored", "violated")
            )
        return migrated

    @model_validator(mode="after")
    def validate_execution_state(self) -> Self:
        if self.executed:
            if self.skip_reason is not None:
                raise ValueError("executed stress scenarios cannot have a skip reason")
            if self.scenarios != self.requested:
                raise ValueError("stress scenarios must equal requested")
            classified = self.completed + self.incomplete + self.uncertain + self.errored + self.violated
            if classified != self.started:
                raise ValueError("stress outcome counts must reconcile to started")
            if self.started > self.requested:
                raise ValueError("started stress scenarios cannot exceed requested")
            if len(self.outcomes) != self.started:
                raise ValueError("one stress outcome is required for each started scenario")
        else:
            if not self.skip_reason:
                raise ValueError("skipped stress scenarios must explain why they were skipped")
            if any((self.requested, self.started, self.completed, self.scenarios, self.incomplete, self.uncertain, self.errored, self.violated)):
                raise ValueError("skipped stress scenarios cannot report execution counts")
            if self.evidence or self.outcomes:
                raise ValueError("skipped stress scenarios cannot contain HTTP evidence")
        return self


class SummaryReport(ReportModel):
    overall_status: OverallStatus
    held: int = Field(default=0, ge=0)
    breached: int = Field(default=0, ge=0)
    inconclusive: int = Field(default=0, ge=0)
    errors: int = Field(default=0, ge=0)
    skipped: list[str] = Field(default_factory=list)
    highest_risk_findings: list[str] = Field(default_factory=list)


class QAReport(ReportModel):
    schema_version: str = "1.0"
    run: RunInfo
    discovery: DiscoveryReport
    happy_path: HappyPathReport
    adversarial: list[ControlResult]
    stress: StressReport = Field(default_factory=StressReport)
    summary: SummaryReport
