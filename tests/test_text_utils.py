"""Tests for AsciiDoc conversion and code-aware RTD Markdown cleaning."""

import pytest

from ansible_know.text_utils import clean_asciidoc, clean_rtd_markdown

_SYNTHETIC_ADOC = """= Sample CoP Page

NOTE: Read this first.

[%collapsible]
====
Hidden details
====

Explanations:: Why this matters.

[source,yaml]
----
- name: Example
  ansible.builtin.debug:
    msg: hello
----

See <<_anchor,Be descriptive>> and <<_nolabel>>.
"""


def test_clean_asciidoc_empty():
    assert clean_asciidoc("") == ("", "")


def test_clean_asciidoc_synthetic_fixture():
    content, title = clean_asciidoc(_SYNTHETIC_ADOC)
    assert title == "Sample CoP Page"
    assert content.startswith("# Sample CoP Page")
    assert "[%collapsible]" not in content
    assert "====" not in content
    assert "**Explanations**" in content
    assert "```yaml" in content
    assert "```" in content
    assert "Be descriptive" in content
    assert "<<_anchor" not in content
    assert "<<_nolabel>>" not in content
    assert "> **Note:**" in content


@pytest.mark.parametrize("suffix", [
    "[¶](#rules)",
    '[¶](#rules "Permanent link")',
    "[¶](https://docs.ansible.com/projects/lint/rules/#rules)",
    "[](../rules/#rules)",
    "\uf0c1",
    "¶",
])
@pytest.mark.parametrize("indent", ["", " ", "  ", "   "])
def test_clean_rtd_heading_permalink_variants(suffix, indent):
    raw = f"{indent}# Rules {suffix}\n\nBody.\n\n{indent}## YAML {suffix}\n\nMore."
    content, title = clean_rtd_markdown(raw)
    assert title == "Rules"
    assert content == f"{indent}# Rules\n\nBody.\n\n{indent}## YAML\n\nMore."
    assert clean_rtd_markdown(content) == (content, title)


def test_clean_rtd_preserves_non_permalink_content():
    body = "See [¶](https://example.com/#paragraph) and [guide](#guide). The ¶ symbol matters."
    raw = f"# Guide [documentation](https://example.com/guide)\n\n{body}"
    assert clean_rtd_markdown(raw) == (raw, "Guide [documentation](https://example.com/guide)")


@pytest.mark.parametrize("fence", ["```", "~~~"])
def test_clean_rtd_preserves_fenced_examples(fence):
    raw = f"# Guide\n\n{fence}markdown\n## Example [¶](#example)\n{fence}\n\n## Real [¶](#real)"
    content, title = clean_rtd_markdown(raw)
    assert title == "Guide"
    assert "## Example [¶](#example)" in content
    assert content.endswith("## Real")


@pytest.mark.parametrize("raw", [
    "    # Literal [¶](#literal)",
    "\t# Literal [¶](#literal)",
    "```markdown\n# Example [¶](#example)\n```",
    "~~~markdown\n# Example [¶](#example)\n~~~",
    "# Guide\n\n```markdown\n# Example [¶](#example)\n\n\n\n```",
    "# Guide\n\n    # Example [¶](#example)\n\n    Body.",
])
def test_clean_rtd_preserves_code_and_is_idempotent(raw):
    result = clean_rtd_markdown(raw)
    assert result == (raw, "Guide" if raw.startswith("# Guide") else "")
    assert clean_rtd_markdown(result[0]) == result


@pytest.mark.parametrize("prefix", [
    "```markdown\n# Example [¶](#example)\n```\n\n",
    "    # Example [¶](#example)\n\n",
])
def test_clean_rtd_selects_real_title_after_code_without_dropping_examples(prefix):
    raw = prefix + "   # Actual [¶](#actual)\n\nBody."
    result = clean_rtd_markdown(raw)
    assert result == (prefix + "   # Actual\n\nBody.", "Actual")
    assert clean_rtd_markdown(result[0]) == result


@pytest.mark.parametrize("raw", [
    "```html\n<!DOCTYPE html>\n```",
    "    <!DOCTYPE html>",
    "# Guide\n\n\n\n```html\n<!DOCTYPE html>\n```",
])
def test_clean_rtd_does_not_remove_doctype_from_code(raw):
    content, title = clean_rtd_markdown(raw)
    assert "<!DOCTYPE html>" in content
    assert clean_rtd_markdown(content) == (content, title)


@pytest.mark.parametrize("indent", [" \t", "  \t", "   \t"])
def test_clean_rtd_keeps_tab_expanded_code_before_title(indent):
    code = f"{indent}# Literal [¶](#literal)"
    raw = f"{code}\n\n# Real\n\nBody."
    result = clean_rtd_markdown(raw)
    assert result == (raw, "Real")
    assert clean_rtd_markdown(result[0]) == result
