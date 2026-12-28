"""Independent Stage 3 RefinementAgent for variant-driven query generalization."""
from .agent import run_refinement
from .prompts import (
    REFINEMENT_COMPILE_REPAIR_SYSTEM_PROMPT,
    REFINEMENT_REPAIR_SYSTEM_PROMPT,
    render_refinement,
    summarize_rejected_attempt,
)

__all__ = [
    'REFINEMENT_COMPILE_REPAIR_SYSTEM_PROMPT',
    'REFINEMENT_REPAIR_SYSTEM_PROMPT',
    'render_refinement',
    'run_refinement',
    'summarize_rejected_attempt',
]
