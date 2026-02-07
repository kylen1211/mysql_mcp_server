"""
MySQL MCP Server - HTTP/SSE Mode

Remote mode entry point for deployment on Linux servers.
Allows multiple clients to connect via HTTP.

Usage:
    mysql_mcp_server_http [--host HOST] [--port PORT]

Example:
    mysql_mcp_server_http --host 0.0.0.0 --port 8000
"""

import argparse
import asyncio
import logging
import os
import sys

from .server import app, init_datasources, _datasources, get_manager, logger

try:
    from mcp.server.sse import SseServerTransport
    from starlette.applications import Starlette
    from starlette.routing import Route, Mount
    from starlette.responses import JSONResponse
    import uvicorn
except ImportError:
    print("Error: HTTP mode requires additional dependencies.")
    print("Install with: uv add starlette uvicorn sse-starlette")
    sys.exit(1)


def create_http_app():
    """Create Starlette app with MCP SSE transport."""

    sse = SseServerTransport("/messages/")

    async def handle_sse(request):
        async with sse.connect_sse(
            request.scope, request.receive, request._send
        ) as streams:
            await app.run(streams[0], streams[1], app.create_initialization_options())

    async def handle_messages(request):
        await sse.handle_post_message(request.scope, request.receive, request._send)

    async def handle_health(request):
        """Health check endpoint."""
        statuses = {}
        for name, mgr in [(n, get_manager(n)) for n in _datasources.keys()]:
            status = mgr.get_status()
            statuses[name] = {
                "state": status["state"],
                "error": status.get("last_error"),
            }

        all_healthy = all(s["state"] == "healthy" for s in statuses.values())

        return JSONResponse(
            {
                "status": "ok" if all_healthy else "degraded",
                "datasources": statuses,
            }
        )

    async def handle_root(request):
        """Info endpoint."""
        return JSONResponse(
            {
                "name": "mysql_mcp_server",
                "mode": "http/sse",
                "endpoints": {
                    "sse": "/sse",
                    "messages": "/messages/",
                    "health": "/health",
                },
                "project": os.getenv("MCP_PROJECT_PATH", "unknown"),
            }
        )

    async def on_startup():
        logger.info("=" * 60)
        logger.info("[STARTUP] MySQL MCP Server (HTTP mode) starting...")
        logger.info("=" * 60)

        try:
            init_datasources()
        except Exception as e:
            logger.error(f"[STARTUP] Failed to initialize datasources: {e}")
            sys.exit(1)

        for ds_name in _datasources.keys():
            mgr = get_manager(ds_name)
            config = _datasources[ds_name]
            try:
                from mysql.connector import connect

                conn = connect(
                    host=config["host"],
                    port=config["port"],
                    user=config["user"],
                    password=config["password"],
                    database=config["database"],
                    connection_timeout=int(os.getenv("MCP_STARTUP_TIMEOUT", "10")),
                )
                conn.close()
                mgr.mark_success()
                logger.info(f"[STARTUP] Datasource '{ds_name}': connected")
            except Exception as e:
                mgr.mark_failure(str(e))
                logger.warning(f"[STARTUP] Datasource '{ds_name}': {e}")

        logger.info("[STARTUP] HTTP server ready")

    routes = [
        Route("/", handle_root),
        Route("/health", handle_health),
        Route("/sse", handle_sse),
        Mount("/messages", routes=[Route("/", handle_messages, methods=["POST"])]),
    ]

    return Starlette(
        routes=routes,
        on_startup=[on_startup],
    )


def main():
    """HTTP mode entry point."""
    parser = argparse.ArgumentParser(description="MySQL MCP Server (HTTP mode)")
    parser.add_argument(
        "--host", default="0.0.0.0", help="Bind host (default: 0.0.0.0)"
    )
    parser.add_argument(
        "--port", type=int, default=8000, help="Bind port (default: 8000)"
    )
    parser.add_argument("--reload", action="store_true", help="Enable auto-reload")

    args = parser.parse_args()

    http_app = create_http_app()

    print(f"Starting MySQL MCP Server (HTTP mode)")
    print(f"  URL: http://{args.host}:{args.port}")
    print(f"  SSE: http://{args.host}:{args.port}/sse")
    print(f"  Health: http://{args.host}:{args.port}/health")
    print()

    uvicorn.run(
        http_app,
        host=args.host,
        port=args.port,
        log_level="info",
    )


if __name__ == "__main__":
    main()
