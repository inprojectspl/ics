"""Unit tests for `app.html_markdown.html_to_markdown`: non-obvious HTML
constructs must get a sensible Markdown representation, and noise (scripts,
styles, comments) must disappear entirely."""

from __future__ import annotations

import re

from app.html_markdown import html_to_markdown


def test_headings_and_paragraphs():
    md = html_to_markdown("<h1>Title</h1><h3>Section</h3><p>Paragraph.</p>")
    assert "# Title" in md
    assert "### Section" in md
    assert "Paragraph." in md


def test_table_with_thead_tbody():
    md = html_to_markdown(
        "<table><thead><tr><th>Name</th><th>Age</th></tr></thead>"
        "<tbody><tr><td>Alice</td><td>30</td></tr>"
        "<tr><td>Bob</td><td>25</td></tr></tbody></table>"
    )
    assert "| Name | Age |" in md
    assert "| Alice | 30 |" in md
    assert "| Bob | 25 |" in md
    assert "---" in md  # table header separator


def test_nested_lists_keep_structure():
    md = html_to_markdown("<ul><li>a<ul><li>a1</li><li>a2</li></ul></li><li>b</li></ul>")
    assert "- a" in md
    assert "- a1" in md and "- a2" in md
    assert "- b" in md
    # nesting = indentation relative to the parent
    assert md.index("- a1") > md.index("- a")
    a1_line = next(line for line in md.splitlines() if "a1" in line)
    assert a1_line.startswith(("\t", "  ", "    "))


def test_ordered_list():
    md = html_to_markdown("<ol><li>one</li><li>two</li></ol>")
    assert "1. one" in md
    assert "2. two" in md


def test_links_and_images():
    md = html_to_markdown(
        '<p><a href="https://example.com">link text</a><img src="logo.png" alt="Company logo"></p>'
    )
    assert "[link text](https://example.com)" in md
    assert "![Company logo](logo.png)" in md


def test_pre_code_block_preserved():
    md = html_to_markdown("<pre><code>def f(x):\n    return x  # <important>\n</code></pre>")
    assert "def f(x):" in md
    assert "return x" in md
    # code gets a block representation (fence or indent), not a run of inline text
    assert "```" in md or "    def f(x):" in md


def test_inline_formatting():
    md = html_to_markdown("<p><strong>bold</strong> and <em>italic</em> plus <code>code</code></p>")
    assert "**bold**" in md
    assert "*italic*" in md
    assert "`code`" in md


def test_blockquote():
    md = html_to_markdown("<blockquote>quoted text</blockquote>")
    assert "> quoted text" in md


def test_html_comments_do_not_leak():
    md = html_to_markdown("<p>before</p><!-- secret: do not show -->\n<p>after</p>")
    assert "secret" not in md
    assert "before" in md and "after" in md


def test_script_style_head_noscript_stripped():
    md = html_to_markdown(
        "<html><head><title>head-title</title><style>.x{color:red}</style></head>"
        "<body><noscript>enable JS</noscript><script>var s='script-body'</script>"
        "<template><p>template-body</p></template><p>content</p></body></html>"
    )
    assert md.count("content") == 1
    for noise in ("head-title", "color:red", "script-body", "enable JS", "template-body"):
        assert noise not in md


def test_entities_decoded():
    md = html_to_markdown("<p>A&amp;B &lt;tag&gt; &copy; coffee&nbsp;with milk</p>")
    assert "A&B" in md
    assert "©" in md
    assert "coffee" in md and "milk" in md
    assert "&amp;" not in md and "&nbsp;" not in md


def test_malformed_html_does_not_crash():
    md = html_to_markdown("<div><p>unclosed <b>bold<p>next paragraph</div><span>")
    assert "unclosed" in md
    assert "next paragraph" in md


def test_br_becomes_line_break():
    md = html_to_markdown("<p>line one<br>line two</p>")
    one = next(line for line in md.splitlines() if "line one" in line)
    assert "line two" not in one


def test_definition_list_content_survives():
    md = html_to_markdown("<dl><dt>Term</dt><dd>Term definition</dd></dl>")
    assert "Term" in md
    assert "Term definition" in md


def test_blank_line_runs_collapsed():
    md = html_to_markdown("<p>a</p><div></div><div></div><div></div><p>b</p>")
    assert "\n\n\n" not in md


def test_full_page_shape():
    md = html_to_markdown(
        "<html><head><script src='app.js'></script></head><body>"
        "<nav><a href='/'>Home</a></nav>"
        "<h1>Report</h1><p>Report introduction.</p>"
        "<table><tr><th>K</th></tr><tr><td>v</td></tr></table>"
        "</body></html>"
    )
    assert md.startswith("[Home](/)") or md.startswith("# Report") or "# Report" in md
    assert "Report introduction." in md
    assert "| K |" in md


def test_head_without_end_tag_keeps_the_body():
    # `</head>` is optional in HTML; `html.parser` then nests the body in the
    # head, and the head is removed as noise.
    md = html_to_markdown(
        "<html><head><title>head-title</title><meta charset='utf-8'>"
        "<link rel='icon' href='icon.png'><style>.x{color:red}</style>"
        "<body><h1>Report</h1><p>Body text.</p></body></html>"
    )
    assert md == "# Report\n\nBody text."


def test_embedded_image_data_is_dropped_and_the_alt_text_kept():
    data = "data:image/png;base64," + "QUJD" * 500
    md = html_to_markdown(
        f"<p>before<img alt='Sales chart' src='{data}'>after</p>"
        f"<p><img src=' DATA:image/png;base64,QUJD'></p>"
        "<p><img alt='logo' src='img/logo.png'></p>"
    )
    assert "before Sales chart after" in " ".join(md.split())
    assert "![logo](img/logo.png)" in md
    assert "base64" not in md and "QUJD" not in md


def test_data_uri_links_keep_only_their_text():
    md = html_to_markdown(
        "<p><a href='data:text/plain;base64,QUJD'>download</a> and <a href='/x'>normal</a></p>"
        "<video poster='data:image/png;base64,QUJD' src='clip.mp4'>clip</video>"
    )
    assert "download and [normal](/x)" in md
    assert "[clip](clip.mp4)" in md
    assert "QUJD" not in md


def test_hidden_elements_are_dropped():
    md = html_to_markdown(
        "<p>seen</p>"
        "<div hidden><p>by attribute</p></div>"
        "<div style='color:red; display : none'><p>by style</p></div>"
        "<span style='VISIBILITY:HIDDEN'>by visibility</span>"
        "<p hidden='until-found'>findable</p>"
        "<p style='display:block'>block</p>"
    )
    assert md == "seen\n\nfindable\n\nblock"


def test_removed_element_without_end_tag_keeps_what_follows_it():
    """`</p>`, `</li>`, `</tr>` and `</td>` are optional too. `html.parser`
    nests what follows inside the unclosed element; removing a hidden one
    must not take the rest of the page with it."""

    def words(html: str) -> list[str]:
        return re.findall(r"\w+", html_to_markdown(html))

    assert words("<p hidden>gone<p>second<p>third") == ["second", "third"]
    assert words("<ul><li>one<li hidden>gone<li>three</ul>") == ["one", "three"]
    assert words("<table><tr><td>r1<tr hidden><td>gone<tr><td>r3</table>") == ["r1", "r3"]
    assert words("<dl><dt hidden>gone<dd>definition</dl>") == ["definition"]
    # A block inside inline markup ends the paragraph as well.
    assert words("<p hidden>gone <b>gone<div>shown</div></b><p>next") == ["shown", "next"]


def test_removed_element_takes_what_belongs_to_it():
    def words(html: str) -> list[str]:
        return re.findall(r"\w+", html_to_markdown(html))

    # An item of a nested list is part of the hidden item, the next item is not.
    assert words("<ul><li hidden>gone<ul><li>gone</li></ul><li>shown</ul>") == ["shown"]
    # `</div>` is not optional: everything up to it is inside.
    assert words("<div hidden><p>gone<p>gone</div><p>shown") == ["shown"]
    assert words("<p hidden><button><div>gone</div></button><p>shown") == ["shown"]
    # Head content of a page that never opens a body.
    page = (
        "<head><title>gone</title><noscript><img alt='gone' src='x.png'></noscript><h1>shown</h1>"
    )
    assert words(page) == ["shown"]


def test_table_boundaries_end_what_a_cell_holds():
    def words(html: str) -> list[str]:
        return re.findall(r"[a-z]+", html_to_markdown(html))

    page = "<table><tr><td>one<p hidden>gone<td>two<tr><td>three</table>"
    assert words(page) == ["one", "two", "three"]
    assert words("<table><thead hidden><tr><td>gone<tbody><tr><td>shown</table>") == ["shown"]
    # A table inside the hidden item is the item's own.
    assert words("<ul><li hidden><table><tr><td>gone</td></tr></table><li>shown</ul>") == ["shown"]


def test_text_right_after_an_unclosed_head_is_kept():
    assert html_to_markdown("<head><title>T</title>Intro words.<div>block</div>") == (
        "Intro words.\n\nblock"
    )


def test_data_uri_after_any_whitespace_is_dropped():
    md = html_to_markdown("<img alt='chart' src='" + " " * 40 + "data:image/png;base64,QUJD'>")
    assert md == "chart"


def test_page_that_hides_its_body_until_a_script_runs_keeps_its_text():
    md = html_to_markdown("<body style='visibility:hidden'><p>shown later</p></body>")
    assert md == "shown later"


def test_nul_characters_are_dropped():
    assert html_to_markdown("<p>a\x00b</p>") == "ab"
