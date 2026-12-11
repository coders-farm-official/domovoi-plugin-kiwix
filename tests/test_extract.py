"""HTML→text extractor tests against a wiki-shaped article."""

from __future__ import annotations

from domovoi_plugin_kiwix import extract

_ARTICLE = """
<html><head><title>Sourdough</title><style>.x{}</style></head><body>
<h1>Sourdough</h1>
<table class="infobox"><tr><td>Type</td><td>Bread</td></tr></table>
<p>Sourdough is bread made by fermenting dough using wild lactobacilli
and yeast.[1] It does not use commercial yeast. Sourdough has a mildly
sour taste.</p>
<p>It keeps longer than other breads.</p>
<div class="hatnote">For the film, see Sourdough (film).</div>
<h2>History</h2>
<p>Sourdough is one of the oldest forms of grain fermentation.[2]
Evidence suggests it originated in ancient Egypt.</p>
<h2>Baking process</h2>
<p>A starter culture of flour and water captures wild yeast. The
starter must be fed regularly.</p>
<ul><li>Mix flour and water</li><li>Wait for bubbles</li></ul>
<h2>References</h2>
<p>Reference cruft that must not appear.</p>
<div class="navbox"><p>Bread topics navigation</p></div>
</body></html>
"""


def test_sections_structure_and_cruft_removal():
    sections = extract.extract_sections(_ARTICLE)
    titles = [t for t, _ in sections]
    assert titles == ["", "History", "Baking process"]     # References dropped
    lead_text = sections[0][1]
    assert "wild lactobacilli" in lead_text
    assert "[1]" not in lead_text                          # citations stripped
    assert "Type" not in lead_text                         # infobox skipped
    assert "For the film" not in lead_text                 # hatnote skipped
    assert "navigation" not in " ".join(t for _, t in sections)
    assert "Mix flour and water" in sections[2][1]         # list items kept


def test_lead_sentence_budget():
    lead = extract.lead(_ARTICLE, max_sentences=2)
    assert lead.startswith("Sourdough is bread")
    assert "commercial yeast" in lead
    assert "mildly sour" not in lead                       # third sentence cut


def test_lead_char_cap():
    lead = extract.lead(_ARTICLE, max_sentences=3, max_chars=60)
    assert len(lead) <= 61 and lead.endswith("…")


def test_build_context_prefers_matching_sections():
    ctx = extract.build_context(_ARTICLE, "how does the starter culture work")
    # Lead always first; the starter section outranks history.
    assert ctx.index("wild lactobacilli") < ctx.index("starter culture")
    assert ctx.index("starter culture") < ctx.index("ancient Egypt")


def test_build_context_char_cap():
    ctx = extract.build_context(_ARTICLE, "starter", max_chars=200)
    assert len(ctx) <= 220


def test_garbage_html_degrades_quietly():
    assert extract.extract_sections("<p>unclosed") in ([], [("", "unclosed")])
    assert extract.lead("") == ""
    assert extract.build_context("", "q") == ""


def test_modern_skin_classes_on_html_are_not_cruft():
    """Regression (real-ZIM smoke): vector skin classes like
    "vector-toc-not-available" on <html> must not skip the document."""
    html = (
        '<html class="client-nojs vector-toc-not-available '
        'vector-feature-toc-pinned-clientpref-0"><body>'
        "<p>Ray Charles was an American singer and pianist.</p>"
        "</body></html>"
    )
    assert "pianist" in extract.lead(html)


def test_void_tags_in_skipped_regions_do_not_swallow_body():
    """Regression (real-ZIM smoke): <meta>/<link> in <head> (and <img>
    in tables) never close, and must not inflate the skip depth."""
    html = (
        "<html><head><meta charset='utf-8'><link rel='icon' href='x'>"
        "<style>.a{}</style></head><body>"
        "<table class='infobox'><tr><td><img src='x'><br></td></tr></table>"
        "<p>Ray Charles was an American singer.<br/>He played piano.</p>"
        "</body></html>"
    )
    lead = extract.lead(html)
    assert "American singer" in lead
