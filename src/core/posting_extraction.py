"""Extract JobPosting entries from captured JSON-LD without network access."""

import json
from html.parser import HTMLParser


class _Scripts(HTMLParser):
    def __init__(self):
        super().__init__()
        self.active = False
        self.blocks = []

    def handle_starttag(self, tag, attrs):
        if tag == "script":
            self.active = dict(attrs).get("type", "").lower() == "application/ld+json"

    def handle_endtag(self, tag):
        if tag == "script":
            self.active = False

    def handle_data(self, data):
        if self.active:
            self.blocks.append(data)


class _Headings(HTMLParser):
    """Collect <h1>/<title> and readable body text, skipping script/style/noscript/svg/template.

    Skipping these tags prevents CSS and framework payloads (e.g. Nuxt SSR JSON that
    embeds many other postings) from leaking into the description and from
    accidentally satisfying the apply-signal check.
    """

    SKIP_TAGS = {"script", "style", "noscript", "svg", "template"}

    def __init__(self):
        super().__init__()
        self.active = None
        self.skip_depth = 0
        self.values = {"h1": [], "title": []}
        self.text = []

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP_TAGS:
            self.skip_depth += 1
            return
        if tag in self.values:
            self.active = tag

    def handle_endtag(self, tag):
        if tag in self.SKIP_TAGS:
            if self.skip_depth > 0:
                self.skip_depth -= 1
            return
        if tag == self.active:
            self.active = None

    def handle_data(self, data):
        if self.skip_depth > 0:
            return
        self.text.append(data)
        if self.active:
            self.values[self.active].append(data)


def _text_posting(html, evidence_ref):
    parser = _Headings()
    parser.feed(html)
    parser.close()
    title = " ".join(" ".join(parser.values["h1"]).split())
    body = " ".join(" ".join(parser.text).split())
    if not title or title.casefold() in {"job offer", "job details", "careers", "jobs"}:
        return None
    if len(title) > 240 or len(body) < 300:
        return None
    if not any(signal in body.casefold() for signal in (
        "apply now", "how to apply", "application deadline", "submit your application",
        "applications must", "apply for this job", "application procedure",
    )):
        return None
    return dict(
        title=title, description=body, opportunity_type="UNKNOWN",
        posting_status="UNVERIFIED", deadline_at=None, raw_deadline=None,
        canonical_apply_url=None, evidence_ref=f"{evidence_ref}#html-h1",
        extraction_method="html_h1",
    )


def extract_postings(html, evidence_ref, *, allow_text_fallback=True):
    """Return JSON-LD JobPosting items; optionally fall back to a single <h1>-based posting.

    allow_text_fallback=False must be used for listing/search pages: a listing
    page is never one posting, even if its text contains apply phrases.
    """
    parser = _Scripts()
    parser.feed(html)
    parser.close()
    result = []
    for block_index, block in enumerate(parser.blocks):
        try:
            document = json.loads(block)
        except (json.JSONDecodeError, ValueError):
            continue  # malformed JSON-LD block must not abort the whole source
        nodes = document if isinstance(document, list) else [document]
        for node in nodes:
            if not isinstance(node, dict):
                continue
            for index, item in enumerate(node.get("@graph", [node])):
                if not isinstance(item, dict) or item.get("@type") != "JobPosting" or not item.get("title"):
                    continue
                result.append(dict(
                    title=item["title"], description=item.get("description"),
                    opportunity_type="UNKNOWN", posting_status="UNVERIFIED",
                    deadline_at=None, raw_deadline=item.get("validThrough"),
                    canonical_apply_url=None,
                    evidence_ref=f"{evidence_ref}#jsonld-{block_index}-{len(result)}-{index}",
                    extraction_method="jsonld",
                ))
    if not result and allow_text_fallback:
        fallback = _text_posting(html, evidence_ref)
        if fallback:
            result.append(fallback)
    return result
