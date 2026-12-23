"""DCAT: datasets described by one RDF catalog document.

Expects a single RDF document at the configured URL, parsed as Turtle when the
response is ``text/turtle`` or the URL ends in ``.ttl``, and as RDF/XML
otherwise. Datasets are the subjects typed ``dcat:Dataset``; distributions come
from ``dcat:distribution``, taking ``dcat:downloadURL`` and falling back to
``dcat:accessURL``.

Configuration
    ``url``
        The catalog document itself, not the portal. Required.
    ``portal_url``
        The human-facing page to link back to. Optional.

A catalog that is one static file is fetched whole, bounded at 8 MiB, and ranked
in this process. One past that bound is refused rather than truncated.

Large portals serve their catalog in pages instead, linked by ``hydra:next``, and
often hold far more datasets than can be fetched for one search (opendata.swiss
over 16,000). The query then goes to the portal as ``q`` on the address of its
pages, which CKAN and uData understand. Whether a portal does shows in its answer:
one that ignores ``q`` returns its first page again. From such a portal, up to
``_MAX_PAGES`` pages are read and ranked here, and a warning is logged if there
are more.

Distributions whose URL is not plain HTTP(S), or which carry embedded
credentials, are dropped. Resource ids are derived from the distribution URL,
so acquisition looks the dataset URI up in the current catalog, in a paged one by
asking the portal for it, and re-resolves the resource id; a dataset that left the
catalog fails rather than resolving to a stale distribution.

Detection is the last probe tried: it guesses catalog URLs from homepage links
and then ``/catalog.rdf``, and accepts any document rdflib can parse, so it is
deliberately ordered behind every more specific provider. There is no refresh.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import AsyncIterator
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse

from rdflib import Graph, Namespace, URIRef
from rdflib.namespace import DCAT, DCTERMS, RDF
from wotbot.discovery.detection import DetectionContext, origin
from wotbot.discovery.errors import (
    ProviderError,
    SourceAuthenticationError,
    SourceProtocolError,
    SourceUnavailableError,
)
from wotbot.discovery.http import BoundedHttpClient
from wotbot.discovery.models import (
    CandidateDraft,
    DownloadRecord,
    OnboardingResult,
    ProviderConfigSpec,
    SearchIntent,
    SourceDefinition,
)
from wotbot.discovery.providers.base import (
    DiscoveryProvider,
    OnboardingRuntime,
    credential_headers,
    dataset_document,
    is_http_endpoint,
    source_client,
    stable_resource_id,
    text,
)
from wotbot.discovery.search import prepare_search_intent, rank_candidates

# The whole catalog is parsed in memory, so this bound decides which catalogs
# this provider can serve at all. It was 1 MiB, which measurement showed
# rejects real national catalogs -- opendata.swiss alone is ~1.6 MiB -- leaving
# the provider with effectively no real-world coverage. 8 MiB is still well
# inside what rdflib parses comfortably; a catalog past it belongs behind a
# queryable API rather than a static document.
_MAX_CATALOG_BYTES = 8 * 1024 * 1024
_MAX_PAGES = 10
_MAX_QUERIES = 4
_HYDRA = Namespace("http://www.w3.org/ns/hydra/core#")
_WORDS = re.compile(r"[^\W_]+")

logger = logging.getLogger(__name__)


def next_page(source: SourceDefinition, graph: Graph) -> str | None:
    """The address of the next page, if the document is one page of a catalog."""
    # Older portals still use the draft name, nextPage.
    links = (*graph.objects(None, _HYDRA.next), *graph.objects(None, _HYDRA.nextPage))
    url = next((str(link) for link in links), "")
    if not is_http_endpoint(url):
        return None
    if credential_headers(source):
        # The credential is only for the registered origin. A portal behind a proxy
        # may also name itself differently here.
        link = urlparse(url)
        url = origin(str(source.get("url"))) + link.path + (f"?{link.query}" if link.query else "")
    return url


def same_page(source: SourceDefinition, one: Graph, other: Graph) -> bool:
    """Whether a portal answered a query with its first page, and so ignores queries.

    The newest datasets can also be what it found. Then its next page has the query.
    """
    return next_page(source, one) == next_page(source, other) and (
        set(one.subjects(RDF.type, DCAT.Dataset)) == set(other.subjects(RDF.type, DCAT.Dataset))
    )


def query_url(page_url: str, query: str) -> str:
    """The first page of what a portal finds, from the address of any of its pages."""
    parsed = urlparse(page_url)
    kept = [(name, value) for name, value in parse_qsl(parsed.query) if name not in {"q", "page"}]
    return parsed._replace(query=urlencode([*kept, ("q", query)])).geturl()


def lookup_queries(uri: str, title: str) -> list[str]:
    """What finds one dataset again. Portals differ in which of these they index."""
    name = uri.rstrip("/#").rsplit("/", 1)[-1]
    quoted = [f'"{value}"' for value in (name, uri, title.replace('"', " ").strip()) if value]
    # CKAN's own ID, which finds it even if the Thing was renamed.
    words = " ".join(_WORDS.findall(title))  # uData knows no phrases.
    queries = (quoted[0], f"id:{quoted[0]}", *quoted[1:], words)
    return [query for query in dict.fromkeys(queries) if query]


def portal_queries(intent: SearchIntent) -> list[str]:
    """All words first, then single terms for portals that require every word."""
    queries = (
        " ".join(_WORDS.findall(term)) for term in (" ".join(intent.keywords), *intent.terms)
    )
    return [query for query in dict.fromkeys(queries) if query][:_MAX_QUERIES]


def graph_resources(graph: Graph, dataset: Any, *, limit: int = 20) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for distribution in graph.objects(dataset, DCAT.distribution):
        href = next(iter(graph.objects(distribution, DCAT.downloadURL)), None)
        href = href or next(iter(graph.objects(distribution, DCAT.accessURL)), None)
        if not isinstance(href, URIRef):
            continue
        url = str(href)
        parsed = urlparse(url)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username
            or parsed.password
        ):
            continue
        media_type = text(next(iter(graph.objects(distribution, DCAT.mediaType)), ""))
        format_name = text(next(iter(graph.objects(distribution, DCTERMS.format)), ""))
        title = text(next(iter(graph.objects(distribution, DCTERMS.title)), "")) or "Distribution"
        description = text(next(iter(graph.objects(distribution, DCTERMS.description)), ""))
        modified = text(next(iter(graph.objects(distribution, DCTERMS.modified)), ""))
        descriptor: dict[str, Any] = {
            "id": stable_resource_id(url),
            "title": title[:200],
            "description": description[:1000],
            "url": url,
            "media_type": media_type[:200],
            "format": format_name[:100],
            "filename": PurePosixPath(parsed.path).name[:200] or "download",
            "modified": modified[:100],
        }
        raw_size = next(iter(graph.objects(distribution, DCAT.byteSize)), None)
        try:
            if raw_size is not None and int(str(raw_size)) >= 0:
                descriptor["size_bytes"] = int(str(raw_size))
        except ValueError:
            pass
        results.append(descriptor)
        if len(results) >= limit:
            break
    return results


class DcatProvider(DiscoveryProvider):
    name = "dcat"
    capabilities = ("detect", "search", "onboard")
    detect_priority = 60
    public_max_bytes = _MAX_CATALOG_BYTES
    config = ProviderConfigSpec(
        fields=frozenset({"url", "portal_url"}),
        url_fields=("url",),
        optional_url_fields=("portal_url",),
        title="DCAT catalog",
    )

    async def inspect_public(self, context: DetectionContext) -> SourceDefinition | None:
        homepage = await context.homepage()
        if not homepage.ok:
            return None
        guesses = [
            link
            for link in homepage.links
            if re.search(r"(catalog|dcat).*(rdf|xml|ttl)|\.(rdf|ttl)$", link, re.IGNORECASE)
        ]
        guesses.append(f"{homepage.root}/catalog.rdf")
        for catalog_url in list(dict.fromkeys(guesses))[:3]:
            if origin(catalog_url) != homepage.root:
                continue
            source = SourceDefinition(
                id=catalog_url,
                external_id=catalog_url,
                provider=self.name,
                config={"url": catalog_url, "portal_url": homepage.payload.url},
                **homepage.metadata(),  # type: ignore[arg-type]
            )
            try:
                await self.search(
                    source, prepare_search_intent("", source), 1, public_http=context.http
                )
            except ProviderError as exc:
                context.note(f"DCAT probe failed at {catalog_url}: {exc}")
                continue
            context.note(f"Detected a DCAT catalog at {catalog_url}")
            return source
        return None

    async def _graph(
        self,
        source: SourceDefinition,
        *,
        public_http: BoundedHttpClient | None,
        url: str = "",
    ) -> Graph:
        """The catalog document, or the page of it at ``url``."""
        source_url = url or str(source.get("url"))
        if url:
            # Portals put these pages together on request, which can take long. Their
            # number is limited by the callers; the network policy is the source's.
            client = source_client(source, max_bytes=_MAX_CATALOG_BYTES, timeout_seconds=30)
        else:
            client = public_http or source_client(source, max_bytes=_MAX_CATALOG_BYTES)
        secrets = credential_headers(source)
        response = await client.get(
            source_url,
            headers={"Accept": "application/rdf+xml,text/turtle", **secrets},
            max_bytes=_MAX_CATALOG_BYTES,
            credentialed=bool(secrets),
        )
        if response.status in {401, 403}:
            raise SourceAuthenticationError(f"DCAT source '{source.id}' rejected its credential")
        if response.status < 200 or response.status >= 300:
            raise SourceUnavailableError(f"DCAT catalog returned HTTP {response.status}")
        turtle = "turtle" in response.content_type or urlparse(source_url).path.endswith(".ttl")
        graph = Graph()
        try:
            # In a thread, as a large document takes seconds.
            await asyncio.to_thread(
                graph.parse,
                data=response.body,
                format="turtle" if turtle else "xml",
                publicID=source_url,
            )
        except Exception as exc:
            # Many sites answer any path with a web page. rdflib's parsers share no
            # error type: the XML one raises SAXException, the Turtle one SyntaxError.
            raise SourceProtocolError(f"DCAT source '{source.id}' is not valid RDF") from exc
        return graph

    async def _following_pages(
        self,
        source: SourceDefinition,
        first: Graph,
        *,
        public_http: BoundedHttpClient | None,
    ) -> AsyncIterator[Graph]:
        """The pages after ``first``, for a portal that cannot be queried."""
        graph = first
        seen: set[str] = set()
        while (url := next_page(source, graph)) and url not in seen:
            if len(seen) == _MAX_PAGES - 1:
                logger.warning("DCAT source %s: read only %d pages", source.id, _MAX_PAGES)
                return
            seen.add(url)
            graph = await self._graph(source, public_http=public_http, url=url)
            yield graph

    async def search(
        self,
        source: SourceDefinition,
        intent: SearchIntent,
        limit: int,
        *,
        public_http: BoundedHttpClient | None = None,
    ) -> list[CandidateDraft]:
        first = await self._graph(source, public_http=public_http)
        candidates = self._candidates(source, first)
        page_url = next_page(source, first)
        # Whether the portal selected the candidates, which it may do by words that
        # are not in the metadata read here.
        selected = False
        if page_url and intent.terms:
            first_page = candidates
            candidates = {}
            for query in portal_queries(intent):
                graph = await self._graph(
                    source, public_http=public_http, url=query_url(page_url, query)
                )
                found = self._candidates(source, graph)
                selected = not same_page(source, first, graph)
                if not selected:
                    candidates = first_page
                    async for page in self._following_pages(source, first, public_http=public_http):
                        candidates = {**self._candidates(source, page), **candidates}
                    break
                candidates = {**found, **candidates}
                if len(candidates) >= limit:
                    break
        return rank_candidates(intent, candidates.values(), limit=limit, require_match=not selected)

    def _candidates(
        self, source: SourceDefinition, graph: Graph
    ) -> dict[str, tuple[CandidateDraft, str]]:
        """The datasets of one document by URI, each with the text it is ranked by."""
        candidates: dict[str, tuple[CandidateDraft, str]] = {}
        for dataset in graph.subjects(RDF.type, DCAT.Dataset):
            # Portals describe a dataset in several languages; any may be searched in.
            titles = [text(value) for value in graph.objects(dataset, DCTERMS.title)]
            summaries = [text(value) for value in graph.objects(dataset, DCTERMS.description)]
            descriptors = graph_resources(graph, dataset)
            candidate = CandidateDraft(
                provider=self.name,
                source_id=source.id,
                external_id=str(dataset),
                kind="dataset",
                title=next(iter(titles), "") or str(dataset),
                summary=next(iter(summaries), ""),
                links=tuple(
                    {
                        "title": item["title"],
                        "url": item["url"],
                        "media_type": item["media_type"],
                    }
                    for item in descriptors[:6]
                ),
                payload={"resources": descriptors},
            )
            keywords = [text(value) for value in graph.objects(dataset, DCAT.keyword)]
            publishers = [text(value) for value in graph.objects(dataset, DCTERMS.publisher)]
            distributions = [
                f"{item['title']} {item['description']} {item['format']}" for item in descriptors
            ]
            candidates[str(dataset)] = (
                candidate,
                " ".join(
                    [str(dataset), *titles, *summaries, *keywords, *publishers, *distributions]
                ),
            )
        return candidates

    async def _graph_with(
        self,
        source: SourceDefinition,
        dataset: URIRef,
        *,
        title: str,
        public_http: BoundedHttpClient | None,
    ) -> Graph:
        """The catalog document, or the page of it, that describes the dataset."""

        def describes(graph: Graph) -> bool:
            return (dataset, RDF.type, DCAT.Dataset) in graph

        first = await self._graph(source, public_http=public_http)
        if describes(first):
            return first
        if page_url := next_page(source, first):
            for query in lookup_queries(str(dataset), title):
                graph = await self._graph(
                    source, public_http=public_http, url=query_url(page_url, query)
                )
                if describes(graph):
                    return graph
                if same_page(source, first, graph):
                    # The portal cannot be queried.
                    async for page in self._following_pages(source, first, public_http=public_http):
                        if describes(page):
                            return page
                    break
        raise SourceProtocolError("The selected DCAT dataset is no longer available")

    async def onboarding_document(
        self,
        source: SourceDefinition,
        candidate: CandidateDraft,
        *,
        runtime: OnboardingRuntime,
    ) -> OnboardingResult:
        del source, runtime
        descriptors = candidate.payload.get("resources")
        return OnboardingResult(
            document=dataset_document(
                candidate,
                [dict(item) for item in descriptors if isinstance(item, dict)]
                if isinstance(descriptors, list)
                else [],
            )
        )

    async def acquire(
        self,
        source: SourceDefinition,
        *,
        external_id: str,
        title: str,
        resource_id: str | None,
        public_http: BoundedHttpClient | None = None,
    ) -> tuple[DownloadRecord, int | None]:
        if not resource_id:
            raise ValueError("resource_id is required")
        dataset = URIRef(external_id)
        graph = await self._graph_with(source, dataset, title=title, public_http=public_http)
        descriptor = next(
            (item for item in graph_resources(graph, dataset) if item["id"] == resource_id),
            None,
        )
        if descriptor is None:
            raise SourceProtocolError("The selected dataset resource is no longer available")
        path_name = PurePosixPath(urlparse(descriptor["url"]).path).name
        fallback = re.sub(r"[^A-Za-z0-9._-]+", "-", title).strip("-") or "download"
        return (
            DownloadRecord(
                endpoint=descriptor["url"],
                public=public_http is not None,
                content_type=descriptor["media_type"] or "application/octet-stream",
                filename=path_name or fallback,
                size_bytes=descriptor.get("size_bytes"),
            ),
            None,
        )
