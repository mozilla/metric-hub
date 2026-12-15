"""MCP server for Mozilla Metric Hub."""

import logging
import os
from typing import Any

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import (
    EmbeddedResource,
    ImageContent,
    TextContent,
    Tool,
)

from .experiments import (
    handle_create_experiment_config,
    handle_generate_config_template,
    handle_get_experiment,
    handle_get_experiment_config,
    handle_list_experiment_configs,
    handle_list_experiments,
)
from .featmon import (
    handle_get_monitored_feature,
    handle_list_monitored_features,
)
from .funnels import (
    handle_build_funnel_url,
    handle_get_glean_event,
    handle_list_glean_event_categories,
    handle_search_glean_events,
)
from .metrics import (
    handle_generate_metric_template,
    handle_get_data_source,
    handle_get_metric,
    handle_get_metric_sql,
    handle_get_segment,
    handle_list_data_sources,
    handle_list_metrics,
    handle_list_platforms,
    handle_list_segments,
    handle_search_metrics,
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = Server("metric-hub")

# Tools that mutate the filesystem. These are only exposed when writes are
# explicitly enabled (local stdio use). The public HTTP deployment leaves writes
# off so anonymous callers cannot create/modify files on the workload.
_WRITE_TOOLS = {"create_experiment_config"}


def _write_enabled() -> bool:
    """Whether write tools are exposed.

    Disabled by default. The local stdio CLI (``cli``) turns it on; the HTTP
    entry point (``cli_http``) leaves it off, keeping the deployed server
    read-only.
    """
    return os.environ.get("METRIC_HUB_MCP_ALLOW_WRITE", "false").strip().lower() in (
        "1",
        "true",
        "yes",
    )


@app.list_tools()
async def list_tools() -> list[Tool]:
    tools = [
        Tool(
            name="list_platforms",
            description="List all available platforms/products that have metric definitions",
            inputSchema={"type": "object", "properties": {}, "required": []},
        ),
        Tool(
            name="list_metrics",
            description="List all metrics for a specific platform",
            inputSchema={
                "type": "object",
                "properties": {
                    "platform": {
                        "type": "string",
                        "description": "Platform name (e.g., 'firefox_desktop', 'fenix', 'ads')",
                    },
                    "category": {
                        "type": "string",
                        "description": "Optional: filter by category (e.g., 'search', 'performance')",
                    },
                },
                "required": ["platform"],
            },
        ),
        Tool(
            name="get_metric",
            description="Get detailed information about a specific metric",
            inputSchema={
                "type": "object",
                "properties": {
                    "platform": {"type": "string", "description": "Platform name"},
                    "metric_name": {
                        "type": "string",
                        "description": "Name of the metric",
                    },
                },
                "required": ["platform", "metric_name"],
            },
        ),
        Tool(
            name="list_data_sources",
            description="List all data sources for a specific platform",
            inputSchema={
                "type": "object",
                "properties": {
                    "platform": {"type": "string", "description": "Platform name"},
                },
                "required": ["platform"],
            },
        ),
        Tool(
            name="get_data_source",
            description="Get detailed information about a specific data source",
            inputSchema={
                "type": "object",
                "properties": {
                    "platform": {"type": "string", "description": "Platform name"},
                    "data_source_name": {
                        "type": "string",
                        "description": "Name of the data source",
                    },
                },
                "required": ["platform", "data_source_name"],
            },
        ),
        Tool(
            name="search_metrics",
            description="Search for metrics across all platforms by name or description",
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Search query"},
                    "platform": {
                        "type": "string",
                        "description": "Optional: limit search to a specific platform",
                    },
                },
                "required": ["query"],
            },
        ),
        Tool(
            name="generate_metric_template",
            description="Generate a template for creating a new metric definition",
            inputSchema={
                "type": "object",
                "properties": {
                    "metric_name": {
                        "type": "string",
                        "description": "Name for the new metric (snake_case)",
                    },
                    "data_source": {
                        "type": "string",
                        "description": "Data source to use",
                    },
                    "metric_type": {
                        "type": "string",
                        "description": "Type of metric: 'simple', 'derived', or 'custom'",
                        "enum": ["simple", "derived", "custom"],
                    },
                },
                "required": ["metric_name", "data_source", "metric_type"],
            },
        ),
        Tool(
            name="get_metric_sql",
            description="Generate SQL query for a metric",
            inputSchema={
                "type": "object",
                "properties": {
                    "platform": {"type": "string", "description": "Platform name"},
                    "metric_name": {
                        "type": "string",
                        "description": "Name of the metric",
                    },
                },
                "required": ["platform", "metric_name"],
            },
        ),
        Tool(
            name="list_experiment_configs",
            description="List configuration files. Use 'jetstream' for experiment configs, 'opmon' for operational monitoring, 'looker' for Looker configs",
            inputSchema={
                "type": "object",
                "properties": {
                    "config_type": {
                        "type": "string",
                        "description": "Type of configs: 'jetstream', 'opmon', or 'looker'",
                        "enum": ["jetstream", "opmon", "looker"],
                    },
                },
                "required": ["config_type"],
            },
        ),
        Tool(
            name="get_experiment_config",
            description="Get the contents of an existing configuration file from jetstream/, opmon/, or looker/ folders",
            inputSchema={
                "type": "object",
                "properties": {
                    "config_type": {
                        "type": "string",
                        "enum": ["jetstream", "opmon", "looker"],
                    },
                    "config_slug": {
                        "type": "string",
                        "description": "Config slug (filename without .toml extension)",
                    },
                },
                "required": ["config_type", "config_slug"],
            },
        ),
        Tool(
            name="create_experiment_config",
            description="Create a new config file in jetstream/, opmon/, or looker/ folder",
            inputSchema={
                "type": "object",
                "properties": {
                    "new_config_slug": {
                        "type": "string",
                        "description": "Slug for the new config",
                    },
                    "config_type": {
                        "type": "string",
                        "enum": ["jetstream", "opmon", "looker"],
                    },
                    "base_config_slug": {
                        "type": "string",
                        "description": "Optional: existing config slug to copy from",
                    },
                    "config_content": {
                        "type": "string",
                        "description": "Optional: TOML content for the new config",
                    },
                },
                "required": ["new_config_slug", "config_type"],
            },
        ),
        Tool(
            name="generate_config_template",
            description="Generate a template for a new configuration (jetstream experiment, opmon monitoring, or looker dashboard)",
            inputSchema={
                "type": "object",
                "properties": {
                    "config_type": {
                        "type": "string",
                        "enum": ["jetstream", "opmon", "looker"],
                    },
                    "template_type": {
                        "type": "string",
                        "description": "Template type. jetstream: 'basic', 'with_segments', 'with_custom_metrics', 'with_custom_data_source'. opmon: 'basic', 'with_dimensions'. looker: 'basic'",
                    },
                    "platform": {"type": "string", "description": "Platform name"},
                },
                "required": ["config_type", "template_type", "platform"],
            },
        ),
        Tool(
            name="list_segments",
            description="List all segments for a specific platform",
            inputSchema={
                "type": "object",
                "properties": {
                    "platform": {"type": "string", "description": "Platform name"},
                },
                "required": ["platform"],
            },
        ),
        Tool(
            name="get_segment",
            description="Get detailed information about a specific segment",
            inputSchema={
                "type": "object",
                "properties": {
                    "platform": {"type": "string", "description": "Platform name"},
                    "segment_name": {
                        "type": "string",
                        "description": "Name of the segment",
                    },
                },
                "required": ["platform", "segment_name"],
            },
        ),
        Tool(
            name="list_glean_event_categories",
            description="List all Glean event categories for a product. Use this to orient when you don't know where to start.",
            inputSchema={
                "type": "object",
                "properties": {
                    "product": {
                        "type": "string",
                        "description": "Platform name (e.g. 'firefox_desktop', 'fenix'). Defaults to 'firefox_desktop'.",
                    },
                },
                "required": [],
            },
        ),
        Tool(
            name="search_glean_events",
            description="Search Glean events for a product by name, category, description, or tag. Returns event_category, event_name, and BigQuery details needed to build a funnel.",
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Search term (e.g. 'tab group', 'create', 'save')",
                    },
                    "product": {
                        "type": "string",
                        "description": "Platform name (e.g. 'firefox_desktop', 'fenix'). Defaults to 'firefox_desktop'.",
                    },
                },
                "required": ["query"],
            },
        ),
        Tool(
            name="get_glean_event",
            description="Get full details for a specific Glean event including BigQuery table, filter, and extra keys.",
            inputSchema={
                "type": "object",
                "properties": {
                    "metric_name": {
                        "type": "string",
                        "description": "Full metric name (e.g. 'tabgroup.create_group')",
                    },
                    "product": {
                        "type": "string",
                        "description": "Platform name. Defaults to 'firefox_desktop'.",
                    },
                },
                "required": ["metric_name"],
            },
        ),
        Tool(
            name="build_funnel_url",
            description="Generate a Looker event_funnel explore URL pre-populated with funnel steps. Validates events against the Glean dictionary. Supports up to 4 steps.",
            inputSchema={
                "type": "object",
                "properties": {
                    "steps": {
                        "type": "array",
                        "description": "Ordered funnel steps. Each step needs event_category, event_name, and optionally label and description.",
                        "items": {
                            "type": "object",
                            "properties": {
                                "event_category": {"type": "string"},
                                "event_name": {"type": "string"},
                                "label": {
                                    "type": "string",
                                    "description": "Snake_case label for this step (e.g. 'created', 'saved')",
                                },
                                "description": {"type": "string"},
                                "extra": {
                                    "type": "object",
                                    "description": "Optional extra key filter for this step.",
                                    "properties": {
                                        "key": {
                                            "type": "string",
                                            "description": "Extra field path, e.g. 'strings.action', 'booleans.checked', 'quantities.duration_ms'",
                                        },
                                        "value": {
                                            "type": "string",
                                            "description": "Value to filter on",
                                        },
                                    },
                                    "required": ["key", "value"],
                                },
                            },
                            "required": ["event_category", "event_name"],
                        },
                    },
                    "product": {
                        "type": "string",
                        "description": "Platform name. Defaults to 'firefox_desktop'.",
                    },
                    "filters": {
                        "type": "object",
                        "description": "Optional filters to apply to all steps.",
                        "properties": {
                            "country": {
                                "oneOf": [
                                    {"type": "string"},
                                    {"type": "array", "items": {"type": "string"}},
                                ],
                                "description": "Country code(s) (e.g. 'US' or ['US', 'CA'])",
                            },
                            "channel": {
                                "type": "string",
                                "description": "Release channel (e.g. 'release', 'beta', 'nightly')",
                            },
                            "os": {
                                "type": "string",
                                "description": "Operating system (e.g. 'Windows', 'Mac', 'Linux')",
                            },
                        },
                    },
                },
                "required": ["steps"],
            },
        ),
        Tool(
            name="list_monitored_features",
            description="List all Nimbus features that have feature monitoring (featmon) configs, showing which metrics are tracked per feature",
            inputSchema={
                "type": "object",
                "properties": {
                    "platform": {
                        "type": "string",
                        "description": "Optional: filter by platform (e.g. 'firefox_desktop')",
                    },
                },
                "required": [],
            },
        ),
        Tool(
            name="get_monitored_feature",
            description="Get detailed feature monitoring config for a specific Nimbus feature, including all tracked metrics and data sources",
            inputSchema={
                "type": "object",
                "properties": {
                    "feature_slug": {
                        "type": "string",
                        "description": "Nimbus feature slug (e.g. 'address-autofill-feature') or TOML key",
                    },
                    "platform": {
                        "type": "string",
                        "description": "Optional: platform name (e.g. 'firefox_desktop')",
                    },
                },
                "required": ["feature_slug"],
            },
        ),
        Tool(
            name="list_experiments",
            description="List experiments and rollouts from Experimenter API",
            inputSchema={
                "type": "object",
                "properties": {
                    "status": {
                        "type": "string",
                        "description": "Filter by status: 'Live' or 'Complete'",
                    },
                    "app_name": {
                        "type": "string",
                        "description": "Filter by application name",
                    },
                    "is_rollout": {
                        "type": "boolean",
                        "description": "Filter to rollouts (true) or experiments (false)",
                    },
                },
                "required": [],
            },
        ),
        Tool(
            name="get_experiment",
            description="Get detailed information about a specific experiment or rollout from Experimenter",
            inputSchema={
                "type": "object",
                "properties": {
                    "slug": {"type": "string", "description": "Experiment slug"},
                },
                "required": ["slug"],
            },
        ),
    ]

    if not _write_enabled():
        tools = [t for t in tools if t.name not in _WRITE_TOOLS]

    return tools


@app.call_tool()
async def call_tool(
    name: str, arguments: Any
) -> list[TextContent | ImageContent | EmbeddedResource]:
    try:
        match name:
            case "list_platforms":
                return await handle_list_platforms()
            case "list_metrics":
                return await handle_list_metrics(arguments)
            case "get_metric":
                return await handle_get_metric(arguments)
            case "list_data_sources":
                return await handle_list_data_sources(arguments)
            case "get_data_source":
                return await handle_get_data_source(arguments)
            case "search_metrics":
                return await handle_search_metrics(arguments)
            case "generate_metric_template":
                return await handle_generate_metric_template(arguments)
            case "get_metric_sql":
                return await handle_get_metric_sql(arguments)
            case "list_experiment_configs":
                return await handle_list_experiment_configs(arguments)
            case "get_experiment_config":
                return await handle_get_experiment_config(arguments)
            case "create_experiment_config":
                if not _write_enabled():
                    return [
                        TextContent(
                            type="text",
                            text="Error: write operations are disabled (read-only server).",
                        )
                    ]
                return await handle_create_experiment_config(arguments)
            case "generate_config_template":
                return await handle_generate_config_template(arguments)
            case "list_segments":
                return await handle_list_segments(arguments)
            case "get_segment":
                return await handle_get_segment(arguments)
            case "list_glean_event_categories":
                return await handle_list_glean_event_categories(arguments)
            case "search_glean_events":
                return await handle_search_glean_events(arguments)
            case "get_glean_event":
                return await handle_get_glean_event(arguments)
            case "build_funnel_url":
                return await handle_build_funnel_url(arguments)
            case "list_monitored_features":
                return await handle_list_monitored_features(arguments)
            case "get_monitored_feature":
                return await handle_get_monitored_feature(arguments)
            case "list_experiments":
                return await handle_list_experiments(arguments)
            case "get_experiment":
                return await handle_get_experiment(arguments)
            case _:
                return [TextContent(type="text", text=f"Unknown tool: {name}")]
    except Exception as e:
        logger.error(f"Error in tool {name}: {e}", exc_info=True)
        return [TextContent(type="text", text=f"Error: {str(e)}")]


async def main() -> None:
    """Run the MCP server via stdio (local mode)."""
    async with stdio_server() as (read_stream, write_stream):
        await app.run(read_stream, write_stream, app.create_initialization_options())


def build_http_app():
    """Build the Starlette app with both Streamable HTTP and SSE transports.

    Streamable HTTP is served at ``/mcp/`` in stateless mode, POST only.

    The legacy SSE transport (``GET /sse`` + ``POST /messages/``) is kept for
    backwards compatibility.
    """
    from contextlib import asynccontextmanager
    from collections.abc import AsyncIterator

    from mcp.server.sse import SseServerTransport
    from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
    from starlette.applications import Starlette
    from starlette.middleware import Middleware
    from starlette.middleware.cors import CORSMiddleware
    from starlette.routing import Mount, Route

    sse = SseServerTransport("/messages/")

    async def handle_sse(request):
        async with sse.connect_sse(
            request.scope, request.receive, request._send
        ) as streams:
            await app.run(streams[0], streams[1], app.create_initialization_options())

    session_manager = StreamableHTTPSessionManager(
        app=app,
        json_response=False,
        stateless=True,
    )

    class StreamableHTTPApp:
        # A class instance, not a function, so Route passes the raw ASGI call through.
        async def __call__(self, scope, receive, send) -> None:
            await session_manager.handle_request(scope, receive, send)

    @asynccontextmanager
    async def lifespan(_: Starlette) -> AsyncIterator[None]:
        async with session_manager.run():
            yield

    # Browser-based MCP clients send a CORS preflight before connecting, and without these
    # headers the OPTIONS request is rejected and the connection never opens. Claude Cowork
    # fails this way, reporting it as a sign-in error. Origins are unrestricted because the
    # server is unauthenticated and read-only, so there are no credentials to protect, which
    # also means allow_credentials must stay off.
    middleware = [
        Middleware(
            CORSMiddleware,
            allow_origins=["*"],
            allow_credentials=False,
            allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
            allow_headers=["*"],
            expose_headers=["Mcp-Session-Id"],
        )
    ]

    return Starlette(
        routes=[
            # POST only. Any other method gets 405. A GET would open a standalone SSE stream,
            # which in stateless mode never carries a message, but the SDK holds it open until
            # Cloud Run's request timeout and clients reopen it at once, so idle clients fill the
            # concurrency slots. The MCP spec allows 405 here, and clients then use POST only.
            Route("/mcp/", endpoint=StreamableHTTPApp(), methods=["POST"]),
            Route("/sse", endpoint=handle_sse),
            Mount("/messages/", app=sse.handle_post_message),
        ],
        middleware=middleware,
        lifespan=lifespan,
    )


async def run_http_server(host: str = "0.0.0.0", port: int = 8080) -> None:
    """Run the HTTP app from ``build_http_app`` with uvicorn."""
    import uvicorn

    # Starlette redirects /mcp to /mcp/, and builds that redirect from the request scheme. Behind
    # Cloud Run's proxy that scheme is http, so without trusting the forwarded headers the
    # redirect downgrades clients to plaintext.
    config = uvicorn.Config(
        build_http_app(),
        host=host,
        port=port,
        log_level="info",
        proxy_headers=True,
        forwarded_allow_ips="*",
    )
    await uvicorn.Server(config).serve()


def cli() -> None:
    """CLI entry point for local stdio mode."""
    import asyncio

    # Local stdio use runs against the developer's own checkout, so writing
    # config files is safe and useful here. The HTTP deployment leaves this off.
    os.environ.setdefault("METRIC_HUB_MCP_ALLOW_WRITE", "true")

    asyncio.run(main())


def cli_http() -> None:
    """CLI entry point for HTTP mode (Cloud Run): Streamable HTTP at /mcp, SSE at /sse."""
    import asyncio
    import os

    host = "0.0.0.0"
    port = int(os.environ.get("PORT", 8080))

    logger.info(f"Starting Metric Hub MCP Server on {host}:{port}")
    asyncio.run(run_http_server(host=host, port=port))


if __name__ == "__main__":
    cli_http()
