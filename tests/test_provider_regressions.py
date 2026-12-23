"""Cases in which a provider crashed, or left out what it should have found."""

from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import pytest
import wotbot_discovery_edc_v3 as edc
import wotbot_discovery_toolhive as toolhive
from wotbot.discovery.errors import SourceProtocolError
from wotbot.discovery.http import BoundedHttpClient, HttpPayload
from wotbot.discovery.models import SourceDefinition
from wotbot.discovery.providers.public import resolve_public_source
from wotbot.discovery.registry import PROVIDERS
from wotbot.discovery.search import prepare_search_intent
from wotbot_discovery_dcat import lookup_queries
from wotbot_discovery_openapi import collect_operations, select_security


@pytest.fixture
def anyio_backend():
    return "asyncio"


def source(provider, **config):
    return SourceDefinition(
        id="s",
        external_id="s",
        provider=provider,
        title="t",
        config=config,
        network_access="private",
    )


async def titles(definition, query):
    found = await PROVIDERS[definition.provider].search(
        definition, prepare_search_intent(query, definition), 5
    )
    return [candidate.title for candidate in found]


@pytest.mark.anyio
@pytest.mark.parametrize("path", ["/", "/catalog.ttl"])
async def test_a_site_answering_every_path_with_a_page_is_not_detected(path):
    async def page(self, method, url, **kwargs):
        body = b"<!doctype html><html><head><meta charset=utf-8></head><body><br></body></html>"
        return HttpPayload(url=url, status=200, content_type="text/html", body=body, headers={})

    with patch.object(BoundedHttpClient, "request", page):
        found, evidence, supported = await resolve_public_source("https://app.example" + path)
    assert found is None and not supported
    assert any("DCAT probe failed" in note for note in evidence)


def operations(operation, *, common=(), security=None):
    document = {
        "openapi": "3.0.0",
        "info": {"title": "t", "version": "1"},
        "components": {"securitySchemes": {"key": {"type": "apiKey", "in": "header", "name": "X"}}},
        "paths": {
            "/x": {
                "parameters": list(common),
                "get": {"responses": {"200": {"description": "ok"}}, **operation},
            }
        },
    }
    if security is not None:
        document["security"] = security
    selected, _definitions, warnings = select_security(document)
    found, skipped = collect_operations(document, selected)
    return found, (*warnings, *skipped)


def test_an_operation_parameter_replaces_the_one_of_its_path():
    def parameter(name, kind, required):
        return {"name": name, "in": "query", "required": required, "schema": {"type": kind}}

    (operation,), _warnings = operations(
        {"parameters": [parameter("q", "integer", True)]},
        common=[parameter("q", "string", False), parameter("kept", "string", False)],
    )
    assert [(p["name"], p["schema"]["type"], p["required"]) for p in operation.parameters] == [
        ("q", "integer", True),
        ("kept", "string", False),
    ]


@pytest.mark.parametrize(
    ("own", "inherited", "expected"),
    [
        ([{}], [{"key": []}], "nosec_sc"),
        (None, [{}], "nosec_sc"),
        ([{"other": []}, {}], [{"key": []}], "nosec_sc"),
        # With a credential where the API takes one.
        ([{}, {"key": []}], [{"key": []}], "key"),
        # Never without one where the API asks for it.
        ([{"other": []}], [{"key": []}], None),
    ],
)
def test_an_empty_security_requirement_allows_anonymous_access(own, inherited, expected):
    found, warnings = operations({} if own is None else {"security": own}, security=inherited)
    if expected is None:
        assert found == []
        return
    (operation,) = found
    assert (operation.security_name == "nosec_sc") == (expected == "nosec_sc")
    assert not any("Compound" in warning for warning in warnings)


@pytest.mark.anyio
@pytest.mark.parametrize("honours_offset", [True, False])
async def test_edc_search_reads_the_whole_catalog(honours_offset):
    assets = [
        {
            "@id": str(i),
            "name": "rainfall" if i == 130 else f"thing {i}",
            "odrl:hasPolicy": {"@id": "p"},
        }
        for i in range(140)
    ]
    offsets = []

    async def catalog(method, url, *, body, **kwargs):
        query = body["querySpec"]
        offsets.append(query["offset"])
        start = query["offset"] if honours_offset else 0
        return {"dcat:dataset": assets[start : start + query["limit"]]}

    with patch.object(edc, "source_json", catalog):
        found = await titles(
            source(
                "edc-v3",
                management_url="http://m.example",
                counter_party_address="http://c.example",
            ),
            "rainfall",
        )
    assert found == (["rainfall"] if honours_offset else [])
    assert offsets == ([0, 50, 100] if honours_offset else [0, 50])


@pytest.mark.anyio
async def test_toolhive_leaves_out_only_the_workload_on_another_host():
    def workload(name, host):
        return {"name": name, "status": "running", "url": f"http://{host}:1/mcp"}

    definition = source(
        "toolhive", url="http://t.example", reported_host="127.0.0.1", runtime_host="tools.internal"
    )
    foreign = workload("weather elsewhere", "10.0.0.9")

    async def listing(*args, **kwargs):
        return workloads

    with patch.object(toolhive, "source_json", listing):
        workloads = [foreign, workload("weather", "127.0.0.1")]
        assert await titles(definition, "weather") == ["weather"]
        workloads = [foreign]
        with pytest.raises(SourceProtocolError, match="reported host"):
            await titles(definition, "weather")


class Portal:
    """A DCAT portal with 1,200 datasets in pages of 100, 20 of them about water."""

    def __init__(self, *, searchable=True, host="https://pages.example", lookup=str):
        self.searchable, self.host, self.requests = searchable, host, []
        self.lookup = lookup

    async def request(self, client, method, url, *, headers=None, **kwargs):
        self.requests.append((url, headers))
        query = {name: values[0] for name, values in parse_qs(urlparse(url).query).items()}
        wanted = query.get("q", "").strip('"').casefold() if self.searchable else ""
        ids = [
            i
            for i in range(1200)
            if not wanted
            or wanted == str(self.lookup(i)).casefold()
            or (i % 60 == 59 and wanted in {"wasser", "hidden"})
            or wanted == "strassen"
        ]
        page = int(query.get("page", 1))
        parts = [
            f"""<dcat:Dataset rdf:about="https://data.example/{i}">
            <dct:title xml:lang="en">{"Water" if i % 60 == 59 else "Roads"} {i}</dct:title>
            <dct:title xml:lang="de">{"Wasser" if i % 60 == 59 else "Strassen"} {i}</dct:title>
            <dcat:distribution><dcat:Distribution rdf:about="https://data.example/{i}/csv">
            <dcat:downloadURL rdf:resource="https://data.example/{i}.csv"/>
            </dcat:Distribution></dcat:distribution></dcat:Dataset>"""
            for i in ids[(page - 1) * 100 : page * 100]
        ]
        if page * 100 < len(ids):
            search = f"q={wanted}&amp;" if wanted else ""
            parts.append(
                f"""<hydra:PagedCollection rdf:about="{self.host}/api/catalog.rdf">
                <hydra:next>{self.host}/api/catalog.rdf?{search}page={page + 1}</hydra:next>
                </hydra:PagedCollection>"""
            )
        body = f"""<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"
            xmlns:dcat="http://www.w3.org/ns/dcat#" xmlns:dct="http://purl.org/dc/terms/"
            xmlns:hydra="http://www.w3.org/ns/hydra/core#">{"".join(parts)}</rdf:RDF>"""
        return HttpPayload(url, 200, "application/rdf+xml", body.encode(), {})

    def patched(self):
        async def request(client, method, url, **kwargs):
            return await self.request(client, method, url, **kwargs)

        return patch.object(BoundedHttpClient, "request", request)


DCAT = source("dcat", url="https://portal.example/catalog.rdf")


@pytest.mark.anyio
@pytest.mark.parametrize("query", ["Wasser", "zzz Wasser", "hidden"])
async def test_a_paged_dcat_catalog_is_searched_by_its_portal(query):
    portal = Portal()
    with portal.patched():
        found = await titles(DCAT, query)
    # "hidden" is a word only the portal knows, such as from its own index.
    assert len(found) == 5 and all(title.startswith("Water") for title in found)
    assert len(portal.requests) <= 4
    assert portal.requests[1][0].startswith("https://pages.example/api/catalog.rdf?q=")


@pytest.mark.anyio
async def test_a_paged_dcat_catalog_without_search_is_read_up_to_a_limit(caplog):
    portal = Portal(searchable=False)
    with portal.patched():
        # Named in German, while the title shown is the English one.
        found = await titles(DCAT, "Wasser 959")
    assert found[0] == "Water 959"
    assert len(portal.requests) == 11  # The first page, the query, nine more pages.
    assert "read only 10 pages" in caplog.text


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("searchable", "lookup", "requests"),
    [
        (True, str, 2),
        (True, lambda i: f'id:"{i}', 3),
        (True, lambda i: f"https://data.example/{i}", 4),
        (True, lambda i: f"Water {i}", 5),
        (False, str, 11),
    ],
    ids=["name", "ckan-id", "uri", "title", "unsearchable"],
)
async def test_a_dataset_beyond_the_first_page_can_be_downloaded(searchable, lookup, requests):
    async def resource(number):
        external_id = f"https://data.example/{number}"
        (found,) = [
            candidate
            for candidate in await PROVIDERS["dcat"].search(
                DCAT, prepare_search_intent(f"Wasser {number}", DCAT), 50
            )
            if candidate.external_id == external_id
        ]
        return external_id, found.payload["resources"][0]["id"]

    portal = Portal(searchable=searchable, lookup=lookup)
    with portal.patched():
        external_id, resource_id = await resource(959)
        portal.requests.clear()
        record, _ttl = await PROVIDERS["dcat"].acquire(
            DCAT, external_id=external_id, title="Water 959", resource_id=resource_id
        )
        assert record.endpoint == "https://data.example/959.csv"
        assert len(portal.requests) == requests
        with pytest.raises(SourceProtocolError, match="no longer available"):
            await PROVIDERS["dcat"].acquire(
                DCAT, external_id="https://data.example/gone", title="x", resource_id=resource_id
            )


@pytest.mark.anyio
async def test_a_dcat_credential_stays_with_its_origin():
    definition = SourceDefinition(
        id="s",
        external_id="s",
        provider="dcat",
        title="t",
        config={"url": "https://portal.example/catalog.rdf"},
        network_access="private",
        security_scheme="bearer",
        credential={"token": "secret"},
    )
    portal = Portal(host="https://elsewhere.example")
    with portal.patched():
        assert await titles(definition, "Wasser")
    assert len(portal.requests) > 1
    for url, headers in portal.requests:
        assert url.startswith("https://portal.example/")
        assert headers["Authorization"] == "Bearer secret"


@pytest.mark.anyio
async def test_pages_of_a_public_dcat_catalog_may_not_lead_into_the_private_network():
    public = SourceDefinition(
        id="s", external_id="s", provider="dcat", title="t", config=DCAT.config
    )
    portal = Portal()
    modes = set()

    async def request(client, method, url, **kwargs):
        modes.add(client.mode)
        return await portal.request(client, method, url, **kwargs)

    with patch.object(BoundedHttpClient, "request", request):
        await PROVIDERS["dcat"].search(
            public, prepare_search_intent("Wasser", public), 5, public_http=BoundedHttpClient()
        )
    assert len(portal.requests) > 1 and modes == {"public"}


@pytest.mark.anyio
async def test_a_portal_finding_its_newest_datasets_is_not_taken_for_one_without_search():
    portal = Portal()
    with portal.patched():
        assert len(await titles(DCAT, "Strassen")) == 5
    assert len(portal.requests) == 2


def test_a_dataset_is_looked_up_by_everything_portals_index():
    assert lookup_queries("https://data.example/set/a-1/", 'Water "clean", 2026') == [
        '"a-1"',
        'id:"a-1"',
        '"https://data.example/set/a-1/"',
        '"Water  clean , 2026"',
        "Water clean 2026",
    ]
