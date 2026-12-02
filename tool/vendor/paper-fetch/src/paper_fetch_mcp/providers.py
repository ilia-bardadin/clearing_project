import re
from dataclasses import dataclass, field
from urllib.parse import quote, urlsplit

from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException

from .config import Settings
from .identity import ARXIV_ID, NON_ARTICLES, Query, clean_doi, compare, doi_url, name_keys, part_of, same_work, special_kind
from .models import Alternative, Article, Format, Relation, Role, SourceInfo, Version
from .network import HAL_ID, PMC_BUCKET, Network, RetryBudget, RouteError, public_url

EUROPE = "https://www.ebi.ac.uk/europepmc/webservices/rest"
CLOUD = f"https://{PMC_BUCKET}"
CROSSREF = "https://api.crossref.org/works"
CONVERTER = "https://pmc.ncbi.nlm.nih.gov/tools/idconv/api/v1/articles/"
HAL = "https://api.archives-ouvertes.fr/search/"
ZENODO = "https://zenodo.org/api/records"


@dataclass(frozen=True)
class Offer:
    url: str
    format: Format
    version: Version
    article: Article
    landing_url: str | None = None
    license_url: str | None = None
    trusted_main: bool = False
    related_doi: str | None = None
    unknown_version_in_file: bool = False


@dataclass
class Step:
    records: list[Article] = field(default_factory=list)
    offers: list[Offer] = field(default_factory=list)
    alternatives: list[Alternative] = field(default_factory=list)
    issues: list[RouteError] = field(default_factory=list)
    skipped: str | None = None


@dataclass(frozen=True)
class Context:
    query: Query
    article: Article | None
    settings: Settings
    network: Network
    deadline: float
    fetch: bool
    retries: RetryBudget = field(default_factory=RetryBudget)

    @property
    def doi(self):
        return (self.article.doi if self.article else None) or self.query.doi

    @property
    def pmid(self):
        return (self.article.pmid if self.article else None) or self.query.pmid

    @property
    def pmcid(self):
        return (self.article.pmcid if self.article else None) or self.query.pmcid

    @property
    def text(self):
        return (self.article.title if self.article else None) or ("" if self.query.identified else self.query.search_text)

    async def get(self, url, **kwargs):
        return await self.network.get(url, deadline=self.deadline, retries=self.retries, **kwargs)

    async def json(self, url, **kwargs):
        return await self.network.read_json(url, deadline=self.deadline, retries=self.retries, **kwargs)


class Source:
    name: str
    role: Role
    free_access: str
    checked_at = "2026-12-01"
    needs_email = False

    def info(self, position, settings):
        state = ("disabled" if self.name in settings.disabled else
                 "needs_config" if self.needs_email and not settings.email else "enabled")
        return SourceInfo(position=position, name=self.name, role=self.role, state=state,
                          free_access=self.free_access, checked_at=self.checked_at)

    async def search(self, ctx: Context) -> Step:
        raise NotImplementedError


def first(value):
    return value[0] if isinstance(value, list) and value else value if isinstance(value, str) else None


def scalar(value):
    return str(value) if isinstance(value, (str, int)) and not isinstance(value, bool) else None


def year_of(value):
    match = re.match(r"(\d{4})", str(value or ""))
    return int(match[1]) if match else None


def yes(value):
    return str(value).lower() in {"yes", "y", "true", "1"}


def pmc_id(value):
    if not isinstance(value, str):
        return None
    match = re.fullmatch(r"(?:PMC)?(\d+)(?:\.\d+)?", value, re.I)
    return "PMC" + match[1] if match else None


def pmc_landing(pmcid):
    return f"https://pmc.ncbi.nlm.nih.gov/articles/{pmcid}/" if pmcid else None


def doi_fields(raw):
    return {"doi": clean_doi(raw), "doi_original": raw if clean_doi(raw) else None}


def license_url(value):
    uri = public_url(value)
    if uri:
        return uri
    candidate = str(value or "").strip().lower().replace(" ", "-")
    if candidate in {"cc0", "cc0-1.0"}:
        return "https://creativecommons.org/publicdomain/zero/1.0/"
    if re.fullmatch(r"cc-by(?:-nc)?(?:-nd|-sa)?", candidate):
        # A short license code does not establish a specific license version.
        return None
    if match := re.fullmatch(r"cc-(by(?:-nc)?(?:-nd|-sa)?)-(\d\.\d)", candidate):
        return f"https://creativecommons.org/licenses/{match[1]}/{match[2]}/"
    return None


def version(value):
    key = re.sub(r"[^a-z]", "", str(value or "").lower())
    return {
        "publishedversion": "published", "published": "published", "vor": "published",
        "versionofrecord": "published", "acceptedversion": "accepted", "accepted": "accepted",
        "aam": "accepted", "authormanuscript": "accepted", "acceptedmanuscript": "accepted",
        "submittedversion": "preprint", "submitted": "preprint", "preprint": "preprint",
    }.get(key, "unknown")


def words(value, *, solr=False):
    text = str(value or "")
    if solr:
        text = re.sub(r'([+\-!(){}\[\]^"~*?:\\/|&])', r'\\\1', text)
    else:
        text = text.replace("\\", " ").replace('"', " ")
    return f'"{text}"'


def xml_tree(body):
    try:
        return ElementTree.fromstring(body)
    except (ElementTree.ParseError, DefusedXmlException, ValueError):
        raise RouteError("invalid_response", "expected_xml", temporary=True) from None


class Crossref(Source):
    name = "crossref"
    role = "metadata"
    free_access = "Публичный REST API. Контактный email желателен."

    async def search(self, ctx):
        if not ctx.doi and ctx.query.identified:
            return Step(skipped="unsupported_identifier")
        if not ctx.doi and not ctx.text:
            return Step(skipped="missing_bibliography")
        params = {"mailto": ctx.settings.email} if ctx.settings.email else {}
        entries = []
        if ctx.doi:
            try:
                url = f"{CROSSREF}/{quote(ctx.doi, safe='/')}"
                entries = [(await ctx.json(url, params=params)).get("message", {})]
            except RouteError as exc:
                if exc.outcome != "not_found":
                    raise
        step = Step(records=self.records(entries))
        if not ctx.doi or (ctx.query.title and (not step.records or
                                               "title" in compare(ctx.query, step.records[0]).differing)):
            try:
                params.update({"query.bibliographic": ctx.query.title or ctx.text, "rows": 10})
                bibliographic = (await ctx.json(CROSSREF, params=params)).get("message", {}).get("items", [])
                step.records.extend(self.records(bibliographic))
            except RouteError as exc:
                step.issues.append(exc)
        if ctx.fetch and ctx.doi and step.records:
            for item in entries[0].get("link", []) if entries else []:
                url = public_url(item.get("URL"))
                if url and urlsplit(url).hostname != "journals.plos.org":
                    step.alternatives.append(Alternative(source=self.name, reason="link_only", landing_url=url))
        return step

    @classmethod
    def records(cls, entries):
        return [cls.record(entry) for entry in entries if first(entry.get("title")) and clean_doi(entry.get("DOI"))]

    @staticmethod
    def record(item):
        names = [" ".join(part for part in (a.get("given"), a.get("family")) if part) or a.get("name", "")
                 for a in item.get("author", [])]
        dates = []
        for key in ("published-print", "published", "published-online", "issued"):
            date = item.get(key, {}).get("date-parts", [[]])
            if date and date[0] and isinstance(date[0][0], int) and date[0][0] not in dates:
                dates.append(date[0][0])
        title = first(item.get("title"))
        relations = [Relation(kind=key, identifier=rel["id"]) for key, values in item.get("relation", {}).items()
                     for rel in values if isinstance(rel.get("id"), str) and rel.get("id-type") in {"doi", "pmid", "pmcid"}]
        updates = [u for u in item.get("update-to", []) if clean_doi(u.get("DOI"))]
        relations.extend(Relation(kind=u.get("type", "updates"), identifier=u["DOI"]) for u in updates)
        retracted = any("retract" in r.kind.lower() and r.kind.lower() not in {"retraction", "retracts", "is-retraction-of"}
                        for r in relations) or any("retract" in str(u.get("type", "")).lower()
                                                 for u in item.get("updated-by", []) if isinstance(u, dict))
        return Article(title=title, **doi_fields(item.get("DOI")), authors=[n for n in names if n],
                       year=dates[0] if dates else None, alternate_years=dates[1:],
                       journal=first(item.get("container-title")), journal_aliases=item.get("short-container-title", []),
                       issn=item.get("ISSN", []), volume=scalar(item.get("volume")), issue=scalar(item.get("issue")),
                       pages=scalar(item.get("page")), article_number=scalar(item.get("article-number")),
                       kind=scalar(item.get("type")), part=part_of(title), event=item.get("event", {}).get("name"),
                       retracted=retracted, landing_url=doi_url(clean_doi(item.get("DOI"))), relations=relations)


class EuropePMC(Source):
    name = "europe_pmc"
    role = "repository"
    free_access = "Поиск общедоступен. JATS через fullTextXML для открытых записей."

    async def search(self, ctx):
        if ctx.pmcid or ctx.pmid or ctx.doi:
            clauses = []
            for prefix, value in (("EXT_ID", ctx.pmid), ("PMCID", ctx.pmcid), ("DOI", ctx.doi)):
                if value:
                    value = words(value) if prefix == "DOI" else value
                    clauses.append(f"{prefix}:{value}" + (" AND SRC:MED" if prefix == "EXT_ID" else ""))
            q = " OR ".join(f"({clause})" for clause in clauses)
        elif ctx.text:
            citation = ctx.query.citation
            q = f"TITLE:{words(citation.title)}" if citation and citation.title else ctx.text
        else:
            return Step(skipped="missing_identifier_or_bibliography")
        response = await ctx.json(f"{EUROPE}/search", params={"query": q, "format": "json",
                                                            "resultType": "core", "pageSize": 10})
        step = Step()
        if not isinstance(response.get("resultList"), dict):
            raise RouteError("invalid_response", "missing_results", temporary=True)
        for item in response["resultList"].get("result", []):
            if not item.get("title"):
                continue
            record = self.record(item)
            step.records.append(record)
            if not ctx.fetch or not record.pmcid:
                continue
            if yes(item.get("isOpenAccess")):
                if "preprint" == record.kind:
                    manuscript = "preprint"
                elif item.get("isAuthorManuscript") is not None:
                    manuscript = "accepted" if yes(item["isAuthorManuscript"]) else "published"
                else:
                    manuscript = "unknown"
                step.offers.append(Offer(f"{EUROPE}/{record.pmcid}/fullTextXML", "jats_xml", manuscript, record,
                                         record.landing_url, license_url(item.get("license")), trusted_main=True,
                                         unknown_version_in_file=manuscript == "unknown"))
            else:
                step.alternatives.append(Alternative(source=self.name, reason="access_restricted",
                                                     landing_url=record.landing_url, doi=record.doi))
        return step

    @staticmethod
    def record(item):
        journal = item.get("journalInfo") or {}
        j = journal.get("journal") or {}
        authors = [a.get("fullName") or a.get("lastName") for a in
                   (item.get("authorList") or {}).get("author", [])]
        if not authors and item.get("authorString"):
            authors = [a.strip() for a in item["authorString"].split(",")]
        kind = "preprint" if item.get("source") == "PPR" else None
        types = [p.lower() for p in (item.get("pubTypeList") or {}).get("pubType", [])]
        kind = kind or ("correction" if "published erratum" in types else
                        "proceedings-article" if "congress" in types else "journal-article")
        pmcid = pmc_id(item.get("pmcid"))
        pmid = scalar(item.get("pmid") or (item.get("id") if item.get("source") == "MED" else None))
        title = item["title"]
        year = year_of(item.get("pubYear") or item.get("firstPublicationDate"))
        alternate_years = list({y for key in ("firstPublicationDate", "electronicPublicationDate", "printPublicationDate")
                                if (y := year_of(item.get(key))) and y != year})
        return Article(title=title, **doi_fields(item.get("doi")), pmid=pmid, pmcid=pmcid,
                       authors=[n for n in authors if n], year=year, alternate_years=sorted(alternate_years),
                       journal=j.get("title") or item.get("journalTitle"),
                       journal_aliases=[n for n in (j.get("medlineAbbreviation"),) if n],
                       issn=[n for n in (j.get("issn"), j.get("essn")) if n],
                       volume=scalar(journal.get("volume") or item.get("journalVolume")),
                       issue=scalar(journal.get("issue") or item.get("issue")),
                       pages=scalar(item.get("pageInfo")), kind=kind, part=part_of(title),
                       retracted="retracted publication" in types,
                       landing_url=pmc_landing(pmcid) or doi_url(clean_doi(item.get("doi"))) or (
                           f"https://europepmc.org/article/MED/{pmid}" if pmid and pmid.isdigit() else None))


class PMC(Source):
    name = "pmc"
    role = "repository"
    free_access = "PMC ID Converter и публичный PMC Cloud. Email желателен для ID Converter."

    async def search(self, ctx):
        pmcid = ctx.pmcid
        step = Step()
        converter = {}
        if not pmcid:
            identifier = ctx.doi or ctx.pmid
            if not identifier:
                return Step(skipped="missing_doi_pmid_pmcid")
            params = {"ids": identifier, "format": "json", "tool": "paper-fetch-mcp"}
            if ctx.settings.email:
                params["email"] = ctx.settings.email
            data = await ctx.json(CONVERTER, params=params)
            if data.get("status") not in {None, "ok"}:
                raise RouteError("invalid_response", "id_converter_error", temporary=True)
            converter = next((r for r in data.get("records", []) if pmc_id(r.get("pmcid"))), {})
            pmcid = pmc_id(converter.get("pmcid"))
            if not pmcid:
                return step
            if ctx.doi and clean_doi(converter.get("doi")) not in {None, ctx.doi}:
                return step
            if ctx.pmid and scalar(converter.get("pmid")) not in {None, ctx.pmid}:
                return step
        if not re.fullmatch(r"PMC\d+", pmcid):
            return Step(skipped="invalid_pmcid")
        if not ctx.fetch and ctx.article:
            return step
        listing = await ctx.get(CLOUD + "/", params={"list-type": 2, "prefix": pmcid + ".", "delimiter": "/"})
        root = xml_tree(listing.body)
        versions = {p.text for p in root.findall("./{*}CommonPrefixes/{*}Prefix")
                    if p.text and re.fullmatch(rf"{pmcid}\.\d+/", p.text)}
        versions = sorted(versions, key=lambda s: int(s.rstrip("/").split(".")[-1]), reverse=True)
        if root.findtext("./{*}IsTruncated") == "true" or len(versions) > 16:
            step.issues.append(RouteError("incomplete_listing", temporary=True))
        for prefix in versions[:16]:
            stem = prefix.rstrip("/")
            try:
                item = await ctx.json(f"{CLOUD}/metadata/{stem}.json")
            except RouteError as exc:
                step.issues.append(exc)
                continue
            if pmc_id(item.get("pmcid")) != pmcid or not item.get("title"):
                step.issues.append(RouteError("identity_mismatch", "pmc_metadata_mismatch"))
                continue
            record = Article(title=item["title"], **doi_fields(item.get("doi") or converter.get("doi")),
                             pmid=scalar(item.get("pmid") or converter.get("pmid")), pmcid=pmcid,
                             part=part_of(item["title"]), retracted=yes(item.get("is_retracted")),
                             landing_url=pmc_landing(pmcid))
            step.records.append(record)
            if not ctx.fetch:
                continue
            code = license_url(item.get("license_url") or item.get("license_code"))
            if yes(item.get("is_preprint")) or (record.doi or "").startswith(("10.1101/", "10.21203/")):
                ver = "preprint"
            elif item.get("is_manuscript") is None:
                ver = "unknown"
            else:
                ver = "accepted" if yes(item.get("is_manuscript")) else "published"
            for form, ext in (("pdf", "pdf"), ("jats_xml", "xml")):
                raw = item.get(f"{ext}_url")
                expected_path = f"/{stem}/{stem}.{ext}"
                if isinstance(raw, str) and raw.startswith("s3://pmc-oa-opendata/"):
                    raw = CLOUD + "/" + raw.split("/", 3)[-1]
                if isinstance(raw, str) and public_url(raw) == CLOUD + expected_path:
                    step.offers.append(Offer(CLOUD + expected_path, form, ver, record, record.landing_url, code,
                                             trusted_main=True, unknown_version_in_file=ver == "unknown" and form == "jats_xml"))
            if item.get("text_url"):
                step.alternatives.append(Alternative(source=self.name, reason="derived_text",
                                                     landing_url=record.landing_url, doi=record.doi))
        return step


class Unpaywall(Source):
    name = "unpaywall"
    role = "aggregator"
    needs_email = True
    free_access = "Бесплатный API с действительным email. Файлы только по утверждённым открытым маршрутам."

    async def search(self, ctx):
        if not ctx.doi:
            return Step(skipped="missing_doi")
        item = await ctx.json(f"https://api.unpaywall.org/v2/{quote(ctx.doi, safe='/')}",
                              params={"email": ctx.settings.email})
        doi = clean_doi(item.get("doi"))
        if doi != ctx.doi or not item.get("title"):
            return Step(issues=[RouteError("identity_mismatch", "unpaywall_record_mismatch")])
        title = item["title"]
        record = Article(title=title, **doi_fields(item.get("doi")), year=year_of(item.get("year")),
                         journal=item.get("journal_name"), issn=(item.get("journal_issns") or "").split(",")
                         if item.get("journal_issns") else [],
                         authors=[" ".join(v for v in (a.get("given"), a.get("family")) if v)
                                  for a in item.get("z_authors") or []],
                         part=part_of(title), kind=scalar(item.get("genre")), landing_url=doi_url(doi))
        step = Step(records=[record])
        if not ctx.fetch:
            return step
        for loc in item.get("oa_locations") or []:
            landing = public_url(loc.get("url_for_landing_page") or loc.get("url")) or record.landing_url
            ver = version(loc.get("version"))
            url = loc.get("url_for_pdf")
            if isinstance(url, str) and public_url(url):
                step.offers.append(Offer(url, "pdf", ver, record, landing, license_url(loc.get("license"))))
            elif landing:
                step.alternatives.append(Alternative(source=self.name, reason="link_only", landing_url=landing,
                                                     version=ver, doi=doi))
            if landing and urlsplit(landing).hostname == "journals.plos.org" and doi.startswith("10.1371/"):
                # PLOS documents article/file?type=printable and the open article landing.
                step.offers.append(Offer(landing, "html", ver, record, landing, license_url(loc.get("license"))))
        if not item.get("oa_locations"):
            step.alternatives.append(Alternative(source=self.name, reason="access_restricted",
                                                 landing_url=record.landing_url, doi=doi))
        return step


class Hal(Source):
    name = "hal"
    role = "repository"
    free_access = "Публичный индекс и основной файл открытого депозита HAL."

    async def search(self, ctx):
        archived = ctx.article.archive_ids.get("hal") if ctx.article else None
        if archived:
            q = f"halId_s:{words(re.sub(r'v[0-9]+$', '', archived), solr=True)}"
        elif ctx.doi:
            q = f"doiId_s:{words(ctx.doi, solr=True)}"
        elif ctx.text:
            title = ctx.query.title or (ctx.article.title if ctx.article else None)
            q = f"title_t:{words(title, solr=True)}" if title else words(ctx.text, solr=True)
            if ctx.query.citation and ctx.query.citation.authors:
                author = ctx.query.citation.authors[0]
                names = sorted(name_keys(author), key=lambda name: (-len(name), name))
                if names:
                    q += f" AND authLastName_s:{words(names[0], solr=True)}" if not title else ""
        else:
            return Step(skipped="missing_doi_or_bibliography")
        fields = ("halId_s,version_i,title_s,authFullName_s,producedDateY_i,journalTitle_s,doiId_s,"
                  "docType_s,volume_s,issue_s,page_s,articleNumber_s,conferenceTitle_s,uri_s,fileMain_s,"
                  "submitType_s,licence_s,publicationVersion_s")
        response = await ctx.json(HAL, params={"q": q, "rows": 10, "wt": "json", "fl": fields})
        step = Step()
        for item in (response.get("response") or {}).get("docs", []):
            title = first(item.get("title_s"))
            identifier = item.get("halId_s")
            if not title or not isinstance(identifier, str) or not re.fullmatch(HAL_ID, identifier):
                continue
            typ = {"ART": "journal-article", "COMM": "proceedings-article", "UNDEFINED": "preprint",
                   "POSTER": "poster", "COUV": "book-chapter", "OUV": "book"}.get(item.get("docType_s"), "unknown")
            v = scalar(item.get("version_i"))
            archive = identifier + (f"v{v}" if v and v.isdecimal() and not re.search(r"v\d+$", identifier) else "")
            landing = f"https://hal.science/{archive}"
            record = Article(title=title, **doi_fields(first(item.get("doiId_s"))), archive_ids={"hal": archive},
                             alternate_titles=(item.get("title_s") or [])[1:], authors=item.get("authFullName_s", []),
                             year=year_of(item.get("producedDateY_i")), journal=first(item.get("journalTitle_s")),
                             kind=typ, part=part_of(title), event=first(item.get("conferenceTitle_s")),
                             volume=scalar(item.get("volume_s")), issue=scalar(item.get("issue_s")),
                             pages=scalar(item.get("page_s")), article_number=scalar(item.get("articleNumber_s")),
                             landing_url=landing)
            step.records.append(record)
            if not ctx.fetch:
                continue
            main_file = first(item.get("fileMain_s"))
            if main_file and typ in {"journal-article", "proceedings-article", "preprint", "book-chapter"}:
                ver = "preprint" if typ == "preprint" else version(item.get("publicationVersion_s"))
                url = f"{landing}/document"
                if (urlsplit(main_file).hostname == "hal.science"
                    and urlsplit(main_file).path.startswith(f"/{archive}/file/")):
                    url = main_file
                step.offers.append(Offer(url, "pdf", ver, record, landing, license_url(item.get("licence_s")),
                                         trusted_main=True, unknown_version_in_file=ver == "unknown"))
            else:
                step.alternatives.append(Alternative(source=self.name, reason="link_only", landing_url=landing,
                                                     doi=record.doi))
        return step


class Arxiv(Source):
    name = "arxiv"
    role = "repository"
    free_access = "Открытый Atom API и PDF препринтов. Один запрос за три секунды на клиент."

    async def search(self, ctx):
        identifier = (ctx.article.archive_ids.get("arxiv") if ctx.article else None) or ctx.query.arxiv
        if not identifier and ctx.doi and (match := re.fullmatch(rf"10\.48550/arxiv\.({ARXIV_ID})", ctx.doi)):
            identifier = match[1]
        params = {"max_results": 8}
        if identifier:
            params["id_list"] = identifier
        else:
            if not ctx.text:
                return Step(skipped="missing_arxiv_id_or_bibliography")
            params["search_query"] = f"ti:{words(ctx.query.title or ctx.text)}"
        result = await ctx.get("https://export.arxiv.org/api/query", params=params)
        step = Step()
        for entry in xml_tree(result.body).findall("./{*}entry"):
            link = entry.findtext("./{*}id", "")
            match = re.fullmatch(rf"https?://(?:export\.)?arxiv\.org/abs/({ARXIV_ID})", link)
            title = " ".join(entry.findtext("./{*}title", "").split())
            if not match or not title:
                continue
            archive = match[1]
            base = re.sub(r"v\d+$", "", archive)
            original = archive if identifier and re.search(r"v\d+$", identifier) else base
            preprint_doi = f"10.48550/arxiv.{base.casefold()}"
            related = clean_doi(entry.findtext("./{*}doi"))
            published = entry.findtext("./{*}published")
            landing = f"https://arxiv.org/abs/{archive}"
            record = Article(title=title, doi=preprint_doi, doi_original=preprint_doi,
                             archive_ids={"arxiv": original}, kind="preprint", part=part_of(title),
                             authors=[n.text for n in entry.findall("./{*}author/{*}name") if n.text],
                             year=year_of(published), landing_url=landing,
                             relations=[Relation(kind="is-preprint-of", identifier=related)] if related else [])
            is_related = bool(ctx.doi and related == ctx.doi and preprint_doi != ctx.doi)
            if not is_related:
                step.records.append(record)
            if ctx.fetch:
                if is_related:
                    step.alternatives.append(Alternative(source=self.name, reason="related_preprint", landing_url=landing,
                                                         format="pdf", version="preprint", doi=preprint_doi,
                                                         related_doi=related))
                step.offers.append(Offer(f"https://arxiv.org/pdf/{archive}", "pdf", "preprint", record, landing,
                                         trusted_main=True, related_doi=related if is_related else None))
        return step


class Zenodo(Source):
    name = "zenodo"
    role = "repository"
    free_access = "Публичные Records и Files API для открытых депозитов. Токен не требуется."
    article_kinds = {"publication-article", "publication-conferencepaper", "publication-preprint",
                     "article", "conferencepaper", "preprint"}

    async def search(self, ctx):
        archive = ctx.article.archive_ids.get("zenodo") if ctx.article else None
        if ctx.doi and (match := re.fullmatch(r"10\.5281/zenodo\.(\d+)", ctx.doi)):
            archive = match[1]
        if archive and archive.isdecimal():
            items = [await ctx.json(f"{ZENODO}/{archive}")]
        else:
            if ctx.doi:
                q = f'(doi:{words(ctx.doi)} OR related_identifiers.identifier:{words(ctx.doi)} OR metadata.related_identifiers.identifier:{words(ctx.doi)})'
            elif ctx.text:
                q = f"title:{words(ctx.query.title or ctx.text, solr=True)}"
            else:
                return Step(skipped="missing_doi_or_bibliography")
            items = (await ctx.json(ZENODO, params={"q": q, "size": 9})).get("hits", {}).get("hits", [])
        step = Step()
        for item in items:
            record, typ, related = self.record(item)
            if not record or not ctx.fetch and ctx.doi and record.doi != ctx.doi:
                continue
            if typ not in self.article_kinds:
                step.alternatives.append(Alternative(source=self.name, reason="not_article", doi=record.doi,
                                                     landing_url=record.landing_url))
                continue
            if not (ctx.doi and related == ctx.doi and record.doi not in {None, ctx.doi}):
                step.records.append(record)
            meta = item["metadata"]
            if not ctx.fetch:
                continue
            access_meta = item.get("access") or {}
            access = meta.get("access_right") or access_meta.get("files")
            if access != "open" and access != "public":
                step.alternatives.append(Alternative(source=self.name, reason="access_restricted", doi=record.doi,
                                                     landing_url=record.landing_url))
                continue
            files = item.get("files") or []
            if isinstance(files, dict):
                files = files.get("entries") or {}
                if isinstance(files, dict):
                    files = list(files.values())
            if not files and item.get("links", {}).get("files"):
                try:
                    data = await ctx.json(f"{ZENODO}/{record.archive_ids['zenodo']}/files")
                    files = data.get("entries") or []
                except RouteError as exc:
                    step.issues.append(exc)
            files = [f for f in files if isinstance(f.get("key"), str) and not
                     re.search(r"(?:supp(?:lement(?:ary)?)?|appendix|supporting|figure|slide|poster|dataset|readme)[-_. 0-9]",
                               f["key"], re.I)]
            ver = "preprint" if typ.endswith("preprint") else version(meta.get("publication_version") or meta.get("version"))
            meta_license = meta.get("license")
            lic = license_url(meta_license.get("id") if isinstance(meta_license, dict) else meta_license)
            for ext, form in (("pdf", "pdf"), ("xml", "jats_xml"), ("html", "html")):
                eligible = [f for f in files if f["key"].lower().endswith("." + ext)]
                if len(eligible) != 1:
                    continue
                key = eligible[0]["key"]
                url = f"{ZENODO}/{record.archive_ids['zenodo']}/files/{quote(key, safe='')}/content"
                step.offers.append(Offer(url, form, ver, record, record.landing_url, lic,
                                         related_doi=related if related == ctx.doi else None,
                                         unknown_version_in_file=ver == "unknown" and form == "jats_xml"))
        return step

    @staticmethod
    def record(item):
        meta = item.get("metadata") or {}
        identifier = scalar(item.get("id"))
        title = meta.get("title")
        if not identifier or not identifier.isdecimal() or not title:
            return None, None, None
        raw_type = meta.get("resource_type") or {}
        typ = raw_type.get("id") or "-".join(v for v in (raw_type.get("type"), raw_type.get("subtype")) if v)
        shared = {"isidenticalto", "isversionof", "ispreprintof", "isvariantformof"}
        rels = []
        related = None
        for rel in meta.get("related_identifiers") or []:
            kind = rel.get("relation", "")
            doi = clean_doi(rel.get("identifier"))
            if not doi or not kind:
                continue
            rels.append(Relation(kind=kind, identifier=doi))
            if kind.lower() in shared:
                related = doi
        doi = meta.get("doi") or item.get("doi")
        record = Article(title=title, **doi_fields(doi), archive_ids={"zenodo": identifier},
                         authors=[a.get("name") for a in meta.get("creators", []) if a.get("name")],
                         year=year_of(meta.get("publication_date")), kind="preprint" if typ.endswith("preprint") else typ,
                         part=part_of(title), landing_url=f"https://zenodo.org/records/{identifier}", relations=rels)
        return record, typ, related


SOURCES = (Crossref(), EuropePMC(), PMC(), Unpaywall(), Hal(), Arxiv(), Zenodo())


def offer_matches(offer, article):
    if offer.article.kind in NON_ARTICLES:
        return False
    if special_kind(offer.article.title, offer.article.kind) and not special_kind(article.title, article.kind):
        return False
    if article.part and offer.article.part and article.part != offer.article.part:
        return False
    return same_work(offer.article, article) or bool(offer.related_doi and offer.related_doi == article.doi)
