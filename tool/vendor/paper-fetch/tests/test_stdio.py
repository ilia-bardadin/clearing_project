import sys
from pathlib import Path

import jsonschema
import pytest
from mcp import ClientSession, MCPError, types
from mcp.client.stdio import StdioServerParameters, stdio_client

from .fixtures import BOE_DOI, JBO_DOI, JBO_TITLE, SPIE_DOI


async def test_initialize_list_and_call_over_stdio(tmp_path):
    library = tmp_path / "library"
    stderr = tmp_path / "stderr.txt"
    parameters = StdioServerParameters(
        command=sys.executable, args=["-m", "tests.stdio_fixture_server"],
        env={"PAPER_FETCH_LIBRARY": str(library), "PAPER_FETCH_EMAIL": "private-fixture@example.com",
             "PAPER_FETCH_DISABLED": ""},
    )
    with stderr.open("w") as logfile:
        async with stdio_client(parameters, errlog=logfile) as (reader, writer):
            async with ClientSession(reader, writer) as session:
                initialized = await session.initialize()
                assert initialized.server_info.name == "paper-fetch-mcp"
                tools = (await session.list_tools()).tools
                assert [tool.name for tool in tools] == ["fetch_paper"]
                tool = tools[0]

                async def fetch(args):
                    jsonschema.validate(args, tool.input_schema)
                    response = await session.call_tool(tool.name, args)
                    assert not response.is_error and response.content[0].text
                    result = response.structured_content
                    jsonschema.validate(result, tool.output_schema)
                    return result

                for removed in ("list_sources", "resolve_paper"):
                    with pytest.raises(MCPError) as error:
                        await session.call_tool(removed, {})
                    assert error.value.code == types.INVALID_PARAMS
                    assert error.value.message == "Неизвестный инструмент"

                ambiguous = await fetch({"query": JBO_TITLE + " - part I"})
                assert ambiguous["status"] == "ambiguous" and len(ambiguous["candidates"]) == 1
                assert not library.exists()
                selected_dir = tmp_path / "chosen-output"
                choice = await fetch({
                    "candidate_id": ambiguous["candidates"][0]["candidate_id"],
                    "output_dir": str(selected_dir),
                    "short_description": "Quantitative phase imaging, part I",
                })
                assert choice["status"] == "downloaded" and choice["article"]["doi"] == JBO_DOI
                assert choice["artifact"]["format"] == "jats_xml"
                chosen_file = Path(choice["artifact"]["path"])
                assert chosen_file == selected_dir / "1_Zhou_quantitative-phase-imaging-part-i_2019.xml"
                assert chosen_file.is_file() and not library.exists()
                result = await fetch({"query": BOE_DOI, "formats": ["pdf"]})
                assert result["status"] == "downloaded"
                assert Path(result["artifact"]["path"]).parent == library
                assert result["artifact"]["discovered_via"] == ["pmc"]
                assert list(dict.fromkeys(a["source"] for a in result["attempts"])) == [
                    "openalex", "crossref", "europe_pmc", "pmc",
                ]
                missing = await fetch({"query": SPIE_DOI})
                assert missing["status"] == "metadata_only" and missing["attempts"][-1]["source"] == "semantic_scholar"
                assert "fixture-token" not in str(missing)
                for invalid in [
                    {"query": 42},
                    {"query": "https://example.com/unapproved"},
                    {},
                    {"query": BOE_DOI, "candidate_id": "paper_" + "0" * 32},
                    {"query": BOE_DOI, "formats": ["epub"]},
                ]:
                    with pytest.raises(MCPError) as error:
                        await session.call_tool(tool.name, invalid)
                    assert error.value.code == types.INVALID_PARAMS

    log = stderr.read_text()
    assert "private-fixture@example.com" not in log and "fixture-token" not in log and "Traceback" not in log


async def test_modern_mcp_client_over_stdio(tmp_path):
    from mcp import Client

    parameters = StdioServerParameters(
        command=sys.executable, args=["-m", "tests.stdio_fixture_server"],
        env={"PAPER_FETCH_LIBRARY": str(tmp_path / "library"), "PAPER_FETCH_EMAIL": "",
             "PAPER_FETCH_DISABLED": ""},
    )
    async with Client(parameters, mode="2026-07-28") as client:
        result = await client.call_tool("fetch_paper", {"query": BOE_DOI, "formats": ["pdf"]})
        assert not result.is_error
        assert result.structured_content["status"] == "downloaded"
        assert Path(result.structured_content["artifact"]["path"]).is_file()
