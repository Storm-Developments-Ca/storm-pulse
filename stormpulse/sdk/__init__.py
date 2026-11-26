"""The Storm Pulse integration SDK (CORE-007 decision 5).

Foundation (CORE-000): imports nothing else from ``stormpulse`` and mutates
nothing; the wizard engine owns side effects. ``SDK_API`` versions the
contract: a plan or manifest built against a newer one is refused (I14).
"""

from __future__ import annotations

from stormpulse.sdk.declaration import (
    SdkCommandHandler,
    SdkCommandMode,
    SdkCommandSpec,
    SdkComponent,
    SdkConfigError,
    SdkDeploySubject,
    SdkEventSource,
    SdkIntegration,
    SdkJobHandler,
    SdkJobOutcome,
    SdkParamDef,
    SdkProgress,
    command_specs_digest,
)
from stormpulse.sdk.findings import Finding, Severity, severity_rank
from stormpulse.sdk.plan import (
    CaddyDropIn,
    ClaimTomlSection,
    CreateSystemdUserUnit,
    InitContext,
    InitPlan,
    InstallBinary,
    InstallFile,
    Mutation,
    MutationKind,
    RestartOrReload,
    TomlScalar,
    VerifyProbe,
    mutation_kind,
)
from stormpulse.sdk.questions import (
    Answer,
    Answers,
    Question,
    QuestionKind,
    answers_from,
)
from stormpulse.sdk.readiness import (
    CAPABILITY_RE,
    Capability,
    CapabilityLiveness,
    CapabilityStatus,
    DependencyRequirement,
    ReadinessReport,
    ReadinessState,
    is_capability_token,
)
from stormpulse.sdk.wizard import IntegrationWizard

# 2: ``SdkIntegration.components`` and ``SdkComponent`` (CORE-011 d7), additive.
# 3: ``SdkIntegration.event_source`` and ``SdkEventSource`` (CORE-011 d6), additive.
SDK_API: int = 3

__all__ = [
    "SDK_API",
    # declaration surface (CORE-007 external adapters)
    "SdkCommandHandler",
    "SdkCommandMode",
    "SdkCommandSpec",
    "SdkComponent",
    "SdkDeploySubject",
    "SdkConfigError",
    "SdkEventSource",
    "SdkIntegration",
    "SdkJobHandler",
    "SdkJobOutcome",
    "SdkParamDef",
    "SdkProgress",
    "command_specs_digest",
    # findings
    "Finding",
    "Severity",
    "severity_rank",
    # questions
    "Answer",
    "Answers",
    "Question",
    "QuestionKind",
    "answers_from",
    # readiness
    "CAPABILITY_RE",
    "Capability",
    "CapabilityLiveness",
    "CapabilityStatus",
    "DependencyRequirement",
    "ReadinessReport",
    "ReadinessState",
    "is_capability_token",
    # plan
    "CaddyDropIn",
    "ClaimTomlSection",
    "CreateSystemdUserUnit",
    "InitContext",
    "InitPlan",
    "InstallBinary",
    "InstallFile",
    "Mutation",
    "MutationKind",
    "RestartOrReload",
    "TomlScalar",
    "VerifyProbe",
    "mutation_kind",
    # wizard
    "IntegrationWizard",
]
