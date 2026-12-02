import asyncio
import ipaddress
import json
import re
import socket
import time
from collections import defaultdict
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from urllib.parse import parse_qsl, unquote, urlencode, urljoin, urlsplit, urlunsplit

import httpcore
import httpx

from .identity import ARXIV_ID

PMC_BUCKET = "pmc-oa-opendata.s3.amazonaws.com"
HAL_ID = r"[a-z][a-z0-9-]*-\d+(?:v\d+)?"
PLOS_PATH = r"/(?:plosone|plosbiology|plosmedicine|plosgenetics|plospathogens|ploscompbiol|plosntds|plosclimate|ploswater|plosglobalpublichealth|plosdigitalhealth|plossustainabilitytransformation|ploscomplexsystems|plosmentalhealth)/article(?:/file|/asset)?"

OPTICA = "opg.optica.org"
FRONTIERS = "www.frontiersin.org"
MDPI = "www.mdpi.com"
SPIE = "www.spiedigitallibrary.org"
SPIE_HOSTS = (SPIE, "spiedigitallibrary.org", "biomedicaloptics.spiedigitallibrary.org")
PLOS_CORPUS = "corpus-prod.f505aadad1e46610c8f8563037eb3c4b.r2.cloudflarestorage.com"
OPENALEX_ARCHIVE = "a452eddbbe06eb7d02f4879cee70d29c.r2.cloudflarestorage.com"
OPTICA_PATH = r"/(?:[a-z][a-z0-9-]*/)?(?:abstract|fulltext|viewmedia)\.cfm"
FRONTIERS_PATH = r"/(?:journals/[a-z0-9-]+/)?articles/10\.3389/[a-z0-9.-]+"
MDPI_PATH = r"/\d{4}-[\dxX]{4}/\d+/\d+/\d+"
SPIE_PATH = r"/(?:journals|conference-proceedings-of-spie)/[^?]+/10\.1117/[a-zA-Z0-9.()_-]+"
CORE_HOSTS = ("core.ac.uk", "www.core.ac.uk", "files01.core.ac.uk", "files02.core.ac.uk", "fileserver-az.core.ac.uk")

LANDING_PATHS = {
    "doi.org": r"/10\.(?:1364|1117|3389|3390)/.+",
    OPTICA: OPTICA_PATH,
    FRONTIERS: rf"{FRONTIERS_PATH}/full/?",
    MDPI: rf"{MDPI_PATH}/?",
    **dict.fromkeys(SPIE_HOSTS, rf"{SPIE_PATH}(?:\.full|/full)?"),
}

METADATA_PATHS = {
    "api.crossref.org": r"/works(?:/10\.\d{4,9}/.+)?",
    "www.ebi.ac.uk": r"/europepmc/webservices/rest/search",
    "pmc.ncbi.nlm.nih.gov": r"/tools/idconv/api/v1/articles/?",
    PMC_BUCKET: r"/(?:metadata/PMC\d+\.\d+\.json)?",
    "api.unpaywall.org": r"/v2/10\.\d{4,9}/.+",
    "api.archives-ouvertes.fr": r"/search/?",
    "export.arxiv.org": r"/api/query",
    "zenodo.org": r"/api/records(?:/\d+(?:/files)?)?",
    "api.openalex.org": r"/works(?:/https:/+doi\.org/10\.\d{4,9}/.+)?",
    "api.core.ac.uk": r"/v3/(?:search/works/?|outputs/\d+/?)",
    "api.semanticscholar.org": r"/graph/v1/paper/(?:search|DOI:10\.\d{4,9}/.+|PMID:\d+|PMCID:\d+|ARXIV:[a-z0-9./-]+)",
    "api.plos.org": r"/search/?",
}
FILE_PATHS = {
    "www.ebi.ac.uk": r"/europepmc/webservices/rest/PMC\d+/fullTextXML",
    PMC_BUCKET: r"/(PMC\d+\.\d+)/\1\.(?:pdf|xml)",
    "hal.science": rf"/{HAL_ID}/(?:document|file/[^/]+)",
    "arxiv.org": rf"/(?:pdf/{ARXIV_ID}(?:\.pdf)?|html/{ARXIV_ID})",
    "export.arxiv.org": rf"/pdf/{ARXIV_ID}(?:\.pdf)?",
    "zenodo.org": r"/(?:api/records/\d+/files/[^/]+/content|records?/\d+/files/[^/]+)",
    "journals.plos.org": PLOS_PATH,
    "content.openalex.org": r"/works/W\d+\.pdf",
    "api.core.ac.uk": r"/v3/outputs/\d+/download/?",
    "oro.open.ac.uk": r"/\d+/\d+/[^/]+\.pdf",
    "pdfs.semanticscholar.org": r"/[a-f0-9]{4}/[a-f0-9]{36}\.pdf",
    **dict.fromkeys(CORE_HOSTS, r"/download/(?:pdf/)?\d+(?:\.pdf)?"),
    OPTICA: OPTICA_PATH,
    FRONTIERS: rf"{FRONTIERS_PATH}/(?:full|pdf)/?",
    MDPI: rf"{MDPI_PATH}(?:/pdf)?/?",
    "mdpi-res.com": r"/d_attachment/[a-z0-9-]+/[a-z0-9-]+/article_deploy/[a-z0-9-]+\.pdf",
    **dict.fromkeys(SPIE_HOSTS, rf"{SPIE_PATH}(?:\.(?:full|pdf)|/(?:full|pdf))?"),
    PLOS_CORPUS: r"/10\.1371/journal\.[a-z0-9.]+/\d+/[a-z0-9.]+\.(?:xml|pdf)",
    OPENALEX_ARCHIVE: r"/openalex-pdfs/[a-f0-9-]{36}\.pdf",
}
HOST_GROUP = {"export.arxiv.org": "arxiv.org"}
MIN_INTERVAL = {
    "arxiv.org": 3.0, "api.crossref.org": 0.2, "pmc.ncbi.nlm.nih.gov": 0.35,
    "api.unpaywall.org": 0.2, "zenodo.org": 2.05,
    "api.openalex.org": 0.2, "content.openalex.org": 0.5, "api.core.ac.uk": 0.35,
    "api.semanticscholar.org": 1.05, "api.plos.org": 0.25,
}
MAX_METADATA = 8 * 1024 * 1024
PUBLISHER_FILE_HOSTS = {
    OPTICA: (OPTICA,), FRONTIERS: (FRONTIERS,), MDPI: (MDPI, "mdpi-res.com"),
    **dict.fromkeys(SPIE_HOSTS, SPIE_HOSTS),
    "journals.plos.org": ("journals.plos.org", PLOS_CORPUS),
    "content.openalex.org": ("content.openalex.org", OPENALEX_ARCHIVE),
}


class RouteError(Exception):
    def __init__(self, outcome, detail=None, temporary=False):
        super().__init__(outcome)
        self.outcome = outcome
        self.detail = detail
        self.temporary = temporary


def public_url(value):
    """A display URL never contains arbitrary query parameters, credentials or fragments."""
    if not isinstance(value, str) or not value or any(c.isspace() or ord(c) < 32 for c in value):
        return None
    try:
        parts = urlsplit(value)
        if parts.scheme not in {"https", "http"} or not parts.hostname or parts.username or parts.password:
            return None
        if parts.port not in {None, 80, 443} or "\\" in value or "@" in parts.netloc:
            return None
        if "." not in parts.hostname or parts.hostname.endswith((".local", ".internal", ".localhost")):
            return None
        try:
            ipaddress.ip_address(parts.hostname)
        except ValueError:
            pass
        else:
            return None
        query = urlencode(public_params(parts))
        return urlunsplit((parts.scheme, parts.hostname, parts.path, query, ""))
    except ValueError:
        return None


def public_params(parts):
    if parts.hostname == OPTICA and re.fullmatch(OPTICA_PATH, parts.path):
        return [(k.lower(), v) for k, v in parse_qsl(parts.query, max_num_fields=32)
                if k.lower() == "uri" and re.fullmatch(r"[a-zA-Z0-9_.-]{3,128}", v)
                or k.lower() == "seq" and v == "0"]
    if parts.hostname != "journals.plos.org" or not re.fullmatch(PLOS_PATH, parts.path):
        return []
    from .identity import clean_doi

    return [(k, v) for k, v in parse_qsl(parts.query, max_num_fields=32)
            if k == "id" and clean_doi(v) == v.casefold() and v.casefold().startswith("10.1371/")
            or k == "type" and v in {"printable", "manuscript"}]


def approved_url(value, purpose, *, external=False, redirect_from=None):
    """Validate the actual URL before a connection, including every redirect."""
    if not isinstance(value, str) or not value or any(c.isspace() or ord(c) < 32 for c in value):
        raise RouteError("access_restricted", "invalid_url")
    try:
        parts = urlsplit(value)
        path = unquote(parts.path)
        host = parts.hostname
        malformed = (parts.scheme != "https" or parts.port not in {None, 443} or
                     not host or parts.username is not None or parts.password is not None or
                     "@" in parts.netloc or "\\" in path or "%" in path or
                     any(ord(c) < 32 for c in path) or any(piece in {".", ".."} for piece in path.split("/")))
        routes = {"metadata": METADATA_PATHS, "file": FILE_PATHS, "landing": LANDING_PATHS}
        allowed = routes[purpose].get(host, "")
        if malformed or not re.fullmatch(allowed, path):
            raise RouteError("access_restricted", "host_or_operation_not_approved")
        query = urlencode(public_params(parts)) if external or purpose != "metadata" else parts.query
        if host in {PLOS_CORPUS, OPENALEX_ARCHIVE}:
            query = approved_signature(parts, redirect_from)
        if host == OPTICA and not dict(parse_qsl(query)).get("uri"):
            raise RouteError("access_restricted", "unsupported_public_article_route")
        if host == "journals.plos.org":
            params = dict(parse_qsl(query))
            if not params.get("id") or path.endswith("/file") and params.get("type") not in {"printable", "manuscript"}:
                raise RouteError("access_restricted", "unsupported_public_article_route")
        return urlunsplit(("https", host, parts.path, query, ""))
    except ValueError:
        raise RouteError("access_restricted", "invalid_url") from None


def approved_signature(parts, redirect_from):
    origin = urlsplit(redirect_from or "")
    query = dict(parse_qsl(parts.query, max_num_fields=10))
    expected = {"X-Amz-Algorithm", "X-Amz-Credential", "X-Amz-Date", "X-Amz-Expires",
                "X-Amz-SignedHeaders", "X-Amz-Signature", "X-Amz-Content-Sha256"}
    if (set(query) - expected or query.get("X-Amz-Algorithm") != "AWS4-HMAC-SHA256"
            or not re.fullmatch(r"[a-f0-9]{64}", query.get("X-Amz-Signature", ""))):
        raise RouteError("access_restricted", "invalid_storage_redirect")
    if parts.hostname == PLOS_CORPUS and origin.hostname == "journals.plos.org":
        source = dict(parse_qsl(origin.query))
        extension = {"manuscript": ".xml", "printable": ".pdf"}.get(source.get("type"))
        if extension and source.get("id") and unquote(parts.path).startswith(f"/{source['id'].lower()}/") and parts.path.endswith(extension):
            return parts.query
    if parts.hostname == OPENALEX_ARCHIVE and origin.hostname == "content.openalex.org":
        return parts.query
    raise RouteError("access_restricted", "invalid_storage_redirect")


def same_main_route(original, redirected):
    first, final = urlsplit(original), urlsplit(redirected)
    if first == final:
        return True
    if first.hostname == "journals.plos.org" and final.hostname == PLOS_CORPUS:
        return True
    if first.hostname == "content.openalex.org" and final.hostname == OPENALEX_ARCHIVE:
        return True
    if first.hostname == final.hostname == FRONTIERS:
        return first.path.split("/articles/", 1)[-1] == final.path.split("/articles/", 1)[-1]
    if first.hostname == final.hostname == "hal.science":
        return first.path.split("/")[1] == final.path.split("/")[1]
    if {first.hostname, final.hostname} <= {"export.arxiv.org", "arxiv.org"}:
        return first.path.removesuffix(".pdf") == final.path.removesuffix(".pdf")
    if first.hostname == final.hostname == "zenodo.org":
        a = re.fullmatch(r"/api/records/(\d+)/files/([^/]+)/content", first.path)
        b = re.fullmatch(r"/records?/(\d+)/files/([^/]+)", final.path)
        return bool(a and b and a[1] == b[1] and unquote(a[2]) == unquote(b[2]))
    return False


class PublicNetworkBackend(httpcore.AnyIOBackend):
    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        # Resolve once and connect to the tested IP. httpcore still uses the original hostname for TLS.
        async with asyncio.timeout(timeout):
            loop = asyncio.get_running_loop()
            addresses = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            ips = list(dict.fromkeys(address[4][0] for address in addresses))
            if not ips or any(not ipaddress.ip_address(ip).is_global for ip in ips):
                raise RouteError("access_restricted", "non_public_dns")
            for ip in sorted(ips, key=lambda address: ":" in address):
                try:
                    return await super().connect_tcp(ip, port, timeout, local_address, socket_options)
                except (httpcore.ConnectError, httpcore.ConnectTimeout):
                    continue
            raise httpcore.ConnectError("Could not connect to a public provider")


class PublicTransport(httpx.AsyncHTTPTransport):
    def __init__(self):
        super().__init__(trust_env=False)
        # httpx's default transport does not expose httpcore's network_backend parameter.
        self._pool._network_backend = PublicNetworkBackend()


@dataclass(frozen=True)
class Response:
    body: bytes
    url: str


@dataclass
class RetryBudget:
    remaining: int = 1


class Network:
    def __init__(self, max_bytes, transport=None):
        self.max_bytes = max_bytes
        self.client = httpx.AsyncClient(transport=transport if transport is not None else PublicTransport(),
                                        trust_env=False, follow_redirects=False, timeout=8)
        self.locks = defaultdict(asyncio.Lock)
        self.next_request = defaultdict(float)
        self.blocked = defaultdict(float)

    async def close(self):
        await self.client.aclose()

    async def read_json(self, url, **kwargs):
        response = await self.get(url, **kwargs)
        try:
            data = json.loads(response.body)
        except (ValueError, RecursionError):
            raise RouteError("invalid_response", "expected_json", temporary=True) from None
        if not isinstance(data, dict):
            raise RouteError("invalid_response", "expected_json_object", temporary=True)
        return data

    async def get(self, url, *, params=None, purpose="metadata", deadline=None, retries=None,
                  auth_headers=None, openalex_key=None, publisher_hosts=()):
        if params:
            url = str(httpx.URL(url, params=params))
        original = approved_url(url, purpose)
        url = original
        original_host = urlsplit(original).hostname
        if purpose == "file":
            publisher_hosts = PUBLISHER_FILE_HOSTS.get(original_host, ())
        retries = retries or RetryBudget()
        redirects = 0
        while True:
            host = urlsplit(url).hostname
            group = HOST_GROUP.get(host, host)
            headers = {"User-Agent": "paper-fetch-mcp/0.1", "Accept-Encoding": "identity"}
            if auth_headers and host == original_host:
                headers.update(auth_headers)
            private_params = {"api_key": openalex_key} if openalex_key and host == "content.openalex.org" else None
            try:
                async with self.locks[group]:
                    if self.blocked[group] > time.monotonic():
                        raise RouteError("rate_limited", "retry_after", temporary=True)
                    await asyncio.sleep(max(0, self.next_request[group] - time.monotonic()))
                    self.next_request[group] = time.monotonic() + MIN_INTERVAL.get(group, 0)
                    request = self.client.build_request("GET", url, headers=headers, params=private_params)
                    request.headers.pop("cookie", None)
                    response = await self.client.send(request, stream=True, follow_redirects=False)
                    try:
                        status = response.status_code
                        if status in {301, 302, 303, 307, 308}:
                            target = response.headers.get("location")
                            if not target or redirects >= 4:
                                raise RouteError("access_restricted", "redirect_limit")
                            next_url = approved_url(urljoin(url, target), purpose, external=True, redirect_from=url)
                            next_host = urlsplit(next_url).hostname
                            if publisher_hosts and next_host not in publisher_hosts:
                                raise RouteError("access_restricted", "unexpected_publisher_redirect")
                            url = next_url
                            redirects += 1
                            continue
                        if status in {429, 503} and (status == 429 or "Retry-After" in response.headers):
                            wait = retry_after(response.headers.get("Retry-After"))
                            self.blocked[group] = time.monotonic() + wait
                            raise RouteError("rate_limited" if status == 429 else "unavailable",
                                             "retry_after", temporary=True)
                        if status >= 500:
                            raise RouteError("unavailable", f"http_{status}", temporary=True)
                        if status in {401, 402, 403, 451}:
                            raise RouteError("access_restricted", f"http_{status}")
                        if status == 404 or status == 410:
                            raise RouteError("not_found", f"http_{status}")
                        if status != 200:
                            raise RouteError("invalid_response", f"http_{status}", temporary=purpose == "metadata")
                        limit = self.max_bytes if purpose == "file" else MAX_METADATA
                        return Response(await bounded_body(response, limit), url)
                    finally:
                        await response.aclose()
            except (httpx.TransportError, OSError, TimeoutError):
                error = RouteError("unavailable", "network_error", temporary=True)
            except RouteError as exc:
                error = exc
            if not error.temporary or not retries.remaining:
                raise error
            pause = max(0.25, self.blocked[group] - time.monotonic())
            if pause > 1 or deadline is not None and time.monotonic() + pause + 0.25 >= deadline:
                raise error
            retries.remaining -= 1
            await asyncio.sleep(pause)


async def bounded_body(response, limit):
    encoding = response.headers.get("Content-Encoding", "identity").strip().lower()
    if encoding not in {"", "identity"}:
        raise RouteError("invalid_response", "unsupported_compression")
    size = response.headers.get("Content-Length", "")
    if size.isdecimal() and (len(size) > 18 or int(size) > limit):
        raise RouteError("size_limit")
    if response.is_stream_consumed:
        if len(response.content) > limit:
            raise RouteError("size_limit")
        return response.content
    body = bytearray()
    async for chunk in response.aiter_raw(65536):
        if len(body) + len(chunk) > limit:
            raise RouteError("size_limit")
        body.extend(chunk)
    return bytes(body)


def retry_after(value):
    if not value:
        return 60.0
    try:
        return max(0.25, min(86400.0, float(value) if value.isdecimal()
                             else parsedate_to_datetime(value).timestamp() - time.time()))
    except (ValueError, OverflowError, TypeError):
        return 60.0
