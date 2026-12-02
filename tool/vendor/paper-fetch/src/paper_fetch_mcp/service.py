import asyncio
import sqlite3
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import ValidationError

from .additional_sources import ADDITIONAL_SOURCES, OpenAlex
from .config import output_directory
from .identity import Query, article_keys, compare, doi_url, merge_articles, parse_query, same_work, stable_hash
from .library import Library
from .models import Action, Alternative, Article, Attempt, Candidate, PaperResult, Relation, SourcesResult, VERSION_ORDER
from .network import Network, RouteError, approved_url, same_main_route
from .providers import SOURCES as EXISTING_SOURCES
from .providers import Context, Source, offer_matches
from .validation import validate


SOURCES = (OpenAlex(), *EXISTING_SOURCES, *ADDITIONAL_SOURCES)


@dataclass
class Search:
    article: Article | None = None
    records: list[Article] = field(default_factory=list)
    attempts: list[Attempt] = field(default_factory=list)
    alternatives: list[Alternative] = field(default_factory=list)
    seen: dict[tuple[str, str], RouteError | None] = field(default_factory=dict)
    temporary: bool = False

    def issue(self, name, error):
        self.temporary |= error.temporary
        self.attempts.append(Attempt(source=name, outcome=error.outcome, detail=error.detail))

    def alternative(self, alternative):
        if alternative not in self.alternatives:
            self.alternatives.append(alternative)


class PaperService:
    def __init__(self, settings, *, sources: tuple[Source, ...] = SOURCES, transport=None):
        self.settings = settings
        self.sources = sources
        self.network = Network(settings.max_bytes, transport)
        self.library = Library(settings.library, settings.negative_ttl)
        self.candidates: dict[str, tuple[float, Article]] = {}
        self.locks: dict[tuple[Path, str], tuple[asyncio.Lock, int]] = {}

    async def close(self):
        await self.network.close()

    def list_sources(self, args):
        infos = [s.info(i, self.settings) for i, s in enumerate(self.sources, 1)]
        return SourcesResult(sources=[info for info in infos if (not args.role or args.role == info.role)
                                      and (not args.state or args.state == info.state)])

    async def resolve(self, args):
        deadline = time.monotonic() + self.settings.total_timeout
        queries = parse_query(args.query)
        if len(queries) > 1:
            return await self.disambiguate_dois(queries, deadline)
        return await self.search(queries[0], deadline)

    async def fetch(self, args):
        deadline = time.monotonic() + self.settings.total_timeout
        library = (Library(output_directory(args.output_dir), self.settings.negative_ttl)
                   if args.output_dir else self.library)
        selected = None
        if args.candidate_id:
            self.expire_candidates()
            entry = self.candidates.get(args.candidate_id)
            if not entry:
                return PaperResult(status="not_found", next_actions=[Action(kind="repeat_search")])
            candidate = entry[1]
            selected = candidate if candidate.title else None
            query = Query(doi=candidate.doi, pmid=candidate.pmid, pmcid=candidate.pmcid,
                          arxiv=candidate.archive_ids.get("arxiv"))
            aliases = article_keys(candidate)
        else:
            queries = parse_query(args.query)
            if len(queries) > 1:
                return await self.disambiguate_dois(queries, deadline)
            query = queries[0]
            aliases = [query.exact_key()] if query.exact_key() else []
        query_alias = f"query:{query.cache_key}" if not selected else None
        negative_key = stable_hash(repr((query_alias or tuple(aliases), tuple(args.formats),
                                        tuple(args.accepted_versions), bool(self.settings.email),
                                        bool(self.settings.openalex_api_key), bool(self.settings.core_api_key),
                                        bool(self.settings.semantic_scholar_api_key),
                                        tuple(sorted(self.settings.disabled)), tuple(s.name for s in self.sources))))
        lock_key = (library.root, aliases[0] if aliases else query_alias)
        try:
            async with self.in_flight(lock_key, deadline):
                cached = await asyncio.to_thread(library.find, [*aliases, query_alias], args.formats,
                                                 args.accepted_versions, args.short_description)
                if cached:
                    article, artifact = cached
                    return PaperResult(status="downloaded", article=article, artifact=artifact,
                                       attempts=[Attempt(source="cache", outcome="downloaded")])
                result = await asyncio.to_thread(library.negative, negative_key)
                if result:
                    return result.model_copy(update={"attempts": [Attempt(source="cache", outcome="negative_cache_hit"),
                                                                 *result.attempts]})
                result = await self.search(query, deadline, args, selected, query_alias, library=library)
                try:
                    await asyncio.to_thread(library.remember_negative, negative_key, result)
                except (OSError, sqlite3.Error):
                    result.attempts.append(Attempt(source="cache", outcome="storage_error"))
                return result
        except TimeoutError:
            return PaperResult(status="incomplete", article=selected, next_actions=[Action(kind="retry")],
                               attempts=[Attempt(source="search", outcome="deadline")])
        except (OSError, sqlite3.Error):
            return PaperResult(status="incomplete", article=selected, next_actions=[Action(kind="retry")],
                               attempts=[Attempt(source="library", outcome="storage_error")])

    @asynccontextmanager
    async def in_flight(self, key, deadline):
        lock, users = self.locks.get(key, (asyncio.Lock(), 0))
        self.locks[key] = (lock, users + 1)
        try:
            async with asyncio.timeout(max(0, deadline - time.monotonic())):
                await lock.acquire()
            try:
                yield
            finally:
                lock.release()
        finally:
            lock, users = self.locks[key]
            if users == 1:
                del self.locks[key]
            else:
                self.locks[key] = (lock, users - 1)

    async def disambiguate_dois(self, queries, deadline):
        search = Search()
        for query in queries[:5]:
            result = await self.search(query, deadline)
            search.attempts.extend(result.attempts)
            search.records.append(result.article or Article(title="", doi=query.doi, doi_original=query.original_doi,
                                                            landing_url=doi_url(query.doi)))
        candidates = []
        for query, article in zip(queries, search.records):
            candidates.extend(self.make_candidates(query, [article]))
        return PaperResult(status="ambiguous", candidates=candidates, attempts=search.attempts,
                           next_actions=[Action(kind="choose_candidate")])

    async def search(self, query, deadline, args=None, selected=None, query_alias=None, *, library=None):
        state = Search(article=selected)
        library = library or self.library
        for position, source in enumerate(self.sources, 1):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                state.issue("search", RouteError("deadline", temporary=True))
                break
            info = source.info(position, self.settings)
            if info.state != "enabled":
                state.attempts.append(Attempt(source=source.name, outcome=info.state))
                continue
            source_deadline = min(deadline, time.monotonic() + self.settings.source_timeout)
            ctx = Context(query, state.article, self.settings, self.network, source_deadline, args is not None)
            attempt_count = len(state.attempts)
            try:
                async with asyncio.timeout(max(0, source_deadline - time.monotonic())):
                    step = await source.search(ctx)
                    if step.skipped:
                        state.attempts.append(Attempt(source=source.name, outcome="skipped", detail=step.skipped))
                        continue
                    for issue in step.issues:
                        state.issue(source.name, issue)
                    self.consider_records(state, query, step.records)
                    matched = state.article is not None and any(same_work(state.article, r) for r in step.records)
                    if matched:
                        state.attempts.append(Attempt(source=source.name, outcome="matched"))
                    if state.article and not args:
                        return PaperResult(status="resolved", article=state.article, attempts=state.attempts)
                    for alt in step.alternatives:
                        is_global = alt.reason == "not_article" or not alt.doi
                        if is_global or state.article and (alt.doi == state.article.doi or alt.related_doi == state.article.doi):
                            state.alternative(alt)
                            if alt.reason == "access_restricted":
                                state.attempts.append(Attempt(source=source.name, outcome="access_restricted"))
                    if state.article and args:
                        result = await self.download(state, source, step.offers, args, ctx, query_alias, library)
                        if result:
                            return result
                    if len(state.attempts) == attempt_count:
                        state.attempts.append(Attempt(source=source.name, outcome="not_found" if not step.records else "candidates"))
                    elif matched and not step.offers and source.role != "metadata":
                        state.attempts.append(Attempt(source=source.name, outcome="no_eligible_copy"))
            except TimeoutError:
                state.issue(source.name, RouteError("timeout", temporary=True))
            except RouteError as error:
                state.issue(source.name, error)
            except (AttributeError, KeyError, TypeError, ValidationError, ValueError, RecursionError):
                state.issue(source.name, RouteError("invalid_response", "unexpected_provider_data", temporary=True))
        return self.finish(state, query)

    def consider_records(self, state, query, records):
        unresolved = state.article is None
        for record in records:
            if not record.title:
                continue
            if state.article and same_work(state.article, record):
                if not compare(query, record).differing:
                    state.article = merge_articles(state.article, record)
            elif unresolved:
                for i, candidate in enumerate(state.records):
                    if same_work(candidate, record):
                        state.records[i] = merge_articles(candidate, record)
                        break
                else:
                    state.records.append(record)
        if unresolved:
            matches = [match.article for record in state.records if (match := compare(query, record)).strong]
            if len(matches) == 1:
                state.article = matches[0]
                if query.original_doi and state.article.doi == query.doi:
                    state.article = state.article.model_copy(update={"doi_original": query.original_doi})
                if query.citation and query.citation.authors:
                    variants = [*state.article.author_variants, *query.citation.authors]
                    state.article = state.article.model_copy(update={"author_variants": list(dict.fromkeys(variants))})

    async def download(self, state, source, offers, args, ctx, query_alias, library):
        form_order = {form: i for i, form in enumerate(args.formats)}
        ordered = sorted(offers, key=lambda offer: (form_order.get(offer.format, len(form_order)),
                                                    VERSION_ORDER.index(offer.version)))
        for offer in ordered:
            if not offer_matches(offer, state.article):
                continue
            if offer.format not in form_order:
                self.add_offer_alternative(state, source, offer, "format_mismatch")
                state.attempts.append(Attempt(source=source.name, outcome="format_mismatch", available_format=offer.format))
                continue
            if offer.version not in args.accepted_versions and not offer.unknown_version_in_file:
                self.add_offer_alternative(state, source, offer, "version_mismatch")
                state.attempts.append(Attempt(source=source.name, outcome="version_mismatch", available_format=offer.format))
                continue
            try:
                url = approved_url(offer.url, "file", external=True)
            except RouteError as error:
                state.issue(source.name, error)
                self.add_offer_alternative(state, source, offer, "access_restricted")
                continue
            key = (url, offer.format)
            if key in state.seen:
                state.attempts.append(Attempt(source=source.name, outcome="duplicate_url", available_format=offer.format))
                self.add_offer_alternative(state, source, offer, "duplicate_url")
                continue
            try:
                host = urlsplit(url).hostname
                openalex_key = self.settings.openalex_api_key if source.name == "openalex" else None
                auth = None
                if source.name == "core" and host == "api.core.ac.uk" and self.settings.core_api_key:
                    auth = {"Authorization": f"Bearer {self.settings.core_api_key}"}
                response = await ctx.get(url, purpose="file", auth_headers=auth, openalex_key=openalex_key)
            except RouteError as error:
                state.seen[key] = error
                state.issue(source.name, error)
                self.add_offer_alternative(state, source, offer, error.outcome)
                continue
            final_key = (response.url, offer.format)
            try:
                file_offer = offer if same_main_route(url, response.url) else replace(offer, trusted_main=False)
                checked = await asyncio.to_thread(validate, response.body, file_offer, response.url)
                if len(checked.content) > self.settings.max_bytes:
                    raise RouteError("size_limit")
            except RouteError as error:
                state.seen[key] = state.seen[final_key] = error
                state.issue(source.name, error)
                continue
            state.seen[key] = state.seen[final_key] = None
            if checked.version not in args.accepted_versions:
                self.add_offer_alternative(state, source, replace(offer, version=checked.version), "version_mismatch")
                state.attempts.append(Attempt(source=source.name, outcome="version_mismatch", available_format=offer.format))
                continue
            if time.monotonic() >= ctx.deadline:
                raise TimeoutError
            article = state.article
            if offer.related_doi and offer.article.doi and article.doi != offer.article.doi:
                relation = Relation(kind="has-preprint" if checked.version == "preprint" else "has-version",
                                    identifier=offer.article.doi)
                if relation not in article.relations:
                    article = article.model_copy(update={"relations": [*article.relations, relation]})
            try:
                artifact = library.save(article, offer, checked, source.name, response.url,
                                        query_alias, args.short_description)
            except (OSError, sqlite3.Error):
                state.issue("library", RouteError("storage_error", temporary=True))
                return self.finish(state, ctx.query)
            state.attempts.append(Attempt(source=source.name, outcome="downloaded"))
            return PaperResult(status="downloaded", article=article, artifact=artifact, attempts=state.attempts,
                               alternatives=state.alternatives)
        return None

    @staticmethod
    def add_offer_alternative(state, source, offer, reason):
        state.alternative(Alternative(source=source.name, reason=reason,
                                      landing_url=offer.landing_url or offer.article.landing_url,
                                      format=offer.format, version=offer.version, doi=offer.article.doi,
                                      related_doi=offer.related_doi))

    def finish(self, state, query):
        if not state.article:
            candidates = self.make_candidates(query, state.records)
            if candidates:
                return PaperResult(status="ambiguous", candidates=candidates, attempts=state.attempts,
                                   alternatives=state.alternatives, next_actions=[Action(kind="choose_candidate")])
        actions = []
        if state.article and state.article.landing_url:
            actions.append(Action(kind="open_landing", url=state.article.landing_url))
        if any(a.reason == "format_mismatch" for a in state.alternatives):
            actions.append(Action(kind="change_formats"))
        if any(a.reason in {"version_mismatch", "related_preprint"} for a in state.alternatives):
            actions.append(Action(kind="change_versions"))
        if state.temporary:
            actions.append(Action(kind="retry"))
        return PaperResult(status="incomplete" if state.temporary else "metadata_only" if state.article else "not_found",
                           article=state.article, attempts=state.attempts, alternatives=state.alternatives, next_actions=actions)

    def expire_candidates(self):
        now = time.monotonic()
        self.candidates = {key: entry for key, entry in self.candidates.items() if entry[0] > now}

    def make_candidates(self, query, records):
        self.expire_candidates()
        matches = sorted(
            (compare(query, record) for record in records),
            key=lambda match: -match.rank,
        )
        identifiers = {"doi", "pmid", "pmcid", "arxiv"}
        viable = []
        for match in matches:
            matched, differing = set(match.matched), set(match.differing)
            if matched & identifiers:
                viable.append(match)
            elif not differing & {"type", "part"} and (
                "title" in matched or not query.identified and (match.title_similarity >= 0.55 or
                                                                 len(matched - {"year", "volume", "issue"}) >= 2)
            ):
                viable.append(match)
        results = []
        for match in (viable if viable or len(records) != 1 or records[0].title else matches)[:5]:
            candidate_id = "paper_" + stable_hash(article_keys(match.article)[0])[:32]
            self.candidates[candidate_id] = (time.monotonic() + self.settings.candidate_ttl, match.article)
            results.append(Candidate(candidate_id=candidate_id, article=match.article, matched=match.matched,
                                     differing=match.differing, missing=match.missing))
        return results
