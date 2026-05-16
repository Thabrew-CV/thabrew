"""LLM prompts.

`event_analysis.py` is the only prompt in Phase 7 step 2. Each prompt
module exposes:

  * A function `render_<name>_prompt(...) -> tuple[str, str]` returning
    `(system, user)` strings — pure, deterministic, golden-file-tested.
  * A `<NAME>_TOOL` JSON-schema dict the LLMClient passes as the forced
    tool definition.
"""

from thabrew.llm.prompts.event_analysis import (
    EVENT_ANALYSIS_TOOL,
    render_event_analysis_prompt,
)

__all__ = ["EVENT_ANALYSIS_TOOL", "render_event_analysis_prompt"]
