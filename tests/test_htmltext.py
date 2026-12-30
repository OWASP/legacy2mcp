from __future__ import annotations

import pytest

from legacy2mcp.htmltext import extract_text_and_title, html_to_text


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        # Adjacent block elements with no whitespace between the tags
        # (minified HTML) must not merge into one word.
        ("<p>Hello</p><p>World</p>", "Hello World"),
        ("<h1>Orders</h1><p>3 open</p>", "Orders 3 open"),
        ("<ul><li>one</li><li>two</li></ul>", "one two"),
        (
            "<table><tr><td>Alice</td><td>42</td></tr>"
            "<tr><td>Bob</td><td>7</td></tr></table>",
            "Alice 42 Bob 7",
        ),
        ("<div>First</div><div>Second</div>", "First Second"),
        ("line one<br>line two", "line one line two"),
        ("line one<br/>line two", "line one line two"),
        ("<select><option>Open</option><option>Closed</option></select>", "Open Closed"),
        # Markup that already carries whitespace collapses to one space,
        # exactly as before.
        ("<p>Hello</p>\n  <p>World</p>", "Hello World"),
        # Inline markup is not a word boundary.
        ("<p>Hello <b>world</b>!</p>", "Hello world!"),
        ("<p>Hel<b>lo</b> again</p>", "Hello again"),
        ('<p>See <a href="/orders">your orders</a>.</p>', "See your orders."),
        # Skipped content still contributes nothing, and the blocks
        # around it stay separate.
        ("<p>one</p><script>var x = 'two';</script><p>three</p>", "one three"),
        ("<p>one</p><style>.a { color: red; }</style><p>two</p>", "one two"),
    ],
)
def test_block_boundaries_separate_words(html, expected):
    assert html_to_text(html) == expected


def test_title_stays_separate_from_body_text():
    text, title = extract_text_and_title(
        "<html><head><title>About Us</title></head>"
        "<body><h1>Welcome</h1><p>Our story</p></body></html>"
    )
    assert title == "About Us"
    assert text == "Welcome Our story"
