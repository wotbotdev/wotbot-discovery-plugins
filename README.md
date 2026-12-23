# WoTBot discovery plugins

These eight Python packages extend WoTBot 0.4.x. Each directory under
[plugins](plugins/) builds its own wheel and declares its own version and
dependencies. All use the `wotbot.discovery.v1` entry point group.

| Provider ID | Source | Automatic detection |
| --- | --- | --- |
| `openapi` | OpenAPI 3.0/3.1 or Swagger 2.0 | Public |
| `dcat` | DCAT catalog in Turtle or RDF/XML | Public |
| `udata` | uData portal | Public |
| `wot-tdd` | WoT Thing Description Directory | Public |
| `sensorthings` | OGC SensorThings API 1.0/1.1 | Public |
| `toolhive` | ToolHive workloads | Public or explicitly private |
| `edc-v3` | EDC v3 Management API | Manual |
| `tx-bootstrap` | Federated participant gateway | Manual |

## Build and enable a selection

Use Python 3.12+ and `uv`. Check out this repository alongside `wotbot`.
Run the following from the plugin repository to prepare the demo selection
for the WoTBot Docker build.

```sh
python3.12 scripts/build.py --out-dir ../wotbot/deploy/discovery-plugins openapi dcat sensorthings
```

Set the following in the WoTBot deployment's `.env` and rebuild its image.

```dotenv
WOTBOT_DISCOVERY_PROVIDERS=openapi,dcat,sensorthings
```

The build script requires a directory without existing wheels, so old
versions cannot accidentally enter a new build. It builds local dependencies
and verifies the notices in every wheel. Selecting `tx-bootstrap` also builds
`edc-v3` and `openapi`. To expose only the gateway set
`WOTBOT_DISCOVERY_PROVIDERS=tx-bootstrap`. The two dependencies supply code
without registering additional sources. Use `all` as a **build** argument
to produce all eight wheels. Activation always uses explicit IDs.

Only install code trusted to run inside WoTBot. The operator controls the
deployment-wide list. Source definitions cannot import Python modules.
After changing the list, recreate the WoTBot API container with the new
environment. The Sources page and `GET /api/discovery/providers` show the
active providers to callers with `sources:manage`. Setting the list to
`none` leaves saved sources and Things in place. Operations that require
an unavailable plugin are blocked until it is enabled again.

## Develop and test

Start with an empty `dist/` and the matching WoTBot 0.4.x checkout.
The test suite loads the actual entry points from all eight installed
wheels and uses scripted responses for external services.

```sh
uv venv --python 3.12
.venv/bin/python scripts/build.py all
uv pip install '../wotbot/apps/wotbot[test]' dist/*.whl
.venv/bin/python -m pytest -q
```

Each provider implements `wotbot.discovery.providers.DiscoveryProvider`.
The plugin's entry point name must equal the provider's stable `name`.
The source configuration schema drives WoTBot's registration dialog.
Implement `search` and `onboarding_document`. Optionally add detection,
lookup by external ID, downloads, API calls and refresh. Use the supplied
bounded HTTP client for public detection. Private probes require both the
`detect_private` capability and the `inspect_private` hook. Keep credentials in the host's source
credential store. Preserve provider IDs, source identity and generated
Thing IDs across compatible releases.

## Onboarding and refresh

Source search results are temporary and scoped to the conversation. Onboarding
one selected result creates one resource Thing linked to its trusted source record:
a dataset Thing for uData/DCAT, an MCP-backed Thing for ToolHive, an asset
Thing for EDC, the unmodified published TD for a TDD entry, or a sensor Thing for
an STA Thing: one property per Datastream reads its latest Observation directly,
one `<datastream>_history` action returns Observations for a `from`/`to`
window, and, when the service advertises an MQTT broker on its own host, one
`<datastream>_observation` event pushes each new Observation to its
subscribers. An OpenAPI source deterministically groups supported operations
and compiles the selected group into ordinary HTTP-backed TD actions; the raw
specification never enters model context. Generated OpenAPI Things can be
regenerated explicitly from their detail page after reviewing a bounded diff.
Searching a DCAT portal that serves its catalog in pages uses the portal's own
search, as offered by CKAN and uData. If it has none, only the first ten pages
are searched. Each downloadable dataset distribution becomes a descriptive,
metadata-rich TD action. EDC assets with valid tx-bootstrap OpenAPI metadata
instead compile up to 30 supported operations into ordinary WoT actions. The
raw specification, deployment servers, and security definitions are not copied
into the Thing; only bounded action and schema data needed for those operations
is retained. Invoking an API action negotiates an EDC transfer, resolves the
endpoint data reference, and calls the acquired endpoint for that invocation.
EDC assets without usable API metadata expose `download_asset`; malformed
metadata also records an onboarding warning. Resource selection, negotiation,
temporary capabilities, and upstream credentials remain inside the provider
binding.

EDC Things can also be regenerated from their source. Refresh detects changes
to the metadata fingerprint, supports transitions between generated API actions
and downloadable assets, and preserves local titles, descriptions, and
manually added affordances.

## Licensing

DFKI's original code is [MIT licensed](LICENSE). See the [project notice](NOTICE.md),
[third-party notices](THIRD_PARTY_NOTICES.md) and [license texts](licenses/).
Each package includes its own copies so it can also be built separately.
When updating licensing material, update the copies in each plugin directory.
The wheel build compares every packaged copy with the repository originals.
CI runs this check on all eight packages without requiring a WoTBot checkout.
The integration tests above use a local checkout of the matching host.
