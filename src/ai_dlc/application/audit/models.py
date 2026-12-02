"""Audit events and the redaction policy applied before anything is stored (AIDLC-66)."""

import json
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from pydantic import Field, JsonValue, model_validator

from ai_dlc.application.agent_harness.models import ContractModel

ActorType = Literal["user", "agent", "service", "system"]
Result = Literal["success", "denied", "failure", "unknown"]
Code = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
REDACTED, TRUNCATED = "[REDACTED]", "[TRUNCATED]"
MAX_DETAIL_BYTES = 8 * 1024

# A key that names content or a credential is redacted whatever its value is.
_SENSITIVE_KEY = re.compile(
    r"pass(word|phrase)?|secret|token|authori[sz]ation|credential|api[-_]?key|cookie|"
    r"private[-_]?key|signature|prompt|payload|body|content|input|output|text|message|"
    r"email|phone|ssn|address",
    re.IGNORECASE,
)
# A value that looks like a credential is redacted whatever its key is.
_SENSITIVE_VALUE = re.compile(
    r"Bearer\s+\S+|Basic\s+[A-Za-z0-9+/=]{8,}|eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}|"
    r"AKIA[0-9A-Z]{16}|-----BEGIN [A-Z ]*PRIVATE KEY-----|gh[pousr]_[A-Za-z0-9]{20,}",
)


@dataclass(frozen=True)
class RedactionPolicy:
    """What may be kept in `details`. Tighten per deployment; it cannot be loosened here."""

    extra_sensitive_keys: frozenset[str] = frozenset()
    max_bytes: int = MAX_DETAIL_BYTES
    max_depth: int = 4
    max_items: int = 20
    max_keys: int = 32
    max_chars: int = 256

    def __post_init__(self):
        if self.max_bytes > MAX_DETAIL_BYTES or self.max_chars > 1024 or self.max_depth > 8:
            raise ValueError("redaction limits may only be tightened")

    def _key(self, key: str) -> bool:
        lowered = key.lower()
        return bool(_SENSITIVE_KEY.search(key)) or any(
            item.lower() in lowered for item in self.extra_sensitive_keys
        )

    def _value(self, value, depth: int):
        if value is None or isinstance(value, bool | int | float):
            return value
        if isinstance(value, str):
            if _SENSITIVE_VALUE.search(value):
                return REDACTED
            return value if len(value) <= self.max_chars else value[: self.max_chars] + "…"
        if depth >= self.max_depth:
            return TRUNCATED
        if isinstance(value, dict):
            kept = {}
            for index, (key, item) in enumerate(value.items()):
                if index >= self.max_keys:
                    kept[TRUNCATED] = True
                    break
                name = str(key)[:64]
                kept[name] = REDACTED if self._key(name) else self._value(item, depth + 1)
            return kept
        if isinstance(value, list | tuple):
            items = [self._value(item, depth + 1) for item in value[: self.max_items]]
            return [*items, TRUNCATED] if len(value) > self.max_items else items
        return REDACTED  # an object of unknown shape is never serialized into the trail

    def redact(self, details) -> dict[str, JsonValue]:
        if not details:
            return {}
        if not isinstance(details, dict):
            return {"redacted": "details_not_an_object"}
        safe = self._value(details, 0)
        if len(json.dumps(safe, separators=(",", ":")).encode()) > self.max_bytes:
            return {"redacted": "details_too_large"}
        return safe


class Actor(ContractModel):
    type: ActorType
    id: str = Field(min_length=1, max_length=256)
    provider: str | None = Field(default=None, max_length=128)

    @classmethod
    def user(cls, principal) -> "Actor":
        return cls(type="user", id=principal.subject_id, provider=principal.provider)

    @classmethod
    def agent(cls, agent_id: str) -> "Actor":
        return cls(type="agent", id=agent_id)

    @classmethod
    def system(cls, name: str) -> "Actor":
        return cls(type="system", id=name)


class AuditEvent(ContractModel):
    """Who did what to which target, when, in which initiative, with what result."""

    schema_version: Literal["1.0.0"] = "1.0.0"
    event_id: str = Code
    occurred_at: datetime
    actor: Actor
    action: str = Field(pattern=r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*){1,5}$", max_length=96)
    target_type: str = Field(pattern=r"^[a-z][a-z0-9_]{0,47}$")
    target_id: str = Field(min_length=1, max_length=256)
    # None only for platform-level events that belong to no initiative.
    initiative_id: str | None = None
    result: Result
    reason_code: str | None = Field(default=None, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
    correlation_id: str = Field(min_length=1, max_length=256)
    request_id: str | None = Field(default=None, max_length=256)
    trace_id: str | None = Field(default=None, max_length=128)
    execution_id: str | None = Field(default=None, max_length=128)
    initiative_revision: int | None = Field(default=None, ge=1)
    # Already redacted. Never raw request or response bodies.
    details: dict[str, JsonValue] = Field(default_factory=dict)

    @model_validator(mode="after")
    def valid(self):
        if self.occurred_at.tzinfo is None:
            raise ValueError("aware timestamp required")
        if len(json.dumps(self.details, separators=(",", ":")).encode()) > MAX_DETAIL_BYTES:
            raise ValueError("details too large")
        return self
