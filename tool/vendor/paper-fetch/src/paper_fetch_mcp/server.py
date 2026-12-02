import asyncio
import logging
import sys

from mcp import MCPError, types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from pydantic import ValidationError

from .config import Settings
from .models import FetchArgs, PaperResult
from .service import PaperService

VERSION_LABEL = {
    "published": "издательская версия", "accepted": "принятая авторская версия",
    "preprint": "препринт", "unknown": "версия не установлена",
}
FORMAT_LABEL = {"jats_xml": "JATS XML", "pdf": "PDF", "html": "HTML"}


def compact(result):
    article = result.article
    heading = (article.title + (f" · DOI {article.doi}" if article.doi else "")) if article else ""
    if result.artifact:
        item = result.artifact
        return (f"{heading}\n{FORMAT_LABEL[item.format]}, {VERSION_LABEL[item.version]} · "
                f"{', '.join(item.discovered_via)}\n{item.path}")
    if result.status == "ambiguous":
        return "Выберите публикацию:\n" + "\n".join(
            f"{c.article.title or c.article.doi} · {', '.join(c.article.authors[:3])}"
            f" · {c.article.year or 'год неизвестен'} · {c.article.journal or 'источник не указан'} · {c.candidate_id}"
            for c in result.candidates
        )
    summary = {"resolved": "", "metadata_only": "Подходящий полный текст не найден.",
               "incomplete": "Поиск завершён частично. Его можно повторить.",
               "not_found": "Публикация не найдена."}[result.status]
    if any(action.kind == "repeat_search" for action in result.next_actions):
        summary = "Срок действия выбора истёк. Повторите поиск."
    return "\n".join(line for line in (heading, summary, article.landing_url if article else None) if line)


def fetch_tool():
    schema = FetchArgs.model_json_schema()
    schema["oneOf"] = [
        {"required": ["query"], "properties": {"query": {"not": {"type": "null"}},
                                               "candidate_id": {"type": "null"}}},
        {"required": ["candidate_id"], "properties": {"candidate_id": {"type": "string"},
                                                      "query": {"type": "null"}}},
    ]
    return types.Tool(
        name="fetch_paper",
        description="Найти статью по идентификатору или библиографии и сохранить проверенный полный текст.",
        input_schema=schema,
        output_schema=PaperResult.model_json_schema(),
        annotations=types.ToolAnnotations(read_only_hint=False, destructive_hint=False,
                                           idempotent_hint=True, open_world_hint=True),
    )


def make_server(service):
    tool = fetch_tool()

    async def list_tools(context, params):
        return types.ListToolsResult(tools=[tool])

    async def call_tool(context, params):
        if params.name != tool.name:
            raise MCPError(types.INVALID_PARAMS, "Неизвестный инструмент")
        try:
            args = FetchArgs.model_validate(params.arguments or {})
            result = await service.fetch(args)
        except ValidationError as exc:
            paths = sorted({".".join(str(piece) for piece in e["loc"]) for e in exc.errors()} - {""})
            message = "Некорректные аргументы" + (f" ({', '.join(paths)})" if paths else "")
            raise MCPError(types.INVALID_PARAMS, message) from None
        except ValueError as exc:
            raise MCPError(types.INVALID_PARAMS, str(exc)) from None
        return types.CallToolResult(content=[types.TextContent(type="text", text=compact(result))],
                                    structured_content=result.model_dump(mode="json"))

    return Server("paper-fetch-mcp", version="0.1.0", on_list_tools=list_tools, on_call_tool=call_tool,
                  get_tool_input_schema={tool.name: tool.input_schema}.get)


async def serve(service):
    server = make_server(service)
    try:
        async with stdio_server() as (reader, writer):
            await server.run(reader, writer, server.create_initialization_options())
    finally:
        await service.close()


def main():
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.CRITICAL)
    logging.getLogger("httpcore").setLevel(logging.CRITICAL)
    try:
        settings = Settings.from_env()
    except (OSError, ValueError):
        print("Invalid PAPER_FETCH configuration", file=sys.stderr)
        raise SystemExit(2) from None
    asyncio.run(serve(PaperService(settings)))


if __name__ == "__main__":
    main()
