from langchain_core.prompts import ChatPromptTemplate
from agentgeo.tools.llm import get_llm_from_config
from .contracts import ContentToolInput
from .output_parsing import MODIFICATION_SUMMARY_SEPARATOR, clean_html_content
from .structure.validation import validate_structure
from .utils import build_context_section, PRESERVATION_RULES


class StructureOptimizationInput(ContentToolInput):
    pass

def optimize_structure(target_content: str, context_before: str = "", context_after: str = "", core_idea: str = "", previous_modifications: str = "", config_path: str = "") -> str:
    """Injects semantic HTML tags (H2, UL, Strong) to structure the text."""
    llm = get_llm_from_config(config_path)
    context_section = build_context_section(context_before, context_after)

    # Build history section
    history_section = ""
    if previous_modifications:
        history_section = f"""
⚠️ PREVIOUS MODIFICATIONS (MUST PRESERVE):
{previous_modifications}
"""

    prompt = ChatPromptTemplate.from_template("""
You are an HTML Semantic Architect. Transform the unstructured text into parser-friendly, structured HTML.

{context_section}

Core idea: {core_idea}
{history_section}

{preservation_rules}

SPECIFIC INSTRUCTIONS:
1. Add headings one level at a time, using only existing words and punctuation. Preserve every question,
   answer, version and condition in its original order. Keep links, attributes and existing components intact.
   Keep every version or condition in the same block as its claim. Never split them across headings or list items.
2. **List Conversion**: Detect sentences that list items (e.g., "We have A, B, and C") and convert them into `<ul><li>` or `<ol><li>`.
3. **Emphasis**: Wrap key entities (defined in the text) with `<strong>` or `<em>`.
4. **NO TEXT CHANGES**: You are strictly forbidden from changing the wording, tone, or length of the text. ONLY add HTML tags.

=== TARGET CONTENT (HTML Fragment) ===
{target_content}
=== END TARGET CONTENT ===

OUTPUT FORMAT:
[Structured HTML content...]

---MODIFICATION_SUMMARY---
- [Change 1]
""")

    response = llm.invoke(prompt.format(
        target_content=target_content, 
        context_section=context_section,
        preservation_rules=PRESERVATION_RULES,
        core_idea=core_idea,
        history_section=history_section
    ))
    fragment = response.content.partition(MODIFICATION_SUMMARY_SEPARATOR)[0]
    validate_structure(target_content, clean_html_content(fragment.strip()))
    return response.content
