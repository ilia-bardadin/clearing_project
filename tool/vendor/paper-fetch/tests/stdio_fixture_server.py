"""Run the real MCP server and library with deterministic provider responses."""

import asyncio
import logging

import httpx

from paper_fetch_mcp.config import Settings
from paper_fetch_mcp.server import serve
from paper_fetch_mcp.service import PaperService

from .fixtures import (
    BOE_DOI, BOE_TITLE, JBO_DOI, JBO_TITLE, SPIE_DOI, SPIE_TITLE, boe_route, crossref_record,
    empty_metadata, europe_record, europe_results, jats_bytes,
)

PART_ONE = JBO_TITLE + "-part I"


def route(request):
    host, path = request.url.host, request.url.path
    if host == "api.crossref.org":
        if path.endswith(BOE_DOI):
            return boe_route(request)
        if path.endswith(SPIE_DOI):
            return httpx.Response(200, json={"message": crossref_record(
                SPIE_DOI, SPIE_TITLE, type="proceedings-article",
                link=[{"URL": "https://publisher.example/article.pdf?token=fixture-token"}],
            )})
        if path == "/works":
            return httpx.Response(200, json={"message": {"items": [
                crossref_record(JBO_DOI, PART_ONE), crossref_record("10.1117/example.2", JBO_TITLE + "-part II"),
            ]}})
    if host == "www.ebi.ac.uk" and path.endswith("search"):
        query = request.url.params["query"]
        if BOE_DOI in query:
            return httpx.Response(200, json=europe_results(europe_record()))
        if JBO_DOI in query:
            return httpx.Response(200, json=europe_results(
                europe_record(JBO_DOI, PART_ONE, pmcid="PMC998877", id="39026612"),
            ))
    if path.endswith("PMC998877/fullTextXML"):
        return httpx.Response(200, content=jats_bytes(JBO_DOI, PART_ONE))
    if host == "pmc-oa-opendata.s3.amazonaws.com":
        return boe_route(request)
    return empty_metadata(request)


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING)
    asyncio.run(serve(PaperService(Settings.from_env(), transport=httpx.MockTransport(route))))
