import html
import io
import logging
import re
from dataclasses import dataclass
from urllib.parse import unquote, urlsplit

from bs4 import BeautifulSoup, Comment, NavigableString, Tag
from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException
from pypdf import PdfReader, apply_configuration

from .identity import clean_doi, extract_dois, part_of, special_kind, text_key
from .models import Version
from .network import FRONTIERS, RouteError
from .providers import license_url, version

SUPPLEMENT = (
    r"(?:supp(?:lement(?:ary|al)?)?(?:[ _.-]?(?:info(?:rmation)?|materials?|fig(?:ure)?|data|\d+))?"
    r"|supporting[ _.-]?(?:info(?:rmation)?|materials?)|appendix(?:[ _.-]?[a-z0-9])?)"
)
HTML_TAGS = {
    "article", "section", "div", "p", "h1", "h2", "h3", "h4", "h5", "h6", "ol", "ul",
    "li", "dt", "dd", "dl", "table", "thead", "tbody", "tfoot", "tr", "th", "td", "caption",
    "figure", "figcaption", "blockquote", "pre", "code", "em", "strong", "b", "i", "u", "small",
    "sub", "sup", "br", "hr", "span",
}
DISCARD = {"script", "style", "iframe", "object", "embed", "form", "nav", "footer", "aside",
           "noscript", "template", "svg", "math", "canvas", "video", "audio", "head", "button"}
JATS_PUBLISHED_TYPES = {"research-article", "review-article", "brief-report", "case-report",
                        "methods-article", "article-commentary", "other", "editorial", "letter",
                        "correction", "retraction", "rapid-communication", "discussion", "data-paper"}
logging.getLogger("pypdf").setLevel(logging.CRITICAL)


@dataclass(frozen=True)
class Validated:
    content: bytes
    version: Version
    evidence: list[str]
    license_url: str | None = None


def validate(body, offer, final_url):
    filename = unquote(urlsplit(final_url).path).rsplit("/", 1)[-1]
    if re.search(rf"(?:^|[_. -])(?:{SUPPLEMENT}|mmc\d+|s0\d{{2}})(?:[_. -]|$)", filename, re.I):
        raise RouteError("validation_failed", "supplementary_file")
    if offer.format == "pdf":
        return validate_pdf(body, offer)
    if offer.format == "jats_xml":
        return validate_jats(body, offer)
    return validate_html(body, offer, urlsplit(final_url).hostname)


def check_identity(offer, own_dois=(), title=None, pmids=(), pmcids=()):
    article = offer.article
    ids = {doi for value in own_dois if (doi := clean_doi(value))}
    expected = {value for value in (article.doi, offer.related_doi) if value}
    evidence = []
    if ids and expected:
        if not ids <= expected:
            raise RouteError("validation_failed", "doi_conflict")
        evidence.append("DOI в метаданных основного файла совпадает")
    for label, values, wanted in (("PMID", pmids, article.pmid), ("PMCID", pmcids, article.pmcid)):
        if values and wanted:
            normal = lambda value: value.upper().removeprefix("PMC").split(".", 1)[0]
            if {normal(v) for v in values} != {normal(wanted)}:
                raise RouteError("validation_failed", f"{label.lower()}_conflict")
            evidence.append(f"{label} в метаданных основного файла совпадает")
    if title:
        key = text_key(title)
        titles = [text_key(value) for value in [article.title, *article.alternate_titles] if value]
        if special_kind(title) != special_kind(article.title) and special_kind(title):
            raise RouteError("validation_failed", "article_type_conflict")
        if part_of(title) and article.part and part_of(title) != article.part:
            raise RouteError("validation_failed", "article_part_conflict")
        is_title = key in titles or any(len(t) > 16 and re.search(rf"\b{re.escape(t)}\b", key) for t in titles)
        if is_title:
            evidence.append("Заголовок основного файла совпадает")
        elif titles:
            raise RouteError("validation_failed", "title_conflict")
    if offer.trusted_main:
        evidence.append("Официальная запись указывает на этот основной файл")
    if not evidence:
        raise RouteError("validation_failed", "unconfirmed_identity")
    return evidence


@apply_configuration(jbig2dec_binary=None)
def validate_pdf(body, offer):
    if not body.startswith(b"%PDF-"):
        raise RouteError("validation_failed", "not_pdf")
    try:
        reader = PdfReader(io.BytesIO(body), strict=False)
        if reader.is_encrypted or not 0 < len(reader.pages) <= 20000:
            raise ValueError("No readable pages")
        meta = reader.metadata or {}
        first_page = reader.pages[0]
        xmp = reader.xmp_metadata
        text = first_page.extract_text()[:30000] or ""
        title = str(meta.get("/Title") or "").strip()
        if xmp and not title:
            title = xmp.dc_title.get("x-default", "")
        if not title or re.search(r"^(?:untitled|microsoft word|latex|document|adobe|\w+\.(?:pdf|tex|docx?))\b", title, re.I):
            title = None
        fields = [meta.get(key) for key in ("/DOI", "/doi", "/prism:doi", "/citation_doi")]
        if xmp:
            fields.append(xmp.dc_identifier)
        ids = {doi for value in fields if (doi := clean_doi(value))}
    except Exception:
        raise RouteError("validation_failed", "unreadable_pdf") from None
    cover = re.split(r"(?im)^\s*(?:\d+(?:[.)]| +)\s*)?(?:abstract|references|bibliography|introduction)\b",
                     text, maxsplit=1)[0]
    if any(re.match(rf"\s*{SUPPLEMENT}\b", line, re.I) for line in cover.splitlines()[:8]) or (
        title and re.search(rf"(?:^\s*{SUPPLEMENT}\b|\b{SUPPLEMENT}\s*$)", title, re.I)
    ):
        raise RouteError("validation_failed", "supplementary_file")
    # PDFs often put a tool-generated filename in /Title. A matching title on the cover is stronger.
    cover_key = text_key(cover[:12000])
    if offer.article.title:
        for work_title in [offer.article.title, *offer.article.alternate_titles]:
            match = text_key(work_title)
            if len(match) >= 12 and f" {match} " in f" {cover_key} ":
                title = work_title
                break
    if title and not text_key(title):
        title = None
    for line in cover.splitlines():
        if re.match(r"\s*(?:doi\s*:|https?://(?:dx\.)?doi\.org/)", line, re.I):
            ids.update(extract_dois(line))
    document_version = version(meta.get("/ArticleVersion") or meta.get("/Version") or meta.get("/prism:versionIdentifier"))
    if document_version == "unknown":
        if re.search(r"(?im)^\s*(?:author['’]s? )?(?:accepted manuscript|author accepted manuscript)\s*$", cover):
            document_version = "accepted"
        elif re.search(r"(?im)^\s*(?:this is (?:a |the )?)?(?:preprint|submitted manuscript)\s*$", cover):
            document_version = "preprint"
        elif re.search(r"(?im)^\s*(?:this is the )?(?:version of record|published version)\s*$", cover):
            document_version = "published"
    return Validated(body, verify_version(offer, document_version), check_identity(offer, ids, title))


def validate_jats(body, offer):
    try:
        root = ElementTree.fromstring(body)
    except (ElementTree.ParseError, DefusedXmlException, ValueError):
        raise RouteError("validation_failed", "not_jats") from None
    if root.tag.rsplit("}", 1)[-1] != "article":
        raise RouteError("validation_failed", "not_jats_article")
    meta = root.find("./{*}front/{*}article-meta")
    main = root.find("./{*}body")
    if meta is None or main is None or not has_jats_body(main):
        raise RouteError("validation_failed", "missing_article_body")
    title = meta.find("./{*}title-group/{*}article-title")
    title = "".join(title.itertext()).strip() if title is not None else None
    ids = [(node.get("pub-id-type", "").lower(), "".join(node.itertext()).strip())
           for node in meta.findall("./{*}article-id")]
    if root.get("article-type") in {"supplement", "supplementary-material"}:
        raise RouteError("validation_failed", "supplementary_file")
    evidence = check_identity(offer, [v for k, v in ids if k == "doi"], title,
                              [v for k, v in ids if k in {"pmid", "pubmed"}],
                              [v for k, v in ids if k in {"pmc", "pmcid"}])
    document_version = version(meta.findtext("./{*}article-version") or root.get("specific-use"))
    if root.get("article-type") == "preprint":
        document_version = "preprint"
    elif any(k in {"manuscript", "manuscript-id"} for k, _ in ids):
        document_version = "accepted"
    elif document_version == "unknown" and offer.unknown_version_in_file and (
        root.get("article-type") in JATS_PUBLISHED_TYPES and root.find("./{*}front/{*}journal-meta") is not None
        and (meta.find("./{*}pub-date") is not None or meta.find("./{*}volume") is not None)
    ):
        document_version = "published"
    lic = meta.find("./{*}permissions/{*}license")
    uri = (lic.get("{http://www.w3.org/1999/xlink}href") or lic.get("href")) if lic is not None else None
    return Validated(body, verify_version(offer, document_version), evidence, license_url(uri))


def has_jats_body(main):
    stack = [main]
    while stack:
        node = stack.pop()
        tag = node.tag.rsplit("}", 1)[-1]
        if tag in {"abstract", "ref-list", "supplementary-material"} or node.get("sec-type") in {"abstract", "references"}:
            continue
        if tag in {"p", "table-wrap", "disp-formula"} and "".join(node.itertext()).strip():
            return True
        stack.extend(node)
    return False


def verify_version(offer, found):
    if found == "unknown":
        return offer.version
    if offer.version not in {"unknown", found}:
        raise RouteError("validation_failed", "version_conflict")
    return found


def validate_html(body, offer, host):
    soup = BeautifulSoup(body, "html.parser")
    doi = soup.find("meta", attrs={"name": re.compile(r"^citation_doi$", re.I)})
    meta_title = soup.find("meta", attrs={"name": re.compile(r"^citation_title$", re.I)})
    selectors = ("#artText", "[itemprop=articleBody]", "article", "[role=main]")
    if host == FRONTIERS:
        selectors = (".ArticleContent", *selectors)
    main = next((node for selector in selectors
                 if (node := soup.select_one(selector)) is not None), None)
    if main is None:
        raise RouteError("validation_failed", "missing_article_body")
    for node in main.select("script,style,iframe,object,embed,form,nav,footer,aside,noscript,template,"
                            "svg,canvas,video,audio,button,.abstract,#abstract,.references,#references,.Summary,.References"):
        node.decompose()
    paragraphs = [p.get_text(" ", strip=True) for p in main.select("p")]
    if not paragraphs or sum(map(len, paragraphs)) < 80 or not main.select_one("section,h2,h3"):
        raise RouteError("validation_failed", "missing_article_body")
    headline = main.find("h1") or soup.find("h1")
    title = (meta_title.get("content") if meta_title else None) or (headline.get_text(" ", strip=True) if headline else None)
    evidence = check_identity(offer, [doi.get("content")] if doi else [], title)
    output = ['<!doctype html><html><head><meta charset="utf-8"><title>',
              html.escape(title or offer.article.title), "</title></head><body>"]
    render_static(main, output)
    output.append("</body></html>\n")
    lic = soup.find("link", rel="license")
    return Validated("".join(output).encode(), offer.version, evidence, license_url(lic.get("href") if lic else None))


def render_static(root, output):
    stack = [(root, False)]
    while stack:
        node, closing = stack.pop()
        if isinstance(node, Comment):
            continue
        if isinstance(node, NavigableString):
            output.append(html.escape(str(node)))
        elif isinstance(node, Tag) and node.name not in DISCARD:
            tag = node.name
            if closing:
                output.append(f"</{tag}>")
                continue
            if tag in HTML_TAGS:
                output.append(f"<{tag}>")
                if tag not in {"br", "hr"}:
                    stack.append((node, True))
            stack.extend((child, False) for child in reversed(node.contents))
