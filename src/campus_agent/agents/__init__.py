"""多 Agent 语义与事务规划框架。"""

from .capture import CaptureAgent, CaptureInput, CaptureResult, detect_platform
from .llm_extractor import ExtractionResult, LLMExtractor, build_extraction_prompt
from .persona import (
    ActionPlan,
    PERSONA_PROFILES,
    PersonaMode,
    PersonaPlanner,
    PersonaPolicy,
    get_persona_policy,
    score_for_persona,
)
from .pipeline import AssistantPipeline, CaptureAndIngestReport, PipelineIngestReport
from .query import Citation, QueryAgent, QueryAnswer
from .semantic_router import RouteDecision, SemanticRouter, classify_data_class, is_noise_text
from .verifier import (
    ExtractedEvidence,
    ExtractionPayload,
    SpanVerifier,
    VerificationReport,
    VerifiedFieldEvidence,
    is_relative_time_expr,
    parse_span,
    reanchor_verbatim_span,
    weighted_geometric_mean,
)

__all__ = [
    "ActionPlan",
    "AssistantPipeline",
    "CaptureAgent",
    "CaptureAndIngestReport",
    "CaptureInput",
    "CaptureResult",
    "Citation",
    "ExtractedEvidence",
    "ExtractionPayload",
    "ExtractionResult",
    "LLMExtractor",
    "PERSONA_PROFILES",
    "PersonaMode",
    "PersonaPlanner",
    "PersonaPolicy",
    "PipelineIngestReport",
    "QueryAgent",
    "QueryAnswer",
    "RouteDecision",
    "SemanticRouter",
    "SpanVerifier",
    "VerificationReport",
    "VerifiedFieldEvidence",
    "build_extraction_prompt",
    "classify_data_class",
    "detect_platform",
    "get_persona_policy",
    "is_noise_text",
    "is_relative_time_expr",
    "parse_span",
    "reanchor_verbatim_span",
    "score_for_persona",
    "weighted_geometric_mean",
]
