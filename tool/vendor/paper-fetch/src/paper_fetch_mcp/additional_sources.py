import re
from urllib.parse import parse_qs, quote, urlencode, urljoin, urlsplit

from bs4 import BeautifulSoup

from .identity import clean_doi, doi_url, part_of
from .models import Alternative, Article
from .network import (
    FRONTIERS, MDPI, OPTICA, PLOS_PATH, SPIE_HOSTS, RouteError, approved_url, public_url,
)
from .providers import Offer, Source, Step, doi_fields, license_url, pmc_id, scalar, version, words, year_of

OPENALEX = "https://api.openalex.org/works"
CORE = "https://api.core.ac.uk/v3"
SEMANTIC = "https://api.semanticscholar.org/graph/v1/paper"
PLOS = "https://api.plos.org/search"
PUBLISHER_DOIS = {OPTICA: "10.1364/", FRONTIERS: "10.3389/", MDPI: "10.3390/",
                  "mdpi-res.com": "10.3390/", **dict.fromkeys(SPIE_HOSTS, "10.1117/")}


def bearer(key):
    return {"Authorization": f"Bearer {key}"} if key else None


def article(title, doi=None, **fields):
    return Article(title=title, **doi_fields(doi), part=part_of(title), **fields)


def add_index_pdf(step, source, record, url, ver="unknown", landing=None, license_value=None):
    landing = public_url(landing) or record.landing_url
    if url:
        try:
            url = approved_url(url, "file", external=True)
        except RouteError:
            if link := public_url(url):
                step.alternatives.append(Alternative(source=source, reason="link_only", landing_url=link,
                                                     version=ver, doi=record.doi))
            return
        if ver == "unknown" and publisher_pdf(url, record.doi):
            ver = "published"
        offer = Offer(url, "pdf", ver, record, landing, license_url(license_value),
                      unknown_version_in_file=ver == "unknown")
        if offer not in step.offers:
            step.offers.append(offer)
    elif landing and landing != record.landing_url:
        step.alternatives.append(Alternative(source=source, reason="link_only", landing_url=landing,
                                             version=ver, doi=record.doi))


def publisher_pdf(url, doi):
    parts = urlsplit(url)
    if parts.hostname == "journals.plos.org":
        params = parse_qs(parts.query)
        return parts.path.endswith("/article/file") and params.get("id") == [doi] and params.get("type") == ["printable"]
    prefix = PUBLISHER_DOIS.get(parts.hostname)
    route = parts.path.rstrip("/").lower()
    return bool(doi and prefix and doi.startswith(prefix) and route.endswith(("/pdf", ".pdf", "/viewmedia.cfm")))


class OpenAlex(Source):
    name = "openalex"
    role = "aggregator"
    free_access = "Открытые ссылки и резервный архив PDF с API-ключом."
    fields = ("id,doi,ids,display_name,publication_year,authorships,biblio,type,primary_location,"
              "locations,content_urls,is_retracted")

    async def search(self, ctx):
        params = {"select": self.fields}
        auth = bearer(ctx.settings.openalex_api_key)
        if ctx.doi:
            url = f"{OPENALEX}/https://doi.org/{quote(ctx.doi, safe='/')}"
            entries = [await ctx.json(url, params=params, auth_headers=auth)]
        else:
            if ctx.pmid:
                params["filter"] = f"pmid:{ctx.pmid}"
            elif ctx.pmcid:
                params["filter"] = f"pmcid:https://www.ncbi.nlm.nih.gov/pmc/articles/{ctx.pmcid}"
            elif ctx.text:
                params["search"] = ctx.query.title or ctx.text
            else:
                return Step(skipped="unsupported_identifier")
            entries = (await ctx.json(OPENALEX, params={**params, "per_page": 5}, auth_headers=auth)).get("results", [])
        step = Step()
        for item in entries:
            title = item.get("display_name")
            doi = clean_doi(item.get("doi"))
            if not title or (ctx.doi and doi != ctx.doi):
                continue
            identifier = str(item.get("id") or "").rsplit("/", 1)[-1]
            ids = item.get("ids") or {}
            primary = item.get("primary_location") or {}
            venue = primary.get("source") or {}
            biblio = item.get("biblio") or {}
            authors = [(a.get("author") or {}).get("display_name") or a.get("raw_author_name")
                       for a in item.get("authorships") or []]
            pages = "-".join(dict.fromkeys(v for k in ("first_page", "last_page") if (v := scalar(biblio.get(k)))))
            record = article(title, item.get("doi"), pmid=(str(ids.get("pmid") or "").rstrip("/").rsplit("/", 1)[-1] or None),
                             pmcid=pmc_id(str(ids.get("pmcid") or "").rstrip("/").rsplit("/", 1)[-1]),
                             year=year_of(item.get("publication_year")), authors=[a for a in authors if a],
                             journal=venue.get("display_name"), issn=venue.get("issn") or [], pages=pages or None,
                             volume=scalar(biblio.get("volume")), issue=scalar(biblio.get("issue")),
                             kind=scalar(item.get("type")), retracted=item.get("is_retracted") is True,
                             landing_url=public_url(primary.get("landing_page_url")) or doi_url(doi),
                             archive_ids={"openalex": identifier} if re.fullmatch(r"W\d+", identifier) else {})
            step.records.append(record)
            if not ctx.fetch:
                continue
            locations = [loc for loc in item.get("locations") or [] if loc.get("is_oa") is True]
            for loc in locations:
                if clean_doi(loc.get("doi")) not in {None, doi}:
                    continue
                add_index_pdf(step, self.name, record, loc.get("pdf_url"), version(loc.get("version")),
                              loc.get("landing_page_url"), loc.get("license"))
            cached = (item.get("content_urls") or {}).get("pdf")
            if re.fullmatch(r"W\d+", identifier) and cached == f"https://content.openalex.org/works/{identifier}.pdf":
                if not ctx.settings.openalex_api_key and record.landing_url:
                    step.alternatives.append(Alternative(source=self.name, reason="needs_config", format="pdf",
                                                         landing_url=record.landing_url, doi=record.doi))
                    continue
                if ctx.settings.openalex_api_key:
                    versions = {version(loc.get("version")) for loc in locations}
                    cached_version = next(iter(versions)) if len(versions) == 1 else "unknown"
                    add_index_pdf(step, self.name, record, cached, cached_version)
        return step


class Core(Source):
    name = "core"
    role = "aggregator"
    free_access = "Публичный поиск и ссылки на файлы CORE или архивов. API-ключ необязателен."

    async def search(self, ctx):
        if not ctx.doi and not ctx.text:
            return Step(skipped="missing_doi_or_bibliography")
        query = f"doi:{words(ctx.doi)}" if ctx.doi else f"title:{words(ctx.query.title or ctx.text)}"
        auth = bearer(ctx.settings.core_api_key)
        data = await ctx.json(f"{CORE}/search/works/", params={"q": query, "limit": 5}, auth_headers=auth)
        step = Step()
        for item in data.get("results") or []:
            doi = clean_doi(item.get("doi"))
            if not (title := item.get("title")) or (ctx.doi and doi != ctx.doi):
                continue
            identifier = str(item.get("id") or "")
            landing = f"https://core.ac.uk/works/{identifier}" if identifier.isascii() and identifier.isdecimal() else doi_url(doi)
            names = [a.get("name") for a in item.get("authors") or [] if a.get("name")]
            record = article(title, item.get("doi"), authors=names, landing_url=landing,
                             year=year_of(item.get("yearPublished") or item.get("publishedDate")),
                             kind=scalar(item.get("documentType")))
            step.records.append(record)
            if not ctx.fetch:
                continue
            self.add_files(step, record, item)
            for output in (item.get("outputs") or [])[:2]:
                if not isinstance(output, str) or not re.fullmatch(r"https://api\.core\.ac\.uk/v3/outputs/\d+/?", output):
                    continue
                try:
                    entry = await ctx.json(output, auth_headers=auth)
                except RouteError as exc:
                    if exc.outcome != "not_found":
                        step.issues.append(exc)
                    continue
                if clean_doi(entry.get("doi")) in {None, doi}:
                    self.add_files(step, record, entry)
        return step

    def add_files(self, step, record, item):
        urls = [item.get("downloadUrl"), *(item.get("sourceFulltextUrls") or [])]
        urls.extend(link.get("url") for link in item.get("links") or [] if link.get("type") == "download")
        for url in dict.fromkeys(u for u in urls if isinstance(u, str) and u):
            ver = version(item.get("version"))
            add_index_pdf(step, self.name, record, url, ver, license_value=item.get("license"))
            parts = urlsplit(url)
            if parts.hostname in {"core.ac.uk", "www.core.ac.uk"} and (match := re.fullmatch(r"/download/(?:pdf/)?(\d+)(?:\.pdf)?", parts.path)):
                add_index_pdf(step, self.name, record, f"{CORE}/outputs/{match[1]}/download", ver)


class SemanticScholar(Source):
    name = "semantic_scholar"
    role = "aggregator"
    free_access = "Публичный поиск ссылки openAccessPdf. API-ключ необязателен."

    async def search(self, ctx):
        identifier = next((f"{kind}:{value}" for kind, value in (
            ("DOI", ctx.doi), ("PMID", ctx.pmid), ("PMCID", (ctx.pmcid or "").removeprefix("PMC")),
            ("ARXIV", ctx.query.arxiv)) if value), None)
        params = {"fields": "title,year,authors,externalIds,publicationVenue,journal,url,openAccessPdf"}
        auth = {"x-api-key": ctx.settings.semantic_scholar_api_key} if ctx.settings.semantic_scholar_api_key else None
        if identifier:
            entries = [await ctx.json(f"{SEMANTIC}/{quote(identifier, safe=':/')}", params=params, auth_headers=auth)]
        elif ctx.text:
            params.update(query=ctx.query.title or ctx.text, limit=5)
            entries = (await ctx.json(f"{SEMANTIC}/search", params=params, auth_headers=auth)).get("data") or []
        else:
            return Step(skipped="missing_identifier_or_bibliography")
        step = Step()
        for item in entries:
            ids = item.get("externalIds") or {}
            doi = clean_doi(ids.get("DOI"))
            if not (title := item.get("title")) or (ctx.doi and doi != ctx.doi):
                continue
            journal = item.get("journal") or {}
            venue = item.get("publicationVenue") or {}
            record = article(title, ids.get("DOI"), pmid=scalar(ids.get("PubMed")), pmcid=pmc_id(ids.get("PubMedCentral")),
                             archive_ids={"arxiv": ids["ArXiv"].lower()} if ids.get("ArXiv") else {},
                             year=year_of(item.get("year")), authors=[a["name"] for a in item.get("authors") or [] if a.get("name")],
                             journal=journal.get("name") or venue.get("name"), volume=scalar(journal.get("volume")),
                             pages=scalar(journal.get("pages")), landing_url=public_url(item.get("url")) or doi_url(doi))
            step.records.append(record)
            if ctx.fetch and (copy := item.get("openAccessPdf")):
                add_index_pdf(step, self.name, record, copy.get("url"), version(copy.get("version")),
                              license_value=copy.get("license"))
        return step


class Plos(Source):
    name = "plos"
    role = "repository"
    free_access = "Публичный поиск PLOS и издательские PDF, JATS XML и HTML."

    async def search(self, ctx):
        if ctx.doi and not ctx.doi.startswith("10.1371/"):
            return Step(skipped="different_publisher")
        if not ctx.doi and not ctx.text:
            return Step(skipped="missing_doi_or_bibliography")
        query = f"id:{words(ctx.doi, solr=True)}" if ctx.doi else f"title:{words(ctx.query.title or ctx.text, solr=True)}"
        data = await ctx.json(PLOS, params={"q": query, "wt": "json", "rows": 5,
                                           "fl": "id,title,author,journal,journal_key,publication_date,volume,issue,eissn,article_type"})
        step = Step()
        for item in (data.get("response") or {}).get("docs") or []:
            doi = clean_doi(item.get("id"))
            journal = str(item.get("journal_key") or "").lower()
            path = f"/{journal}/article"
            title = item.get("title")
            if not title or not doi or (ctx.doi and doi != ctx.doi) or not re.fullmatch(PLOS_PATH, path):
                continue
            base = f"https://journals.plos.org{path}"
            landing = f"{base}?{urlencode({'id': doi})}"
            record = article(title, item.get("id"), authors=item.get("author") or [], journal=item.get("journal"),
                             year=year_of(item.get("publication_date")), volume=scalar(item.get("volume")),
                             issue=scalar(item.get("issue")), issn=[item["eissn"]] if item.get("eissn") else [],
                             kind=scalar(item.get("article_type")), landing_url=landing)
            step.records.append(record)
            if ctx.fetch:
                for fmt, route in (("pdf", "printable"), ("jats_xml", "manuscript"), ("html", None)):
                    url = f"{base}/file?{urlencode({'id': doi, 'type': route})}" if route else landing
                    step.offers.append(Offer(url, fmt, "published", record, landing, trusted_main=True))
        return step


class Publisher(Source):
    role = "repository"
    free_access = "Публичные полные тексты на сайте издателя."

    def __init__(self, name, doi_prefix, hosts):
        self.name = name
        self.doi_prefix = doi_prefix
        self.hosts = hosts

    async def search(self, ctx):
        if not ctx.fetch or not ctx.doi or not ctx.doi.startswith(self.doi_prefix):
            return Step(skipped="different_or_unknown_publisher")
        response = await ctx.get(doi_url(ctx.doi), purpose="landing", publisher_hosts=self.hosts)
        landing = public_url(response.url)
        if not landing or urlsplit(landing).hostname not in self.hosts:
            return Step(issues=[RouteError("access_restricted", "unexpected_publisher_landing")])
        soup = BeautifulSoup(response.body, "html.parser")
        citations = {m.get("name", "").lower(): m.get("content") for m in soup.find_all("meta") if m.get("content")}
        own_doi = clean_doi(citations.get("citation_doi") or citations.get("prism.doi"))
        if own_doi and own_doi != ctx.doi:
            return Step(issues=[RouteError("identity_mismatch", "publisher_doi_mismatch")])
        record = ctx.article
        if own_doi and (title := citations.get("citation_title")):
            record = article(title, own_doi, landing_url=landing, journal=citations.get("citation_journal_title"),
                             year=year_of(citations.get("citation_publication_date") or citations.get("citation_date")),
                             authors=[m["content"] for m in soup.find_all("meta", attrs={"name": "citation_author"}) if m.get("content")])
        if record is None:
            return Step()
        step = Step(records=[record])
        link = citations.get("citation_pdf_url") if own_doi else None
        path = urlsplit(landing).path.rstrip("/")
        if self.name == "optica" and not link:
            uri = parse_qs(urlsplit(landing).query).get("uri", [""])[0]
            if uri:
                link = f"viewmedia.cfm?{urlencode({'uri': uri})}"
        elif self.name == "spie" and not link and path.lower().endswith((".full", "/full")):
            pdf_path = path[:-5]
            for extension in ("/pdf", ".pdf"):
                step.offers.append(Offer(urljoin(landing, pdf_path + extension), "pdf", "published", record, landing))
        elif self.name == "frontiers" and not link and path.endswith("/full"):
            link = path.removesuffix("/full") + "/pdf"
        elif self.name == "mdpi" and not link:
            link = path + "/pdf"
        if link:
            pdf_url = urljoin(landing, link)
            host = urlsplit(pdf_url).hostname
            if host in self.hosts or (self.name == "mdpi" and host == "mdpi-res.com"):
                step.offers.append(Offer(pdf_url, "pdf", "published", record, landing,
                                         trusted_main=bool(own_doi and citations.get("citation_pdf_url"))))
        open_spie = bool(soup.select_one('link[rel=license], meta[name="citation_open_access"][content="true"], .open-access'))
        if own_doi and (self.name != "spie" or open_spie):
            step.offers.append(Offer(landing, "html", "published", record, landing))
        return step


ADDITIONAL_SOURCES = (
    Plos(),
    Publisher("optica", "10.1364/", (OPTICA,)),
    Publisher("spie", "10.1117/", SPIE_HOSTS),
    Publisher("frontiers", "10.3389/", (FRONTIERS,)),
    Publisher("mdpi", "10.3390/", (MDPI,)),
    Core(), SemanticScholar(),
)
