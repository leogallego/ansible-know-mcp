"""Tests for ansible_know.text_utils AsciiDoc conversion."""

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
def test_clean_rtd_heading_permalink_variants(suffix):
    raw = f"# Rules {suffix}\n\nBody.\n\n## YAML {suffix}\n\nMore."
    content, title = clean_rtd_markdown(raw)
    assert title == "Rules"
    assert content == "# Rules\n\nBody.\n\n## YAML\n\nMore."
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
