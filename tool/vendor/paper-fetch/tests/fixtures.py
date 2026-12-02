import io
from xml.sax.saxutils import escape

import httpx
from pypdf import PdfWriter

BOE_TITLE = "Epi-mode tomographic quantitative phase imaging in thick scattering samples"
BOE_DOI = "10.1364/boe.10.003605"
BOE_PMC = "PMC6640824"
JACQUES_DOI = "10.1088/0031-9155/58/11/r37"
JACQUES_TITLE = "Optical properties of biological tissues: a review"
TUCHIN_TITLE = "Tissue Optics and Photonics: Light-Tissue Interaction"
SPIE_TITLE = "Dynamic focus optical coherence tomography"
SPIE_DOI = "10.1117/12.912081"
JBO_DOI = "10.1117/1.jbo.29.s2.s22713"
JBO_TITLE = "Quantitative phase imaging techniques for measuring scattering properties of cells and tissues: a review"
ARTICLE_NODES = "<body><sec><title>Methods</title><p>Synthetic full article body for offline tests.</p></sec></body>"


def crossref_record(doi=BOE_DOI, title=BOE_TITLE, **overrides):
    return {"DOI": doi, "title": [title], "type": "journal-article", "container-title": ["Biomedical Optics Express"],
            "author": [{"given": "Thomas", "family": "Zhou"}], "published": {"date-parts": [[2019]]}, **overrides}


def europe_record(doi=BOE_DOI, title=BOE_TITLE, **overrides):
    return {"doi": doi, "title": title, "pmcid": BOE_PMC, "id": "31360607", "source": "MED", "pubYear": "2019",
            "isOpenAccess": "Y", "authorList": {"author": [{"fullName": "Zhou T"}]}, **overrides}


def europe_results(*records):
    return {"resultList": {"result": records}}


def pdf_bytes(doi=BOE_DOI, title=BOE_TITLE):
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.add_metadata({key: value for key, value in {"/DOI": doi, "/Title": title}.items() if value})
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


def jats_bytes(doi=BOE_DOI, title=BOE_TITLE, article_type="research-article", body=ARTICLE_NODES):
    return (f'<article article-type="{article_type}"><front><journal-meta/><article-meta>'
            f'<article-id pub-id-type="doi">{escape(doi)}</article-id>'
            f'<title-group><article-title>{escape(title)}</article-title></title-group>'
            f'<volume>10</volume></article-meta></front>{body}</article>').encode()


def empty_metadata(request):
    host = request.url.host
    if host == "api.crossref.org":
        return httpx.Response(404) if request.url.path != "/works" else httpx.Response(200, json={"message": {"items": []}})
    if host == "www.ebi.ac.uk":
        return httpx.Response(200, json=europe_results())
    if host == "pmc.ncbi.nlm.nih.gov":
        return httpx.Response(200, json={"status": "ok", "records": []})
    if host == "pmc-oa-opendata.s3.amazonaws.com":
        return httpx.Response(200, content=b"<ListBucketResult/>")
    if host == "api.unpaywall.org":
        return httpx.Response(404)
    if host == "api.archives-ouvertes.fr":
        return httpx.Response(200, json={"response": {"docs": []}})
    if host == "export.arxiv.org":
        return httpx.Response(200, content=b'<feed xmlns="http://www.w3.org/2005/Atom"/>')
    if host == "zenodo.org":
        return httpx.Response(200, json={"hits": {"hits": []}})
    if host == "api.plos.org":
        return httpx.Response(200, json={"response": {"docs": []}})
    if host == "api.openalex.org":
        return httpx.Response(200, json={"results": []}) if request.url.path == "/works" else httpx.Response(404)
    if host == "api.core.ac.uk":
        return httpx.Response(200, json={"results": []})
    if host == "api.semanticscholar.org":
        return httpx.Response(200, json={"data": []}) if request.url.path.endswith("/search") else httpx.Response(404)
    if host == "doi.org":
        return httpx.Response(404)
    raise AssertionError(f"Unexpected URL {request.url}")


def boe_route(request):
    path = request.url.path
    if request.url.host == "api.crossref.org":
        return httpx.Response(200, json={"message": crossref_record()})
    if path.endswith("/search") and request.url.host == "www.ebi.ac.uk":
        return httpx.Response(200, json=europe_results(europe_record()))
    if path.endswith("/fullTextXML"):
        return httpx.Response(200, content=jats_bytes())
    if request.url.host == "pmc-oa-opendata.s3.amazonaws.com":
        if path == "/":
            return httpx.Response(200, content=f"<ListBucketResult><CommonPrefixes><Prefix>{BOE_PMC}.1/</Prefix>"
                                               f"</CommonPrefixes></ListBucketResult>".encode())
        if path.endswith(".json"):
            bucket = "s3://pmc-oa-opendata"
            prefix = f"{BOE_PMC}.1"
            return httpx.Response(200, json={"pmcid": BOE_PMC, "pmid": "31360607", "doi": BOE_DOI,
                                             "title": BOE_TITLE, "pdf_url": f"{bucket}/{prefix}/{prefix}.pdf?md5=abc",
                                             "is_manuscript": "no", "is_pmc_openaccess": "yes",
                                             "xml_url": f"{bucket}/{prefix}/{prefix}.xml"})
        if path.endswith(".pdf"):
            return httpx.Response(200, content=pdf_bytes())
        if path.endswith(".xml"):
            return httpx.Response(200, content=jats_bytes())
    return empty_metadata(request)


def arxiv_feed(*, related=BOE_DOI, title=BOE_TITLE, archive="2410.12345v2"):
    return (f'<feed xmlns="http://www.w3.org/2005/Atom" xmlns:arxiv="http://arxiv.org/schemas/atom">'
            f'<entry><id>https://arxiv.org/abs/{archive}</id><title>{escape(title)}</title>'
            f'<published>2024-10-15</published><author><name>T Zhou</name></author>'
            f'<arxiv:doi>{escape(related)}</arxiv:doi></entry></feed>').encode()
