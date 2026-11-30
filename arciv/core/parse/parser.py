"""HTML to Markdown conversion using trafilatura."""

import re
import warnings
from dataclasses import dataclass

# trafilatura 2.4 probes urllib3's SOCKS support at import time, which emits a
# DependencyWarning on stderr when PySocks is missing. Arciv never downloads
# through trafilatura, so the SOCKS proxy path is irrelevant here.
with warnings.catch_warnings():
    warnings.filterwarnings("ignore", message="SOCKS support in urllib3")
    from trafilatura import extract

from .clean_markdown import clean_markdown
from .html_fixes import PRUNE_XPATHS, fix_html

WORD_RE = re.compile(r"\b\w+\b")

# Fallback regex for extracting <title> when trafilatura doesn't find it
TITLE_TAG_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.DOTALL | re.IGNORECASE)


@dataclass
class ConversionResult:
    """Result of HTML-to-markdown conversion.

    Attributes:
        md_content: Extracted markdown content (code blocks stripped).
        word_count: Number of words in the stored markdown content.
        title: HTML page title, if extractable.
        author: Page author, if extractable.
    """

    md_content: str
    word_count: int
    title: str | None = None
    author: str | None = None


def count_words(text: str) -> int:
    """Count the number of words in text using regex.

    Args:
        text: The text to count words in.

    Returns:
        The number of words found.
    """
    words = WORD_RE.findall(text)
    return len(words)


def html_to_markdown(html_content: str, strip_code: bool = True) -> str | None:
    """Convert HTML content to Markdown using trafilatura.

    Tables are kept, links are dropped, and duplicate content is removed, with
    extraction tuned for precision over recall.

    Args:
        html_content: Raw HTML string to convert.
        strip_code: If true, removes <pre> and <code> elements before extraction.

    Returns:
        Extracted Markdown content, or None if extraction failed.
    """
    # Site-specific cleanup: broken markup and extraction-hostile chrome
    # (see html_fixes.py for the rules and why each exists)
    html_content = fix_html(html_content)

    prune_xpath = [*PRUNE_XPATHS]
    if strip_code:
        # Remove <pre> and <code> blocks to avoid extraction artifacts
        prune_xpath += ["//pre", "//code"]

    return extract(
        html_content,
        output_format="markdown",
        include_tables=True,
        include_links=False,
        deduplicate=True,
        favor_precision=True,
        prune_xpath=prune_xpath,
    )


def extract_metadata(html_content: str) -> tuple[str | None, str | None]:
    """Extract the page title from the HTML ``<title>`` tag.

    Title is read straight from the ``<title>`` tag. Author is not extracted
    (always None): trafilatura only fills in author when explicitly asked to
    parse metadata (``with_metadata=True``), which costs a second full-document
    parse the archive doesn't otherwise need, so we skip it rather than pay for
    a field we don't store.

    Args:
        html_content: Raw HTML string.

    Returns:
        Tuple of (title, author). Title is None if no ``<title>`` tag is
        present; author is always None.
    """
    return _title_from_tag(html_content), None


def _title_from_tag(html_content: str) -> str | None:
    """Extract title from the HTML <title> tag as a fallback.

    Args:
        html_content: Raw HTML string.

    Returns:
        The title text, or None if no <title> tag found.
    """
    match = TITLE_TAG_RE.search(html_content)
    if match:
        title = match.group(1).strip()
        return title if title else None
    return None


def parse_html(html_content: str) -> ConversionResult | None:
    """Convert HTML to cleaned markdown and extract metadata.

    This is the main entry point for parsing scraped HTML into structured
    markdown content with metadata.

    Args:
        html_content: Raw HTML string.

    Returns:
        Conversion result with markdown content, word count, and metadata.
        None if extraction failed entirely.
    """
    md_content = html_to_markdown(html_content)
    if md_content is None:
        return None

    md_content = clean_markdown(md_content)
    title, author = extract_metadata(html_content)
    return ConversionResult(
        md_content=md_content,
        word_count=count_words(md_content),
        title=title,
        author=author,
    )


def code_inclusive_word_count(html_content: str) -> int:
    """Word count of a code-inclusive extraction of the HTML.

    The stored markdown strips ``<pre>``/``<code>`` blocks, so code-heavy
    pages (e.g. GitHub READMEs) with real prose can fall below the length
    gate on ``word_count`` alone. The gate calls this second, code-inclusive
    extraction only when that happens; it is a full extra trafilatura pass,
    so it is not computed as part of every :func:`parse_html`.
    """
    full_md = html_to_markdown(html_content, strip_code=False)
    return count_words(full_md) if full_md else 0
