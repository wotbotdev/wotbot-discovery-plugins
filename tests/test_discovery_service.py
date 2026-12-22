from __future__ import annotations

import json
import unittest
from dataclasses import replace
from unittest.mock import AsyncMock, MagicMock, patch

from wotbot.catalog.models import ThingRecord
from wotbot.core.settings import Settings
from wotbot.discovery.errors import SourceProtocolError
from wotbot.discovery.http import BoundedHttpClient
from wotbot.discovery.models import (
    CandidateDraft,
    CandidateRecord,
    SourceDefinition,
)
from wotbot.discovery.providers.base import (
    credential_headers,
    dataset_document,
    provider_download_action,
)
from wotbot.discovery.registry import PROVIDERS
from wotbot.discovery.search import prepare_search_intent
from wotbot.discovery.service import DiscoveryService
from wotbot.discovery.source_models import SourceRecord
from wotbot_discovery_toolhive import ToolHiveProvider
from wotbot_discovery_udata import resources


def source_record(
    *,
    source_id: str = "urn:wotbot:source:udata:test",
    provider: str = "udata",
    scheme: str = "nosec",
) -> SourceRecord:
    return SourceRecord(
        id=source_id,
        provider=provider,
        external_id="https://data.example",
        title="Regional open data",
        description="National public data catalog",
        tags=["Regional", "open data"],
        config={"url": "https://data.example"},
        network_access="public",
        security_name="source_sc",
        security_scheme=scheme,
    )


def thing_record(
    *,
    source_id: str = "urn:wotbot:source:udata:test",
    provider: str = "udata",
) -> ThingRecord:
    action_name = "download_csv_deadbeef"
    thing_id = "urn:wotbot:external:udata:roads"
    return ThingRecord(
        id=thing_id,
        title="Roads",
        description="Road network",
        tags=[],
        origin_kind="discovery",
        origin_provider=provider,
        origin_external_id="roads",
        origin_source_id=source_id,
        document={
            "id": thing_id,
            "actions": {
                action_name: provider_download_action(
                    thing_id,
                    action_name=action_name,
                    title="Download CSV",
                    description="Roads",
                    resource={"id": "csv", "media_type": "text/csv"},
                )
            },
        },
        document_hash="hash",
    )


class ServiceTestCase(unittest.IsolatedAsyncioTestCase):
    def test_public_request_budget_is_provider_specific(self) -> None:
        service = DiscoveryService(Settings())
        with patch("wotbot.discovery.service.BoundedHttpClient") as client:
            _source, public_http = service._source_runtime(source_record())
            self.assertIs(public_http, client.return_value)
            client.assert_called_once_with(
                mode="public", max_requests=12, max_bytes=4 * 1024 * 1024
            )

            client.reset_mock()
            edc_record = SourceRecord(
                id="urn:wotbot:source:edc-v3:test",
                provider="edc-v3",
                external_id="https://counterparty.example.test/protocol",
                title="Test EDC",
                description="",
                tags=[],
                config={
                    "management_url": "https://management.example.test",
                    "counter_party_address": "https://counterparty.example.test/protocol",
                    "protocol": "dataspace-protocol-http",
                    "api_key_header": "X-Api-Key",
                    "poll_interval_seconds": 2,
                    "poll_timeout_seconds": 120,
                },
                network_access="public",
                security_name="source_sc",
                security_scheme="nosec",
            )
            _source, public_http = service._source_runtime(edc_record)
            self.assertIs(public_http, client.return_value)
            client.assert_called_once_with(mode="public", max_requests=128, max_bytes=1_048_576)

    async def test_udata_response_budget_accepts_large_pages_but_still_limits_reads(self) -> None:
        # Dataset listings include resource histories and other metadata that
        # can exceed the generic public probe's 1 MiB cap on real uData portals.
        for metadata_bytes, accepted in ((2 * 1024 * 1024, True), (4 * 1024 * 1024, False)):
            body = json.dumps(
                {
                    "data": [
                        {
                            "id": "roads",
                            "title": "Road network",
                            "resources": [{"id": "csv", "url": "https://data.example/roads.csv"}],
                            "extras": {"metadata": "x" * metadata_bytes},
                        }
                    ]
                }
            ).encode()
            for declared_length in (len(body), None):
                with self.subTest(metadata_bytes=metadata_bytes, declared_length=declared_length):
                    service = DiscoveryService(Settings())
                    record = source_record()
                    service._candidate_store.put_many = AsyncMock(return_value=["candidate-a"])
                    response = MagicMock(
                        status=200,
                        headers={"Content-Type": "application/json"},
                        content_length=declared_length,
                        url="https://data.example/api/1/datasets/",
                    )
                    session = MagicMock()

                    async def chunks(size, body=body):
                        for offset in range(0, len(body), size):
                            yield body[offset : offset + size]

                    response.content.iter_chunked = chunks
                    with (
                        patch.object(service, "_find_source", return_value=record),
                        patch.object(
                            BoundedHttpClient,
                            "_open",
                            new=AsyncMock(return_value=(session, response)),
                        ) as opened,
                    ):
                        result = await service.discover(
                            source_id=record.id, query="", limit=25, thread_id="thread-a"
                        )
                    attempts = 1 if accepted else 4  # Page sizes 10, 5, 2, then 1.
                    self.assertEqual(opened.await_count, attempts)
                    self.assertEqual(session.__aexit__.await_count, attempts)
                    self.assertEqual(response.__aexit__.await_count, attempts)
                    if accepted:
                        self.assertEqual(result["items"][0]["title"], "Road network")
                        service._candidate_store.put_many.assert_awaited_once()
                    else:
                        self.assertEqual(result["status"], "source_unavailable")
                        service._candidate_store.put_many.assert_not_awaited()

    async def test_onboarding_returns_service_suggestions_for_new_and_existing_datasets(
        self,
    ) -> None:
        service = DiscoveryService(Settings())
        record = source_record()
        source = SourceDefinition(
            id=record.id, provider=record.provider, title=record.title, config=record.config
        )
        suggested_url = "https://api.example/docs"
        for already_exists in (False, True):
            for resource_type in ("documentation", "main"):
                with self.subTest(already_exists=already_exists, resource_type=resource_type):
                    candidate = CandidateRecord.from_draft(
                        CandidateDraft(
                            provider="udata",
                            source_id=record.id,
                            external_id="roads",
                            kind="dataset",
                            title="Roads",
                            payload={
                                "resources": resources(
                                    [
                                        {
                                            "url": suggested_url,
                                            "title": "Road API docs",
                                            "type": resource_type,
                                        }
                                    ]
                                )
                            },
                        ),
                        scope_kind="thread",
                        scope_id="thread-a",
                    )
                    stored = thing_record()
                    # Existing Things may predate the service links in the current candidate.
                    stored = replace(stored, document={"id": stored.id, "title": "Local title"})
                    service._candidate_store.get = AsyncMock(return_value=candidate)
                    with (
                        patch.object(service, "_find_source", return_value=record),
                        patch.object(service, "_source_runtime", return_value=(source, None)),
                        patch.object(
                            service,
                            "_find_existing",
                            return_value=stored if already_exists else None,
                        ),
                        patch(
                            "wotbot.discovery.service.get_session_factory", return_value=MagicMock()
                        ),
                        patch("wotbot.discovery.service.ThingCatalogWriteService") as writer,
                        patch.object(
                            PROVIDERS["udata"],
                            "onboarding_document",
                            wraps=PROVIDERS["udata"].onboarding_document,
                        ) as generate,
                    ):
                        writer.return_value.create_discovered.return_value = (stored, True)
                        result = await service.onboard(
                            candidate_id="candidate", thread_id="thread-a"
                        )

                    self.assertEqual(result["created"], not already_exists)
                    if resource_type == "documentation":
                        self.assertEqual(
                            result["suggested_sources"],
                            [
                                {
                                    "url": suggested_url,
                                    "title": "Road API docs",
                                    "kind": "documentation",
                                }
                            ],
                        )
                    else:
                        self.assertNotIn("suggested_sources", result)
                    if already_exists:
                        generate.assert_not_awaited()
                        writer.assert_not_called()
                        self.assertEqual(stored.document, {"id": stored.id, "title": "Local title"})
                    else:
                        generate.assert_awaited_once()
                        writer.return_value.create_discovered.assert_called_once()
                        written = writer.return_value.create_discovered.call_args.args[0]
                        self.assertNotIn("suggested_sources", written)

    async def test_existing_api_things_report_newer_compiler_as_refreshable(self) -> None:
        service = DiscoveryService(Settings())
        for provider in ("openapi", "edc-v3", "tx-bootstrap"):
            for stored_version in (2, 3):
                with self.subTest(provider=provider, stored_version=stored_version):
                    record = source_record(source_id=f"source-{provider}", provider=provider)
                    source = SourceDefinition(id=record.id, provider=provider, title="API")
                    candidate = CandidateRecord.from_draft(
                        CandidateDraft(
                            provider=provider,
                            source_id=record.id,
                            external_id="api",
                            kind="api-service",
                            title="API",
                            payload={"spec_digest": "same-digest", "compiler_version": 3},
                        ),
                        scope_kind="thread",
                        scope_id="thread-a",
                    )
                    existing = thing_record(source_id=record.id, provider=provider)
                    existing.document["wotbot:generation"] = {
                        "provider": provider,
                        "specificationDigest": "same-digest",
                        "compilerVersion": stored_version,
                    }
                    with (
                        patch.object(service, "_find_existing", return_value=existing),
                        patch.object(PROVIDERS[provider], "onboarding_document") as generate,
                    ):
                        result = await service._onboard_resource(
                            source_record=record, source=source, candidate=candidate
                        )

                    self.assertFalse(result["created"])
                    self.assertEqual(result["refresh_available"], stored_version == 2)
                    self.assertNotIn("suggested_sources", result)
                    generate.assert_not_awaited()


class ProviderTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_toolhive_rewrites_only_the_reported_host(self) -> None:
        source = SourceDefinition(
            id="source-a",
            provider="toolhive",
            title="Local",
            network_access="private",
            config={
                "url": "http://toolhive:8080",
                "reported_host": "127.0.0.1",
                "runtime_host": "host.docker.internal",
            },
        )
        with patch(
            "wotbot_discovery_toolhive.source_json",
            new=AsyncMock(
                return_value={
                    "workloads": [
                        {
                            "name": "files",
                            "status": "running",
                            "url": "http://127.0.0.1:41100/mcp",
                        },
                        {
                            "name": "stopped",
                            "status": "stopped",
                            "url": "http://127.0.0.1:41101/mcp",
                        },
                    ]
                }
            ),
        ):
            results = await ToolHiveProvider().search(
                source,
                prepare_search_intent("everything", source),
                10,
            )
        self.assertEqual(len(results), 1)
        self.assertEqual(
            results[0].payload["endpoint"],
            "mcp+http://host.docker.internal:41100/mcp",
        )

    def test_public_toolhive_cannot_pivot_to_an_unrelated_runtime_host(self) -> None:
        source = SourceDefinition(
            id="source-a",
            provider="toolhive",
            title="Public ToolHive",
            network_access="public",
            config={
                "url": "https://registry.example.test",
                "reported_host": "127.0.0.1",
                "runtime_host": "169.254.169.254",
            },
        )
        with self.assertRaisesRegex(SourceProtocolError, "must match its registry host"):
            ToolHiveProvider.runtime_endpoint(source, "http://127.0.0.1:41100/mcp")

    def test_toolhive_rejects_an_endpoint_from_an_unrelated_reported_host(self) -> None:
        source = SourceDefinition(
            id="source-a",
            provider="toolhive",
            title="Local",
            network_access="private",
            config={
                "url": "http://toolhive:8080",
                "reported_host": "127.0.0.1",
                "runtime_host": "host.docker.internal",
            },
        )
        with self.assertRaisesRegex(SourceProtocolError, "configured reported host"):
            ToolHiveProvider.runtime_endpoint(source, "http://169.254.169.254/mcp")

    def test_dataset_td_has_descriptive_distribution_actions_without_source_link(self) -> None:
        candidate = CandidateDraft(
            provider="udata",
            source_id="source-a",
            external_id="roads",
            kind="dataset",
            title="Roads",
            summary="Road network",
        )
        document = dataset_document(
            candidate,
            [
                {
                    "id": "csv",
                    "title": "Road network CSV",
                    "description": "Latest road geometry",
                    "format": "CSV",
                    "media_type": "text/csv",
                }
            ],
        )
        action = next(iter(document["actions"].values()))
        self.assertEqual(action["title"], "Download Road network CSV")
        self.assertEqual(action["wotbot:format"], "CSV")
        self.assertNotIn("wotbot:source", json.dumps(document))

    def test_provider_schemas_and_credential_headers_remain_secret_free(self) -> None:
        self.assertEqual(
            set(PROVIDERS),
            {
                "udata",
                "dcat",
                "toolhive",
                "edc-v3",
                "tx-bootstrap",
                "openapi",
                "wot-tdd",
                "sensorthings",
            },
        )
        schema = PROVIDERS["edc-v3"].registration_schema()
        self.assertEqual(schema["default_security_scheme"], "apikey")
        self.assertEqual(
            PROVIDERS["tx-bootstrap"].registration_schema()["default_security_scheme"],
            "bearer",
        )
        self.assertNotIn("secret", json.dumps(schema).casefold())
        source = SourceDefinition(
            id="source",
            provider="udata",
            title="Source",
            security_scheme="apikey",
            config={"api_key_header": "X-Catalog-Key"},
            credential={"apiKey": "secret"},
        )
        self.assertEqual(credential_headers(source), {"X-Catalog-Key": "secret"})

    async def test_udata_query_preparation_keeps_concise_provider_terms(self) -> None:
        source = SourceDefinition(
            id="source-a",
            provider="udata",
            title="Regional open data",
            tags=("Regional",),
        )
        intent = prepare_search_intent(
            "WeatherService weather observations and forecasts Regional temperature precipitation",
            source,
        )
        self.assertNotIn("Regional", intent.terms)
        self.assertIn("WeatherService", intent.terms)
