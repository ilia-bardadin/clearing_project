import hashlib
import html
import re
import unicodedata
from dataclasses import dataclass
from difflib import SequenceMatcher
from urllib.parse import quote, unquote, urlsplit

from .models import Article, Citation

DOI_RE = re.compile(r"10\.\d{4,9}/[^\s<>\"\x00-\x1f]+", re.I)
ARXIV_ID = r"(?:\d{4}\.\d{4,5}|[a-z][a-z0-9.-]*/\d{7})(?:v\d+)?"
NON_ARTICLES = {
    "dataset", "software", "poster", "presentation", "image", "book", "proceedings",
    "proceedings-series", "journal", "journal-volume", "journal-issue", "component",
}
RU = dict(zip(
    "абвгдежзийклмнопрстуфхцчшщъыьэюяё",
    "a b v g d e zh z i i k l m n o p r s t u f kh ts ch sh shch _ y _ e yu ya e".split(),
))
JOURNAL_ALIASES = (
    {"phys med biol", "physics in medicine and biology", "physics in medicine biology"},
    {"proceedings of spie", "proc spie", "proceedings of the spie", "proceedings spie"},
)


def text_key(value):
    text = unicodedata.normalize("NFKD", html.unescape(str(value or ""))).casefold()
    text = "".join(c for c in text if not unicodedata.combining(c))
    return " ".join(re.findall(r"[^\W_]+", text, re.UNICODE))


def transliteration(value):
    return "".join(RU.get(c, c) for c in text_key(value)).replace("_", "")


def name_keys(name):
    normalized = transliteration(name)
    if not normalized:
        return set()
    tokens = normalized.split()
    if "," in name:
        return {transliteration(name.split(",", 1)[0])}
    tokens = [token for token in tokens if token not in {"jr", "sr", "iii", "iv"}]
    if not tokens:
        return set()
    if len(tokens) > 1 and re.search(r"\s[A-ZА-ЯЁ]{1,3}\.?$", name.strip()):
        return {tokens[0]}
    return {tokens[-1]} if len(tokens[-1]) > 1 else {tokens[0]}


def first_page(pages):
    return re.split(r"[-‐‑‒–—−,]", unicodedata.normalize("NFKC", pages or ""), maxsplit=1)[0].strip().casefold()


def part_of(title):
    match = re.search(r"\b(?:part|часть)\s*[-:–]?\s*(viii|vii|iii|ii|iv|vi|ix|v|i|x|\d+|[ab])\b", title or "", re.I)
    if not match:
        return None
    part = match[1].upper()
    return str(dict(I=1, II=2, III=3, IV=4, V=5, VI=6, VII=7, VIII=8, IX=9, X=10).get(part, part))


def special_kind(title, kind=""):
    key = text_key(title)
    prefix = r"^(?:(?:publisher|author|published) )?(correction|corrigendum|erratum|retraction|withdrawal|addendum|supplement(?:ary)?)\b"
    match = re.match(prefix, key)
    if match:
        return match[1]
    if kind == "correction":
        return "correction"
    return None


def clean_doi(value):
    if not value or not isinstance(value, str):
        return None
    value = unicodedata.normalize("NFKC", value.strip())
    value = re.sub(r"^doi\s*:\s*", "", value, flags=re.I)
    if re.match(r"https?://(?:dx\.)?doi\.org/", value, re.I):
        try:
            value = unquote(urlsplit(value).path[1:])
        except ValueError:
            return None
    return value.casefold() if DOI_RE.fullmatch(value) else None


def doi_url(doi):
    return f"https://doi.org/{quote(doi, safe='/():;')}" if doi else None


def extract_dois(raw):
    raw = raw.strip().removeprefix("«").removesuffix("»")
    separator = r"[;,]\s*(?=(?:https?://(?:dx\.)?doi\.org/|doi\s*:\s*)?10\.\d{4,9}(?:/|%2f))"
    direct = clean_doi(raw) if not re.search(separator, raw, re.I) else None
    if direct:
        return {direct: raw}
    results = {}
    prefix = r"(?:https?://(?:dx\.)?doi\.org/|\bdoi\s*:\s*)?"
    pattern = prefix + r"10\.\d{4,9}(?:/|%2f)[^\s<>\"«»“”\x00-\x1f]+"
    for segment in re.split(separator, raw, flags=re.I):
        for match in re.finditer(pattern, segment, flags=re.I):
            value = match[0]
            if match.end() < len(segment):
                value = value.rstrip(".,")
            for left, right in (("(", ")"), ("[", "]"), ("{", "}")):
                while value.endswith(right) and value.count(right) > value.count(left):
                    value = value[:-1]
            if doi := clean_doi(value):
                results[doi] = match[0]
    return results


@dataclass(frozen=True)
class Query:
    raw: str = ""
    citation: Citation | None = None
    doi: str | None = None
    original_doi: str | None = None
    pmid: str | None = None
    pmcid: str | None = None
    arxiv: str | None = None

    @property
    def title(self):
        return self.citation.title if self.citation else None

    @property
    def search_text(self):
        if self.citation:
            c = self.citation
            return " ".join(str(field) for field in (c.title, *c.authors, c.journal, c.year, c.volume,
                                                     c.issue, c.pages, c.article_number, c.issn) if field)
        raw = re.sub(r"^(?:скачай(?:те)?(?: статью)?(?: по doi)?|найди(?:те)?(?: статью)?|download(?: paper)?)[ :]+",
                     "", self.raw, flags=re.I)
        return raw.strip()

    @property
    def identified(self):
        return any((self.doi, self.pmid, self.pmcid, self.arxiv))

    @property
    def cache_key(self):
        data = (self.doi, self.pmid, self.pmcid, self.arxiv,
                self.citation.model_dump_json() if self.citation else text_key(self.search_text) if not self.identified else "")
        return stable_hash(repr(data))

    def exact_key(self):
        if self.citation and any(value for key, value in self.citation.model_dump().items() if key != "doi"):
            return None
        if self.doi and (self.pmid or self.pmcid or self.arxiv):
            return None
        if self.doi:
            return f"doi:{self.doi}"
        if self.pmid:
            return f"pmid:{self.pmid}"
        if self.pmcid:
            return f"pmc:{self.pmcid}"
        if self.arxiv:
            return f"arxiv:{self.arxiv}"
        return None


def parse_query(value):
    if isinstance(value, Citation):
        dois = extract_dois(value.doi) if value.doi else {}
        if value.doi and not dois:
            raise ValueError("Поле doi должно содержать DOI")
        return [Query(citation=value, doi=doi, original_doi=raw) for doi, raw in dois.items()] or [Query(citation=value)]
    dois = extract_dois(value)
    urls = re.findall(r"(?:[a-z][\w+.-]*://|(?:file|data|javascript):)\S+", value, flags=re.I)
    if any(not re.match(r"https?://(?:dx\.)?doi\.org/", url, re.I) or not clean_doi(url) for url in urls):
        raise ValueError("Поддерживаются только DOI URL и библиографические идентификаторы")
    if dois:
        pmids = re.findall(r"\bpmid\s*:?\s*(\d+)\b", value, re.I)
        pmcids = re.findall(r"\bpmcid\s*:?\s*((?:PMC)?\d+)\b|\b(PMC\d+)\b", value, re.I)
        pmcid = None
        if pmcids:
            pmcid = "PMC" + (pmcids[0][0] or pmcids[0][1]).upper().removeprefix("PMC")
        quoted = re.search(r'["«“]([^"»”]+)["»”]', value)
        title = quoted[1] if quoted and not extract_dois(quoted[1]) else None
        citation = Citation(title=title) if title else None
        return [Query(raw=value, citation=citation, doi=doi, original_doi=raw,
                      pmid=pmids[0] if pmids else None, pmcid=pmcid)
                for doi, raw in dois.items()]
    if match := re.fullmatch(r"pmid\s*:?\s*(\d+)", value, flags=re.I):
        return [Query(pmid=match[1])]
    if match := re.fullmatch(r"(?:pmcid\s*:?\s*(?:PMC)?|PMC)(\d+)", value, flags=re.I):
        return [Query(pmcid="PMC" + match[1])]
    if match := re.fullmatch(rf"arxiv\s*:\s*({ARXIV_ID})", value, flags=re.I):
        return [Query(arxiv=match[1].lower())]
    return [Query(raw=value)]


def stable_hash(value):
    return hashlib.sha256(value.encode()).hexdigest()


def article_keys(article):
    arxiv = article.archive_ids.get("arxiv", "")
    if article.kind == "preprint" and re.search(r"v\d+$", arxiv):
        return [f"arxiv:{arxiv}"]
    keys = ([f"doi:{article.doi}"] if article.doi else []) + ([f"pmid:{article.pmid}"] if article.pmid else [])
    if article.pmcid:
        keys.append(f"pmc:{article.pmcid}")
    keys.extend(f"{name}:{identifier}" for name, identifier in sorted(article.archive_ids.items()))
    return keys or ["work:" + stable_hash(repr((text_key(article.title), article.authors, article.year, article.journal)))]


def same_work(a, b):
    arxiv_a, arxiv_b = a.archive_ids.get("arxiv"), b.archive_ids.get("arxiv")
    if arxiv_a and arxiv_b and arxiv_a != arxiv_b and all(re.search(r"v\d+$", key) for key in (arxiv_a, arxiv_b)):
        return False
    for field in ("doi", "pmid", "pmcid"):
        left, right = getattr(a, field), getattr(b, field)
        if left and right and left != right:
            return False
    if set(article_keys(a)) & set(article_keys(b)):
        return True
    if any(name in b.archive_ids and other != b.archive_ids[name] for name, other in a.archive_ids.items()):
        return False
    if "proceedings-article" in {a.kind, b.kind}:
        fields = [(a.event, b.event), (a.volume, b.volume),
                  (first_page(a.article_number or a.pages), first_page(b.article_number or b.pages))]
        if not all(left and right and text_key(left) == text_key(right) for left, right in fields):
            return False
    return bool(a.title and b.title and text_key(a.title) == text_key(b.title) and a.year and a.year == b.year
                and any(name_keys(x) & name_keys(y) for x in a.authors for y in b.authors)
                and a.kind not in NON_ARTICLES and b.kind not in NON_ARTICLES
                and special_kind(a.title, a.kind) == special_kind(b.title, b.kind))


def merge_articles(a, b):
    data = a.model_dump()
    for field in ("title", "doi", "doi_original", "pmid", "pmcid", "year", "journal", "volume",
                  "issue", "pages", "article_number", "kind", "part", "event", "landing_url"):
        data[field] = getattr(a, field) or getattr(b, field)
    data["archive_ids"] = {**b.archive_ids, **a.archive_ids}
    data["authors"] = a.authors or b.authors
    for field, primary in (("alternate_titles", "title"), ("alternate_years", "year"), ("journal_aliases", "journal")):
        values = [*getattr(a, field), getattr(b, primary), *getattr(b, field)]
        data[field] = list(dict.fromkeys(value for value in values if value and value != data[primary]))
    data["author_variants"] = list(dict.fromkeys([*a.author_variants, *b.authors, *b.author_variants]))
    data["issn"] = list(dict.fromkeys([*a.issn, *b.issn]))
    data["retracted"] = a.retracted or b.retracted
    data["relations"] = list(dict.fromkeys((r.kind, r.identifier) for r in [*a.relations, *b.relations]))
    data["relations"] = [{"kind": kind, "identifier": identifier} for kind, identifier in data["relations"]]
    return Article.model_validate(data)


def journal_match(candidate, alias):
    a, b = text_key(candidate), text_key(alias)
    if not a or not b:
        return False
    if a == b or any(a in group and b in group for group in JOURNAL_ALIASES):
        return True
    t1, t2 = sorted((a, b), key=len)
    w1, w2 = t1.split(), [w for w in t2.split() if w not in {"the", "in", "and", "of", "for"}]
    return len(w1) == len(w2) and len(w1) >= 2 and all(y.startswith(x) for x, y in zip(w1, w2))


@dataclass
class Match:
    article: Article
    matched: list[str]
    differing: list[str]
    missing: list[str]
    strong: bool
    rank: float
    title_similarity: float


def compare(query, article):
    c = query.citation
    raw = text_key(query.search_text) if not query.identified and not c else ""
    title = text_key(query.title)
    raw_query = query.search_text if raw else ""
    titles = [key for value in [article.title, *article.alternate_titles] if (key := text_key(value))]
    title_hit = bool(title and title in titles or raw and any(f" {key} " in f" {raw} " for key in titles))
    title_similarity = max((SequenceMatcher(None, title or raw, key).ratio() for key in titles), default=0)
    identifiers = {
        "doi": (query.doi, article.doi), "pmid": (query.pmid, article.pmid), "pmcid": (query.pmcid, article.pmcid),
        "arxiv": (query.arxiv, article.archive_ids.get("arxiv")),
    }
    matched = [field for field, (a, b) in identifiers.items() if a and a == b]
    differing = [field for field, (a, b) in identifiers.items() if a and b and a != b]
    identifier_hit = bool(matched)
    if title_hit:
        matched.append("title")
    if title and titles and not title_hit:
        differing.append("title")
    if article.kind in NON_ARTICLES:
        differing.append("type")
    query_part = part_of(query.title or raw_query)
    if query_part and query_part != article.part:
        differing.append("part")
    requested_kind = special_kind(query.title or raw_query)
    found_kind = special_kind(article.title, article.kind)
    if (requested_kind != found_kind and (query.title or raw_query)
            and not ({requested_kind, found_kind} <= {"correction", "corrigendum", "erratum"})):
        differing.append("type")
    author_keys = set().union(*(name_keys(a) for a in [*article.authors, *article.author_variants]))
    author_hit = (any(name_keys(a) & author_keys for a in c.authors) if c else
                  bool(set(transliteration(raw).split()) & author_keys))
    raw_years = {int(y) for y in re.findall(r"\b(?:18|19|20)\d\d\b", raw)}
    years = {article.year, *article.alternate_years}
    year = c.year if c else None
    year_hit = year in years if year else bool(raw_years & years)
    journals = [j for j in [article.journal, *article.journal_aliases] if j]
    journal_terms = {text_key(j) for j in journals}
    journal_terms.update(alias for group in JOURNAL_ALIASES if group & journal_terms for alias in group)
    issn_hit = bool(c and c.issn and re.sub(r"[^\dxX]", "", c.issn).upper() in
                    {re.sub(r"[^\dxX]", "", i).upper() for i in article.issn})
    journal_hit = issn_hit or (
        any(journal_match(c.journal, j) for j in journals) if c else
        any(f" {j} " in f" {raw} " for j in journal_terms if j)
    )
    volume_hit = (text_key(c.volume) == text_key(article.volume) if c and c.volume else
                  bool(raw and article.volume and article.volume in raw.split()))
    page_values = {first_page(article.pages), first_page(article.article_number)} - {""}
    page_hit = (bool(page_values & {first_page(c.pages), first_page(c.article_number)}) if c else
                bool(page_values & set(raw.split())))
    issue_hit = bool(c and c.issue and text_key(c.issue) == text_key(article.issue))
    evidence = {"author": author_hit, "year": year_hit, "journal": journal_hit, "volume": volume_hit,
                "pages_or_article_number": page_hit, "issue": issue_hit}
    matched.extend(field for field, hit in evidence.items() if hit)
    if c:
        conflicts = {
            "author": c.authors and author_keys and not author_hit,
            "year": year and article.year and not year_hit and abs(year - article.year) > 1,
            "journal": (c.journal and journals or c.issn and article.issn) and not journal_hit,
            "volume": c.volume and article.volume and not volume_hit,
            "issue": c.issue and article.issue and not issue_hit,
            "pages_or_article_number": (c.pages or c.article_number) and page_values and not page_hit,
        }
        differing.extend(field for field, conflict in conflicts.items() if conflict)
        if year and article.year and abs(year - article.year) == 1 and not year_hit and author_hit and (
            title_hit and journal_hit or journal_hit and volume_hit and page_hit
        ):
            year_hit = True
            matched.append("year")
    citation_hit = journal_hit and volume_hit and page_hit
    title_rule = title_hit and article.kind != "proceedings-article"
    strong = not differing and (identifier_hit or author_hit and year_hit and (title_rule or citation_hit))
    missing = [] if strong else [field for field in ("title", "author", "year", "journal", "volume", "pages_or_article_number")
                                if field not in matched and field not in differing]
    rank = len(matched) + 4 * title_hit + 12 * identifier_hit + title_similarity - len(differing)
    return Match(article, matched, differing, missing, bool(strong), rank, title_similarity)
