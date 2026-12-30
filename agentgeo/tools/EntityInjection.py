from pydantic import Field
from langchain_core.prompts import ChatPromptTemplate
from agentgeo.tools.llm import get_llm_from_config
from .contracts import ContentToolInput
from .utils import build_context_section, PRESERVATION_RULES


class EntityInjectionInput(ContentToolInput):
    missing_entities: str = Field(..., description="The specific facts, numbers, or attributes missing from the content (e.g., 'Price: $299', 'Battery: 5000mAh').")

def inject_entities(missing_entities: str, target_content: str, context_before: str = "", context_after: str = "", core_idea: str = "", previous_modifications: str = "", config_path: str = "") -> str:
    """Weaves missing specific entities/facts naturally into the HTML content."""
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
You are a Content Enricher and HTML Editor. 
Your task is to perform a "surgical injection" of missing information into the provided HTML fragment.

Missing Entities/Facts to Inject: "{missing_entities}"

{context_section}
                                              
Core idea: {core_idea}
{history_section}

{preservation_rules}

SPECIFIC INSTRUCTIONS:
1. **Locate the Best Spot**: Analyze the HTML content to find the most semantically relevant place.
2. **Rewriting**: Rewrite the relevant sentence/paragraph to naturally include the new fact. 
3. **Semantic Highlighting**: Wrap the injected entity in `<strong>` tags.
4. **Preserve Structure**: Do NOT remove existing links (`<a href...>`) or formatting unless necessary for the rewrite.
5. **Output**: Return the FULL modified HTML chunk.

=== TARGET CONTENT (HTML Fragment) ===
{target_content}
=== END TARGET CONTENT ===

OUTPUT FORMAT:
first output the enhanced HTML content, then the summary.

[Enhanced HTML content...]

---MODIFICATION_SUMMARY---
- [Inserted '{missing_entities}']
""")

    response = llm.invoke(prompt.format(
        missing_entities=missing_entities,
        target_content=target_content, 
        context_section=context_section,
        core_idea=core_idea,
        preservation_rules=PRESERVATION_RULES,
        history_section=history_section
    ))
    return response.content
