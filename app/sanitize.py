"""Allowlist HTML sanitizer for anything rendered from note/output text (stdlib only).

python-markdown passes raw HTML straight through, so a note containing
`<img src=x onerror=...>` or `<script>` would run on the public share page.
`clean()` keeps ordinary Markdown output (headings, lists, links, code, tables,
blockquotes, http(s) images) and drops everything else:

- script/style/iframe/object/embed/svg/math/... are removed with their content
- any other unknown tag is removed but its text is kept (escaped)
- only a few attributes survive (href/src/alt/title/align, code language class)
- no on* handlers, no style, no javascript:/data:/vbscript: URLs
- tags are re-balanced so note text cannot close the page's own <article>
"""
from __future__ import annotations

import html
import re
from html.parser import HTMLParser

ALLOWED_TAGS = {
    "p", "br", "hr", "h1", "h2", "h3", "h4", "h5", "h6", "strong", "b", "em", "i", "u", "s",
    "del", "ins", "mark", "small", "sub", "sup", "code", "pre", "kbd", "blockquote", "ul", "ol",
    "li", "dl", "dt", "dd", "a", "img", "table", "thead", "tbody", "tfoot", "tr", "th", "td",
    "caption", "abbr",
}
VOID_TAGS = {"br", "hr", "img"}
# Dropped together with everything inside them.
DROP_CONTENT_TAGS = {
    "script", "style", "iframe", "object", "applet", "svg", "math",
    "template", "noscript", "noembed", "noframes", "textarea", "select", "title", "xmp",
    "plaintext", "head", "frameset",
}
# Dangerous void elements: no content to skip, just never emitted.
DROP_VOID_TAGS = {"embed", "frame", "link", "meta", "base", "param", "source", "track", "input",
                  "keygen", "area", "wbr", "col"}
ALLOWED_ATTRS = {
    "a": {"href", "title"},
    "img": {"src", "alt", "title", "width", "height"},
    "th": {"align", "style"},
    "td": {"align", "style"},
    "abbr": {"title"},
    "code": {"class"},
    "ol": {"start"},
}
_CLASS_OK = re.compile(r"^(language-[A-Za-z0-9_+#.-]{1,40})$")
_ALIGN_OK = {"left", "right", "center"}
_CTRL = re.compile(r"[\x00-\x20\x7f-\x9f]+")


def safe_url(value: str, *, for_img: bool = False) -> str | None:
    """Return the URL if it is safe to put in href/src, else None."""
    v = (value or "").strip()
    if not v:
        return None
    probe = _CTRL.sub("", v).lower()  # browsers ignore tabs/newlines inside a scheme
    m = re.match(r"^([a-z][a-z0-9+.-]*):", probe)
    if for_img:
        return v if m and m.group(1) in ("http", "https") else None
    if m:
        return v if m.group(1) in ("http", "https", "mailto") else None
    # relative link, anchor or path: fine, as long as nothing smuggles a scheme
    return None if ":" in probe.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0] else v


class _Cleaner(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.stack: list[str] = []      # open allowed tags we emitted
        self.skip: list[str] = []       # open drop-content tags

    # -- tags
    def handle_starttag(self, tag, attrs):
        self._start(tag, attrs, selfclose=False)

    def handle_startendtag(self, tag, attrs):
        self._start(tag, attrs, selfclose=True)

    def _start(self, tag, attrs, selfclose):
        tag = tag.lower()
        if tag in DROP_VOID_TAGS:
            return
        if self.skip:
            if tag in DROP_CONTENT_TAGS and not selfclose:
                self.skip.append(tag)
            return
        if tag in DROP_CONTENT_TAGS:
            if not selfclose:
                self.skip.append(tag)
            return
        if tag not in ALLOWED_TAGS:
            return
        kept = []
        allowed = ALLOWED_ATTRS.get(tag, set())
        for name, value in attrs:
            name = (name or "").lower()
            if name not in allowed or value is None:
                continue
            if name == "href":
                value = safe_url(value)
            elif name == "src":
                value = safe_url(value, for_img=True)
            elif name == "class":
                value = value if _CLASS_OK.match(value.strip()) else None
            elif name == "align":
                value = value.lower() if value.lower() in _ALIGN_OK else None
            elif name == "style":  # only python-markdown's table alignment survives, as align=
                m = re.fullmatch(r"\s*text-align:\s*(left|right|center);?\s*", value.lower())
                if m:
                    kept.append(("align", m.group(1)))
                continue
            elif name in ("width", "height", "start"):
                value = value if value.isdigit() and len(value) < 6 else None
            if value is None:
                continue
            kept.append((name, value))
        if tag == "img" and not any(n == "src" for n, _ in kept):
            return  # an image with no safe source is just an attack surface
        if tag == "a":
            kept.append(("rel", "noopener noreferrer nofollow"))
            if any(n == "href" and not v.startswith("#") for n, v in kept):
                kept.append(("target", "_blank"))
        attr_s = "".join(f' {n}="{html.escape(v, quote=True)}"' for n, v in kept)
        self.out.append(f"<{tag}{attr_s}>")
        if tag not in VOID_TAGS:
            self.stack.append(tag)

    def handle_endtag(self, tag):
        tag = tag.lower()
        if self.skip:
            if tag == self.skip[-1]:
                self.skip.pop()
            return
        if tag not in self.stack:
            return
        while self.stack:
            t = self.stack.pop()
            self.out.append(f"</{t}>")
            if t == tag:
                break

    # -- text
    def handle_data(self, data):
        if not self.skip:
            self.out.append(html.escape(data, quote=False))

    def handle_comment(self, data):
        pass

    def handle_decl(self, decl):
        pass

    def handle_pi(self, data):
        pass

    def unknown_decl(self, data):
        pass

    def result(self) -> str:
        self.close()
        while self.stack:
            self.out.append(f"</{self.stack.pop()}>")
        return "".join(self.out)


def clean(fragment: str) -> str:
    """Sanitize an HTML fragment against the allowlist."""
    c = _Cleaner()
    c.feed(fragment or "")
    return c.result()


def markdown_to_safe_html(text: str) -> str:
    """Markdown -> HTML -> allowlist-sanitized HTML."""
    import markdown as md
    return clean(md.markdown(text or "", extensions=["fenced_code", "tables"]))
