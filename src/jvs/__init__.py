"""JVS: Temporal-Causal Knowledge Graph & Cross-Session Causal QA."""

from jvs.application.engine import CausalEngine
from jvs.config import JVSSettings
from jvs.domain.models import (
    AgentActionType,
    AgentStepTrace,
    CausalEdge,
    ConflictAlert,
    Event,
    IncrementalMergeResult,
    IncrementalRelation,
    QAAnswer,
    Question,
)

__version__ = "2.1.0"

__all__ = [
    "AgentActionType",
    "AgentStepTrace",
    "CausalEdge",
    "CausalEngine",
    "ConflictAlert",
    "Event",
    "IncrementalMergeResult",
    "IncrementalRelation",
    "JVSSettings",
    "QAAnswer",
    "Question",
    "__version__",
]
