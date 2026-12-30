"""ExpAnomalyForensicsStudio: modular multimodal experimental interpretation, archetype forensics, SAMPL engine, and non-destructive contract gate."""
from __future__ import annotations

from .contract_verifier import (
    RESULT_BUDGET_BYTES,
    VerificationReport,
    WorkspaceVerifier,
    execute_oneshot_audit,
    prepare_forensic_workspace,
    verify_deliverable_bundle,
)
from .curve_forensics import (
    ArchetypeFinding,
    CohortSensitivity,
    ForensicsEngine,
    ForensicsReport,
    HypothesisEntry,
    LinearityDiagnostic,
    TrajectoryDescriptor,
)
from .diagnostics_runner import DiagnosticSuiteRunner
from .format_ingestor import (
    CorpusSnapshot,
    CorpusState,
    FormatIngestor,
    SheetKind,
)
from .sampl_inference import (
    SamplEngine,
    SamplInferenceTuple,
    format_p_exact,
)

__version__ = "2.0.0"

__all__ = [
    "ArchetypeFinding",
    "CohortSensitivity",
    "CorpusSnapshot",
    "CorpusState",
    "DiagnosticSuiteRunner",
    "ForensicsEngine",
    "ForensicsReport",
    "FormatIngestor",
    "HypothesisEntry",
    "LinearityDiagnostic",
    "RESULT_BUDGET_BYTES",
    "SamplEngine",
    "SamplInferenceTuple",
    "SheetKind",
    "TrajectoryDescriptor",
    "VerificationReport",
    "WorkspaceVerifier",
    "__version__",
    "execute_oneshot_audit",
    "format_p_exact",
    "prepare_forensic_workspace",
    "verify_deliverable_bundle",
]
