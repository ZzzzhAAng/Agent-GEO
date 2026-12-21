"""Output parsing helpers for the platform content tools."""
from __future__ import annotations

from typing import List, Tuple


# Tool output separator
MODIFICATION_SUMMARY_SEPARATOR = "---MODIFICATION_SUMMARY---"


def _clean_html_content(content: str) -> str:
    """
    Clean HTML content from LLM output

    Handles the following cases:
    - Remove code block markers (```html ... ```)
    - Validate presence of HTML tags
    - Wrap plain text in <p> tags
    """
    # Remove code block markers
    if content.startswith("```html"):
        content = content[7:]
    elif content.startswith("```"):
        content = content[3:]
    if content.endswith("```"):
        content = content[:-3]
    content = content.strip()

    # If content is empty, return empty
    if not content:
        return ""

    # Validate HTML tags, wrap in tags if plain text
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(content, 'html.parser')
    # Check if there are any tags
    if not soup.find():
        # Plain text, wrap in <p>
        content = f"<p>{content}</p>"

    return content


def parse_tool_output(raw_output: str) -> Tuple[str, List[str]]:
    """
    Parse tool output, separate content and modification summary

    Args:
        raw_output: Raw output from tool, format:
            [Modified complete content]

            ---MODIFICATION_SUMMARY---
            - Change 1
            - Change 2

    Returns:
        Tuple[str, List[str]]: (Clean content, list of key changes)
    """
    if MODIFICATION_SUMMARY_SEPARATOR in raw_output:
        parts = raw_output.split(MODIFICATION_SUMMARY_SEPARATOR, 1)
        content = parts[0].strip()
        summary_section = parts[1].strip()
    else:
        content = raw_output.strip()
        summary_section = ""

    # Clean code block markers (LLM may return ```html ... ```)
    content = _clean_html_content(content)

    # Parse list of changes
    key_changes = []
    if summary_section:
        for line in summary_section.split("\n"):
            line = line.strip()
            if line:
                # Remove common list markers
                clean_line = line.lstrip("-•*").strip()
                if clean_line:
                    key_changes.append(clean_line)

    return content, key_changes
