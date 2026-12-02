"""Expose the original Paper Fetch service through the course MCP interface."""

import asyncio
import logging
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from subprocess import run

LAUNCHER = Path(__file__).with_name("paper-fetch-mcp").resolve()


def make_server(*, fixture: bool = False):
    from anyio.from_thread import run as run_async
    from mcp import MCPError, types
    from mcp.server.mcpserver import Context, MCPServer
    from pydantic import ValidationError

    from paper_fetch_mcp.config import Settings
    from paper_fetch_mcp.models import Citation, FetchArgs, Format, Version
    from paper_fetch_mcp.server import compact
    from paper_fetch_mcp.service import PaperService

    @asynccontextmanager
    async def lifespan(_server):
        transport = None
        if fixture:
            from httpx import MockTransport
            from tests.stdio_fixture_server import route

            transport = MockTransport(route)
        service = PaperService(Settings.from_env(), transport=transport)
        try:
            yield service
        finally:
            await service.close()

    mcp = MCPServer("paper-fetch-mcp", lifespan=lifespan)

    @mcp.tool()
    def fetch_paper(
        ctx: Context,
        query: str | Citation | None = None,
        candidate_id: str | None = None,
        output_dir: str | None = None,
        short_description: str | None = None,
        formats: list[Format] | None = None,
        accepted_versions: list[Version] | None = None,
    ) -> types.CallToolResult:
        """Вызывай, когда нужен открытый полный текст научной статьи по DOI или библиографии.

        Укажи query для поиска или candidate_id для уточнения найденной записи. Для PDF
        задай formats=["pdf"]. Инструмент возвращает статус, метаданные и абсолютный
        путь к подтверждённому локальному файлу, если удалось получить полный текст.
        """
        supplied = dict(query=query, candidate_id=candidate_id, output_dir=output_dir,
                        short_description=short_description, formats=formats,
                        accepted_versions=accepted_versions)
        try:
            args = FetchArgs.model_validate({key: value for key, value in supplied.items() if value is not None})
            result = run_async(ctx.request_context.lifespan_context.fetch, args)
        except (ValidationError, ValueError) as error:
            raise MCPError(types.INVALID_PARAMS, "Некорректные параметры поиска статьи") from error
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=compact(result))],
            structured_content=result.model_dump(mode="json"),
        )

    return mcp


async def probe() -> None:
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client
    from tests.fixtures import BOE_DOI

    with TemporaryDirectory(prefix="hw3-paper-fetch-") as path:
        params = StdioServerParameters(
            command=sys.executable,
            args=[str(Path(__file__).resolve()), "--fixture"],
            env={"PAPER_FETCH_LIBRARY": path, "PAPER_FETCH_EMAIL": "fixture@example.org",
                 "PYTHONPATH": str(Path.cwd()), "PYTHONDONTWRITEBYTECODE": "1"},
        )
        async with asyncio.timeout(30):
            async with stdio_client(params) as (reader, writer):
                async with ClientSession(reader, writer) as client:
                    await client.initialize()
                    assert [tool.name for tool in (await client.list_tools()).tools] == ["fetch_paper"]
                    reply = await client.call_tool("fetch_paper", {"query": BOE_DOI, "formats": ["pdf"]})
                    assert not reply.is_error, reply.content
                    record = reply.structured_content
                    assert record["status"] == "downloaded" and record["article"]["doi"] == BOE_DOI
                    artifact = record["artifact"]
                    assert artifact["format"] == "pdf" and Path(artifact["path"]).is_file()
    print("fetch_paper: обнаружен через stdio, скачивание тестового PDF по DOI прошло.")


if __name__ == "__main__":
    if sys.argv[1:] == ["--selftest"]:
        sys.exit(run([str(LAUNCHER), "--selftest"], check=False).returncode)
    if sys.argv[1:] == ["--probe"]:
        asyncio.run(probe())
    else:
        for logger in ("httpx", "httpcore"):
            logging.getLogger(logger).setLevel(logging.CRITICAL)
        make_server(fixture=sys.argv[1:] == ["--fixture"]).run()
