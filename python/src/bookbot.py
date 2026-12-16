# -*- coding: utf-8 -*-
#
# Core book-linking logic, ported from awk/cli.awk. Deliberately free of Flask
# and config dependencies so it can be unit-tested in isolation.
#
# A "page record" here is the dict returned by db.get_page:
#   {id, page, count, ref_count, sim_count, book_count, citations: [...]}
# where each citation is {oldcite, newcite, iaid, meta}.

import re
from difflib import SequenceMatcher

from markupsafe import escape

# Matches the archive.org "/details/<id>/page/<n>" URL inside a newcite.
# The URL terminates at a citation-template/wikitext boundary -- a pipe, brace,
# bracket, angle bracket, quote, or whitespace -- NOT just a space (the awk
# original used [^ ], which bled past `|journal=...|date=August` up to the first
# real space). The page segment may contain slashes (e.g. /page/584/mode/2up).
_IA_PAGE_URL = re.compile(
    r'https://archive\.org/details/[^/\s|]+/page/[^\s|}\]<>"]+')


def archive_url(citation):
    """The archive.org URL to highlight for a citation (ported from makepreview).

    Prefer the explicit /details/<id>/page/<n> URL found in the newcite; fall
    back to a bare /details/<iaid> URL built from the iaid field.
    """
    m = _IA_PAGE_URL.search(citation.get("newcite", ""))
    if m:
        return m.group(0)
    return "https://archive.org/details/" + citation.get("iaid", "")


# A real archive.org item URL: /details/<id> with a non-empty id (not the bare
# prefix). Used to tell a genuine match from a stale/dead candidate.
_IA_DETAILS = re.compile(r"archive\.org/details/[^\s/|}\]]")


def is_viable(citation):
    """True if the candidate actually adds an archive.org link: the new cite
    must differ from the old AND contain a real /details/<id> URL.

    Guards against stale candidates whose `newcite` equals `oldcite` (the
    matched item no longer resolves, for whatever reason) -- those would
    otherwise render a preview whose 'before' and 'after' are identical with no
    link, instead of being recognized as 'no match available'."""
    old = citation.get("oldcite", "")
    new = citation.get("newcite", "")
    return bool(new) and new != old and bool(_IA_DETAILS.search(new))


def colorcite(cite, iaurl):
    """Wrap the archive.org URL(s) in the new cite with red <mark> highlight.

    Faithful port of awk colorcite(). gsubs in awk is a literal (non-regex)
    string replace, so we use str.replace here. When the highlighted URL is a
    /page/ URL, both the bare /details/<id> URL (e.g. in |url=) and the
    /page/<n> URL get highlighted; the __HIDE__ sentinel keeps the bare-URL
    replacement from corrupting the /page/ URL's prefix.

    The cite is wiki text, shown as text: it is HTML-escaped first (entities
    like &nbsp;, comments and tags must show literally, and must not render),
    then the escaped URL is highlighted.
    """
    mark = ('<mark class="red"><a href="%s" target="_blank" '
            'rel="noopener noreferrer">%s</a></mark>')
    cite = str(escape(cite))
    iaurl = str(escape(iaurl))
    if "/page/" in iaurl:
        cite = cite.replace(iaurl, "__HIDE__")
        plain = re.sub(r"/page/.*$", "", iaurl)
        cite = cite.replace(plain, mark % (plain, plain))
        cite = cite.replace("__HIDE__", mark % (iaurl, iaurl))
    else:
        cite = cite.replace(iaurl, "__HIDE__")
        cite = cite.replace("__HIDE__", mark % (iaurl, iaurl))
    return cite


def preview_rows(record, wikitext, showexpired=False):
    """Build the rows for the preview/analysis table (ported from makepreview).

    Returns (rows, numofcites, available) where rows is a list of
    {"i": int, "oldcite": str, "newcite_html": str}. `i` is the citation's
    position in record["citations"] (stable id used by the inline UI's
    Add/Skip selection, so /apply can act on just the chosen citations).
    Citations whose oldcite is no longer present in the article are "expired":
    skipped (default) or shown with a red note (showexpired=True), matching the
    awk G["showexpired"] toggle.
    """
    citations = record.get("citations", [])
    numofcites = len(citations)
    rows = []
    unavailable = 0     # expired (oldcite gone) OR non-viable (adds no link)
    for idx, c in enumerate(citations):
        oldcite = c.get("oldcite", "")
        newcite = c.get("newcite", "")
        iaurl = archive_url(c)

        present = oldcite in wikitext
        if showexpired:
            if not present:
                rows.append({
                    "i": idx,
                    "oldcite": oldcite,
                    "newcite_html": '<mark class="red">Old cite no longer '
                                    'visible in article. Deleted? Modified?'
                                    '</mark>',
                })
                unavailable += 1
                continue
        else:
            if not present:
                unavailable += 1
                continue

        # Present, but the candidate no longer adds an archive.org link (its
        # 'after' == 'before'): a dead match -> drop it so the preview shows
        # only working citations.
        if not is_viable(c):
            unavailable += 1
            continue

        rows.append({
            "i": idx,
            "oldcite": oldcite,
            "newcite": newcite,
            "newcite_html": colorcite(newcite, iaurl),
        })

    available = numofcites - unavailable
    return rows, numofcites, available


def count_present(record, wikitext):
    """How many citations' oldcite still appears in the article.

    Ported from getpagecount: counts citations present (not occurrences).
    """
    return sum(1 for c in record.get("citations", [])
               if c.get("oldcite", "") and c.get("oldcite", "") in wikitext)


def _template_name(cite):
    """'{{ cite_Book |...' -> 'cite book' (MediaWiki ignores the case of the
    first letter and treats _ as a space)."""
    m = re.match(r"\{\{\s*([^|}]+)", cite)
    return re.sub(r"[\s_]+", " ", m.group(1)).strip().lower() if m else ""


def check_edit(oldcite, newcite, edited):
    """Sanity check a user's edit of a proposed citation (the inline preview's
    Edit). Returns None if it may be saved, else the reason it may not.

    Structural checks only - it catches a broken or runaway edit (stray
    keystrokes that unbalance the markup, a pasted paragraph, a removed link),
    not a wrong value typed into a parameter; the editor still owns the edit."""
    if not edited.strip():
        return "the citation is empty"
    if re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", edited):
        return "it contains control characters"
    if not (edited.startswith("{{") and edited.endswith("}}")):
        return "it must start with {{ and end with }}"
    if _template_name(edited) != _template_name(oldcite):
        return "the template must stay {{%s}}" % _template_name(oldcite)
    # Compared with the proposed citation rather than absolutely: a few real
    # citations already carry a stray bracket, and the edit must not make the
    # markup worse, not repair it.
    for a, b in (("{{", "}}"), ("[[", "]]"), ("[", "]")):
        if edited.count(a) - edited.count(b) != newcite.count(a) - newcite.count(b):
            return "its %s %s brackets don't match up" % (a, b)
    for pat, what in ((r"<\s*/?\s*ref\b", "a <ref> tag"), (r"\n\s*\n", "a blank line")):
        if re.search(pat, edited, re.I) and not re.search(pat, newcite, re.I):
            return "it adds %s" % what
    if not _IA_DETAILS.search(edited):
        return "the archive.org link was removed (use Skip instead)"
    if len(edited) > 2 * len(newcite) + 200:
        return "it is much longer than the proposed citation"
    if SequenceMatcher(None, newcite, edited, autojunk=False).ratio() < 0.6:
        return "it differs too much from the proposed citation"
    return None


def apply_edits(record, wikitext):
    """Replace each present oldcite with its newcite in the article wiki text.

    Ported from makepagehtml. Returns (new_wikitext, count) where count is the
    number of citations that were present and replaced. Replaces all
    occurrences of each oldcite (awk gsubs replaces all).
    """
    count = 0
    for c in record.get("citations", []):
        oldcite = c.get("oldcite", "")
        newcite = c.get("newcite", "")
        if oldcite and oldcite in wikitext:
            wikitext = wikitext.replace(oldcite, newcite)
            count += 1
    return wikitext, count
