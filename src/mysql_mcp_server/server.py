"""
MySQL MCP Server - Enhanced Version

Features:
- Multi-datasource support (switch between master/report databases)
- Connection management optimization (buffered cursor + proper cleanup)
- Dangerous operation protection (block DROP/TRUNCATE/mass DELETE)
- Comprehensive logging for debugging

Author: Jimi
"""

import asyncio
import json
import logging
import os
import re
import sys
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Optional

from mysql.connector import connect, Error
from mysql.connector.errors import OperationalError, InterfaceError, DatabaseError
from mcp.server import Server
from mcp.types import Resource, Tool, TextContent
from pydantic import AnyUrl

from .connection_manager import get_manager, get_all_managers

# ============================================================================
# Logging Configuration
# ============================================================================

logging.basicConfig(
    level=logging.DEBUG,
    format="%(asctime)s - %(name)s - %(levelname)s - [%(funcName)s:%(lineno)d] - %(message)s",
    handlers=[logging.StreamHandler(sys.stderr)],
)
logger = logging.getLogger("mysql_mcp_server")

# ============================================================================
# Dangerous Operation Detection
# ============================================================================

# Patterns that are blocked (destructive operations)
DANGEROUS_PATTERNS = [
    r"^\s*DROP\s+(DATABASE|SCHEMA|TABLE|INDEX|VIEW|TRIGGER|PROCEDURE|FUNCTION)",
    r"^\s*TRUNCATE\s+",
    r"^\s*DELETE\s+FROM\s+\S+\s*;?\s*$",  # DELETE without WHERE
    r"^\s*DELETE\s+FROM\s+\S+\s+WHERE\s+1\s*=\s*1",
    r"^\s*DELETE\s+FROM\s+\S+\s+WHERE\s+true",
    r"^\s*UPDATE\s+\S+\s+SET\s+.+\s+WHERE\s+1\s*=\s*1",
    r"^\s*UPDATE\s+\S+\s+SET\s+.+\s+WHERE\s+true",
    r"^\s*GRANT\s+",
    r"^\s*REVOKE\s+",
    r"^\s*ALTER\s+USER",
    r"^\s*CREATE\s+USER",
    r"^\s*DROP\s+USER",
]

DANGEROUS_REGEX = re.compile("|".join(DANGEROUS_PATTERNS), re.IGNORECASE | re.DOTALL)


def check_dangerous_operation(query: str) -> tuple[bool, str]:
    """
    Check if the query is a dangerous operation.

    Args:
        query: SQL query string

    Returns:
        Tuple of (is_dangerous, reason)
    """
    query_stripped = query.strip()

    if DANGEROUS_REGEX.search(query_stripped):
        logger.warning(
            f"[DANGEROUS] Blocked dangerous query: {query_stripped[:100]}..."
        )
        return (
            True,
            "Dangerous operation blocked (DROP/TRUNCATE/mass DELETE/permission changes)",
        )

    return False, ""


# ============================================================================
# Datasource Configuration
# ============================================================================

# Current active datasource (module-level state)
_current_datasource: str = ""
_datasources: dict[str, dict] = {}


def init_datasources():
    """
    Initialize datasource configurations.

    Priority:
    1. MYSQL_CONFIG_FILE - JSON config file path
    2. MYSQL_DATASOURCES - JSON string (legacy)
    3. Single env vars: MYSQL_HOST, MYSQL_PORT, etc.
    """
    global _current_datasource, _datasources

    logger.info("[INIT] Initializing datasource configurations...")

    # Priority 1: Config file
    config_file = os.getenv("MYSQL_CONFIG_FILE")
    if config_file:
        try:
            with open(config_file, "r", encoding="utf-8") as f:
                config = json.load(f)

            _datasources = config.get("datasources", {})
            _current_datasource = config.get("default", list(_datasources.keys())[0])

            logger.info(f"[INIT] Loaded from config file: {config_file}")
            logger.info(f"[INIT] Datasources: {list(_datasources.keys())}")
            logger.info(f"[INIT] Default: {_current_datasource}")
            return
        except FileNotFoundError:
            logger.error(f"[INIT] Config file not found: {config_file}")
            raise ValueError(f"Config file not found: {config_file}")
        except json.JSONDecodeError as e:
            logger.error(f"[INIT] Invalid JSON in config file: {e}")
            raise ValueError(f"Invalid JSON in config file: {e}")

    # Priority 2: JSON string env var (legacy)
    datasources_json = os.getenv("MYSQL_DATASOURCES")
    if datasources_json:
        try:
            _datasources = json.loads(datasources_json)
            _current_datasource = os.getenv(
                "MYSQL_DEFAULT_DATASOURCE", list(_datasources.keys())[0]
            )
            logger.info(
                f"[INIT] Loaded {len(_datasources)} datasources: {list(_datasources.keys())}"
            )
            logger.info(f"[INIT] Default datasource: {_current_datasource}")
            return
        except json.JSONDecodeError as e:
            logger.error(f"[INIT] Failed to parse MYSQL_DATASOURCES: {e}")
            raise ValueError(f"Invalid MYSQL_DATASOURCES JSON: {e}")

    # Fallback to single datasource mode (legacy)
    logger.info("[INIT] Using single datasource mode (legacy)")
    single_config = {
        "host": os.getenv("MYSQL_HOST", "localhost"),
        "port": int(os.getenv("MYSQL_PORT", "3306")),
        "user": os.getenv("MYSQL_USER"),
        "password": os.getenv("MYSQL_PASSWORD"),
        "database": os.getenv("MYSQL_DATABASE"),
    }

    if not all(
        [
            single_config.get("user"),
            single_config.get("password"),
            single_config.get("database"),
        ]
    ):
        logger.error("[INIT] Missing required database configuration")
        raise ValueError(
            "Missing required database configuration: MYSQL_USER, MYSQL_PASSWORD, MYSQL_DATABASE"
        )

    _datasources = {"default": single_config}
    _current_datasource = "default"
    logger.info(
        f"[INIT] Single datasource configured: {single_config['host']}:{single_config['port']}/{single_config['database']}"
    )


def get_datasource_config(name: Optional[str] = None) -> dict:
    """
    Get configuration for a specific datasource.

    Args:
        name: Datasource name, or None to use current datasource

    Returns:
        Database configuration dictionary
    """
    ds_name = name or _current_datasource

    if ds_name not in _datasources:
        available = list(_datasources.keys())
        logger.error(f"[CONFIG] Unknown datasource: {ds_name}, available: {available}")
        raise ValueError(f"Unknown datasource: {ds_name}. Available: {available}")

    config = _datasources[ds_name].copy()

    # Add common settings
    config.setdefault("charset", os.getenv("MYSQL_CHARSET", "utf8mb4"))
    config.setdefault("collation", os.getenv("MYSQL_COLLATION", "utf8mb4_unicode_ci"))
    config.setdefault("autocommit", True)
    config.setdefault(
        "connection_timeout", int(os.getenv("MYSQL_CONNECT_TIMEOUT", "30"))
    )

    return config


def switch_datasource(name: str) -> str:
    """
    Switch to a different datasource.

    Args:
        name: Target datasource name

    Returns:
        Confirmation message
    """
    global _current_datasource

    if name not in _datasources:
        available = list(_datasources.keys())
        logger.warning(f"[SWITCH] Failed to switch to unknown datasource: {name}")
        raise ValueError(f"Unknown datasource: {name}. Available: {available}")

    old_ds = _current_datasource
    _current_datasource = name

    logger.info(f"[SWITCH] Datasource switched: {old_ds} -> {name}")
    return f"Switched from '{old_ds}' to '{name}'"


def list_datasources() -> dict:
    """
    List all available datasources.

    Returns:
        Dictionary with datasource info
    """
    result = {"current": _current_datasource, "available": []}

    for name, config in _datasources.items():
        result["available"].append(
            {
                "name": name,
                "host": config.get("host"),
                "port": config.get("port"),
                "database": config.get("database"),
                "is_current": name == _current_datasource,
            }
        )

    logger.debug(f"[LIST] Datasources: {result}")
    return result


# ============================================================================
# Connection Management
# ============================================================================


@contextmanager
def get_connection(datasource: Optional[str] = None):
    """
    Create a new database connection with circuit breaker protection.

    Features:
    - Circuit breaker pattern: fast-fail when database is unavailable
    - Only network/connection errors trigger circuit breaker
    - SQL syntax errors do NOT trigger circuit breaker
    - Per-datasource state management
    """
    config = get_datasource_config(datasource)
    conn = None
    ds_name = datasource or _current_datasource
    manager = get_manager(ds_name)

    # Check circuit breaker state
    allowed, reason = manager.should_allow_connection()
    if not allowed:
        raise ConnectionError(f"Circuit breaker open: {reason}")

    start_time = datetime.now()
    logger.debug(
        f"[CONN] Creating connection to '{ds_name}' ({config['host']}:{config['port']}/{config['database']})"
    )

    try:
        conn = connect(**config)
        connect_time = (datetime.now() - start_time).total_seconds() * 1000
        logger.debug(
            f"[CONN] Connected in {connect_time:.2f}ms, server: {conn.get_server_info()}"
        )

        # Mark connection successful
        manager.mark_success()

        # Set TiDB session variables for fresh reads
        try:
            cursor = conn.cursor()
            cursor.execute("SET SESSION tidb_read_staleness = ''")
            cursor.close()
            logger.debug("[CONN] TiDB session configured: tidb_read_staleness = ''")
        except Error:
            pass  # Not TiDB, ignore

        yield conn

    except (OperationalError, InterfaceError, ConnectionRefusedError, OSError) as e:
        # Network/connection errors -> trigger circuit breaker
        manager.mark_failure(str(e))
        logger.error(f"[CONN] Connection failed to '{ds_name}': {e}")
        raise

    except DatabaseError as e:
        # SQL errors (syntax, constraint, etc.) -> do NOT trigger circuit breaker
        # If we were probing, the connection actually worked
        if manager.state.value == "probing":
            manager.mark_success()
        logger.error(f"[CONN] Database error on '{ds_name}': {e}")
        raise

    finally:
        if conn:
            try:
                if conn.is_connected():
                    try:
                        cursor = conn.cursor()
                        while cursor.nextset():
                            pass
                        cursor.close()
                    except Exception:
                        pass

                    conn.close()
                    duration = (datetime.now() - start_time).total_seconds() * 1000
                    logger.debug(
                        f"[CONN] Connection closed, total duration: {duration:.2f}ms"
                    )
            except Error as e:
                logger.warning(f"[CONN] Error closing connection: {e}")


def execute_sql_internal(query: str, datasource: Optional[str] = None) -> dict:
    """
    Execute SQL query with proper error handling and logging.

    Args:
        query: SQL query to execute
        datasource: Optional datasource name

    Returns:
        Dictionary with results or affected rows
    """
    query_preview = query.strip()[:100]
    logger.info(
        f"[SQL] Executing: {query_preview}{'...' if len(query.strip()) > 100 else ''}"
    )

    # Check for dangerous operations
    is_dangerous, reason = check_dangerous_operation(query)
    if is_dangerous:
        return {"error": reason, "blocked": True}

    start_time = datetime.now()

    with get_connection(datasource) as conn:
        cursor = None
        try:
            # Use buffered cursor to avoid "Unread result found" issues
            cursor = conn.cursor(buffered=True)
            cursor.execute(query)

            exec_time = (datetime.now() - start_time).total_seconds() * 1000

            # Check if query returns results
            if cursor.description is not None:
                columns = [desc[0] for desc in cursor.description]
                rows = cursor.fetchall()

                logger.info(
                    f"[SQL] Query returned {len(rows)} rows in {exec_time:.2f}ms"
                )
                logger.debug(f"[SQL] Columns: {columns}")

                return {
                    "columns": columns,
                    "rows": rows,
                    "row_count": len(rows),
                    "execution_time_ms": exec_time,
                }
            else:
                # Non-SELECT query (INSERT/UPDATE/CREATE, etc.)
                conn.commit()
                affected = cursor.rowcount

                logger.info(
                    f"[SQL] Query affected {affected} rows in {exec_time:.2f}ms"
                )

                return {"affected_rows": affected, "execution_time_ms": exec_time}

        except Error as e:
            exec_time = (datetime.now() - start_time).total_seconds() * 1000
            logger.error(f"[SQL] Query failed after {exec_time:.2f}ms: {e}")
            logger.error(f"[SQL] Error code: {e.errno}, SQL state: {e.sqlstate}")
            return {"error": str(e), "errno": e.errno, "sqlstate": e.sqlstate}

        finally:
            if cursor:
                try:
                    # Ensure all results are consumed
                    try:
                        cursor.fetchall()
                    except:
                        pass
                    cursor.close()
                    logger.debug("[SQL] Cursor closed and cleaned")
                except:
                    pass


# ============================================================================
# MCP Server Definition
# ============================================================================

# Initialize server
app = Server("mysql_mcp_server")


@app.list_resources()
async def handle_list_resources() -> list[Resource]:
    """List MySQL tables as resources."""
    logger.info("[MCP] list_resources called")

    try:
        result = execute_sql_internal("SHOW TABLES")

        if "error" in result:
            logger.error(f"[MCP] list_resources failed: {result['error']}")
            return []

        resources = []
        for row in result.get("rows", []):
            table_name = row[0]
            resources.append(
                Resource(
                    uri=f"mysql://{table_name}/data",
                    name=f"Table: {table_name}",
                    mimeType="text/plain",
                    description=f"Data in table: {table_name}",
                )
            )

        logger.info(f"[MCP] list_resources returning {len(resources)} tables")
        return resources

    except Exception as e:
        logger.error(f"[MCP] list_resources exception: {e}", exc_info=True)
        return []


@app.read_resource()
async def handle_read_resource(uri: AnyUrl) -> str:
    """Read table contents."""
    uri_str = str(uri)
    logger.info(f"[MCP] read_resource called: {uri_str}")

    if not uri_str.startswith("mysql://"):
        raise ValueError(f"Invalid URI scheme: {uri_str}")

    parts = uri_str[8:].split("/")
    table = parts[0]

    result = execute_sql_internal(f"SELECT * FROM `{table}` LIMIT 100")

    if "error" in result:
        raise RuntimeError(f"Database error: {result['error']}")

    columns = result.get("columns", [])
    rows = result.get("rows", [])

    output = [",".join(columns)]
    for row in rows:
        output.append(",".join(str(v) for v in row))

    logger.info(f"[MCP] read_resource returning {len(rows)} rows from {table}")
    return "\n".join(output)


@app.list_tools()
async def handle_list_tools() -> list[Tool]:
    """List available MySQL tools."""
    logger.info("[MCP] list_tools called")

    tools = [
        Tool(
            name="execute_sql",
            description="Execute an SQL query on the MySQL server. Dangerous operations (DROP/TRUNCATE/mass DELETE) are blocked.",
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "The SQL query to execute",
                    }
                },
                "required": ["query"],
            },
        ),
        Tool(
            name="list_tables",
            description="List all tables in the current database",
            inputSchema={"type": "object", "properties": {}, "required": []},
        ),
        Tool(
            name="describe_table",
            description="Show the structure of a specific table",
            inputSchema={
                "type": "object",
                "properties": {
                    "table": {"type": "string", "description": "Table name to describe"}
                },
                "required": ["table"],
            },
        ),
        Tool(
            name="switch_datasource",
            description="Switch to a different datasource (e.g., master, report)",
            inputSchema={
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Datasource name to switch to",
                    }
                },
                "required": ["name"],
            },
        ),
        Tool(
            name="list_datasources",
            description="List all available datasources and show current active one",
            inputSchema={"type": "object", "properties": {}, "required": []},
        ),
        Tool(
            name="create_table",
            description="Create a new table with the given name and schema",
            inputSchema={
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Table name"},
                    "schema": {
                        "type": "string",
                        "description": "Column definitions (e.g., 'id INT PRIMARY KEY, name VARCHAR(100)')",
                    },
                },
                "required": ["name", "schema"],
            },
        ),
        Tool(
            name="insert_data",
            description="Insert a row of data into the specified table",
            inputSchema={
                "type": "object",
                "properties": {
                    "table": {"type": "string", "description": "Table name"},
                    "data": {
                        "type": "object",
                        "description": "Dictionary of column values",
                        "additionalProperties": True,
                    },
                },
                "required": ["table", "data"],
            },
        ),
        Tool(
            name="fetch_data",
            description="Execute a SELECT query and return results",
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "SELECT query to execute",
                    }
                },
                "required": ["query"],
            },
        ),
        Tool(
            name="connection_status",
            description="Show connection health status for all datasources (circuit breaker state)",
            inputSchema={"type": "object", "properties": {}, "required": []},
        ),
    ]

    logger.info(f"[MCP] list_tools returning {len(tools)} tools")
    return tools


@app.call_tool()
async def handle_call_tool(name: str, arguments: dict) -> list[TextContent]:
    """Handle tool execution."""
    logger.info(f"[MCP] call_tool: {name}, args: {arguments}")

    try:
        if name == "execute_sql":
            return await _handle_execute_sql(arguments)
        elif name == "list_tables":
            return await _handle_list_tables()
        elif name == "describe_table":
            return await _handle_describe_table(arguments)
        elif name == "switch_datasource":
            return await _handle_switch_datasource(arguments)
        elif name == "list_datasources":
            return await _handle_list_datasources()
        elif name == "create_table":
            return await _handle_create_table(arguments)
        elif name == "insert_data":
            return await _handle_insert_data(arguments)
        elif name == "fetch_data":
            return await _handle_fetch_data(arguments)
        elif name == "connection_status":
            return await _handle_connection_status()
        else:
            logger.warning(f"[MCP] Unknown tool: {name}")
            return [TextContent(type="text", text=f"Unknown tool: {name}")]

    except Exception as e:
        logger.error(f"[MCP] Tool {name} failed: {e}", exc_info=True)
        return [TextContent(type="text", text=f"Error: {str(e)}")]


async def _handle_execute_sql(arguments: dict) -> list[TextContent]:
    """Handle execute_sql tool."""
    query = arguments.get("query")
    if not query:
        return [TextContent(type="text", text="Error: query is required")]

    result = execute_sql_internal(query)

    if "error" in result:
        if result.get("blocked"):
            return [TextContent(type="text", text=f"BLOCKED: {result['error']}")]
        return [TextContent(type="text", text=f"Error: {result['error']}")]

    # Format output
    if "columns" in result:
        columns = result["columns"]
        rows = result["rows"]

        output_lines = [",".join(columns)]
        for row in rows:
            output_lines.append(",".join(str(v) for v in row))

        return [TextContent(type="text", text="\n".join(output_lines))]
    else:
        return [
            TextContent(
                type="text",
                text=f"Query executed. Rows affected: {result.get('affected_rows', 0)}",
            )
        ]


async def _handle_list_tables() -> list[TextContent]:
    """Handle list_tables tool."""
    result = execute_sql_internal("SHOW TABLES")

    if "error" in result:
        return [TextContent(type="text", text=f"Error: {result['error']}")]

    config = get_datasource_config()
    header = f"Tables_in_{config['database']}"

    tables = [header]
    for row in result.get("rows", []):
        tables.append(row[0])

    return [TextContent(type="text", text="\n".join(tables))]


async def _handle_describe_table(arguments: dict) -> list[TextContent]:
    """Handle describe_table tool."""
    table = arguments.get("table")
    if not table:
        return [TextContent(type="text", text="Error: table name is required")]

    result = execute_sql_internal(f"DESCRIBE `{table}`")

    if "error" in result:
        return [TextContent(type="text", text=f"Error: {result['error']}")]

    columns = result.get("columns", [])
    rows = result.get("rows", [])

    output_lines = [",".join(columns)]
    for row in rows:
        output_lines.append(",".join(str(v) if v is not None else "NULL" for v in row))

    return [TextContent(type="text", text="\n".join(output_lines))]


async def _handle_switch_datasource(arguments: dict) -> list[TextContent]:
    """Handle switch_datasource tool."""
    name = arguments.get("name")
    if not name:
        return [TextContent(type="text", text="Error: datasource name is required")]

    try:
        message = switch_datasource(name)
        return [TextContent(type="text", text=message)]
    except ValueError as e:
        return [TextContent(type="text", text=f"Error: {str(e)}")]


async def _handle_list_datasources() -> list[TextContent]:
    """Handle list_datasources tool."""
    info = list_datasources()

    lines = [f"Current datasource: {info['current']}", "", "Available datasources:"]
    for ds in info["available"]:
        marker = " (active)" if ds["is_current"] else ""
        lines.append(
            f"  - {ds['name']}: {ds['host']}:{ds['port']}/{ds['database']}{marker}"
        )

    return [TextContent(type="text", text="\n".join(lines))]


async def _handle_create_table(arguments: dict) -> list[TextContent]:
    """Handle create_table tool."""
    table_name = arguments.get("name")
    schema = arguments.get("schema")

    if not table_name or not schema:
        return [TextContent(type="text", text="Error: name and schema are required")]

    query = f"CREATE TABLE `{table_name}` ({schema})"
    result = execute_sql_internal(query)

    if "error" in result:
        return [TextContent(type="text", text=f"Error: {result['error']}")]

    return [TextContent(type="text", text=f"Table '{table_name}' created successfully")]


async def _handle_insert_data(arguments: dict) -> list[TextContent]:
    """Handle insert_data tool."""
    table = arguments.get("table")
    data = arguments.get("data")

    if not table or not data:
        return [TextContent(type="text", text="Error: table and data are required")]

    columns = list(data.keys())
    values = list(data.values())

    # Build parameterized query
    cols_str = ", ".join(f"`{c}`" for c in columns)
    vals_str = ", ".join("%s" for _ in values)
    query = f"INSERT INTO `{table}` ({cols_str}) VALUES ({vals_str})"

    # For simplicity, we'll format values directly (not ideal for production)
    formatted_values = []
    for v in values:
        if v is None:
            formatted_values.append("NULL")
        elif isinstance(v, str):
            # Escape single quotes
            escaped = v.replace("'", "''")
            formatted_values.append(f"'{escaped}'")
        elif isinstance(v, bool):
            formatted_values.append("1" if v else "0")
        else:
            formatted_values.append(str(v))

    vals_str = ", ".join(formatted_values)
    query = f"INSERT INTO `{table}` ({cols_str}) VALUES ({vals_str})"

    result = execute_sql_internal(query)

    if "error" in result:
        return [TextContent(type="text", text=f"Error: {result['error']}")]

    return [TextContent(type="text", text=f"Inserted 1 row into '{table}'")]


async def _handle_fetch_data(arguments: dict) -> list[TextContent]:
    """Handle fetch_data tool."""
    query = arguments.get("query")
    if not query:
        return [TextContent(type="text", text="Error: query is required")]

    # Ensure it's a SELECT query
    if not query.strip().upper().startswith("SELECT"):
        return [
            TextContent(
                type="text", text="Error: fetch_data only supports SELECT queries"
            )
        ]

    result = execute_sql_internal(query)

    if "error" in result:
        return [TextContent(type="text", text=f"Error: {result['error']}")]

    columns = result.get("columns", [])
    rows = result.get("rows", [])

    output_lines = [",".join(columns)]
    for row in rows:
        output_lines.append(",".join(str(v) if v is not None else "NULL" for v in row))

    return [TextContent(type="text", text="\n".join(output_lines))]


PROJECT_PATH = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
)


async def _handle_connection_status() -> list[TextContent]:
    """Handle connection_status tool."""
    managers = get_all_managers()

    lines = [
        "MySQL MCP Server Status",
        "=" * 50,
        f"Project: {PROJECT_PATH}",
        f"Source:  {os.path.dirname(os.path.abspath(__file__))}",
        "",
        "Circuit Breaker States:",
    ]

    if not managers:
        lines.append("  No datasources configured")
    else:
        for ds_name, manager in managers.items():
            status = manager.get_status()
            state = status["state"].upper()
            state_emoji = {
                "HEALTHY": "✅",
                "UNHEALTHY": "❌",
                "PROBING": "🔄",
                "UNKNOWN": "❓",
            }.get(state, "")

            lines.append(f"\n  {state_emoji} {ds_name}: {state}")

            if status.get("last_error"):
                lines.append(f"     Last error: {status['last_error']}")
            if status.get("seconds_until_probe") is not None:
                lines.append(f"     Next probe in: {status['seconds_until_probe']}s")

    lines.extend(
        [
            "",
            "Configuration:",
            f"  Startup timeout: {os.getenv('MCP_STARTUP_TIMEOUT', '10')}s",
            f"  Probe interval:  {os.getenv('MCP_PROBE_INTERVAL', '30')}s",
        ]
    )

    return [TextContent(type="text", text="\n".join(lines))]


# ============================================================================
# Main Entry Point
# ============================================================================


async def main():
    """Main entry point to run the MCP server."""
    from mcp.server.stdio import stdio_server

    logger.info("=" * 60)
    logger.info("[STARTUP] MySQL MCP Server starting...")
    logger.info("=" * 60)

    try:
        init_datasources()
    except Exception as e:
        logger.error(f"[STARTUP] Failed to initialize datasources: {e}")
        sys.exit(1)

    logger.info(f"[STARTUP] Active datasource: {_current_datasource}")
    for name, config in _datasources.items():
        logger.info(
            f"[STARTUP] Datasource '{name}': {config.get('host')}:{config.get('port')}/{config.get('database')}"
        )

    # Async connection test - non-blocking, max 10 seconds per datasource
    test_tasks = []
    for ds_name in _datasources.keys():
        manager = get_manager(ds_name)
        config = get_datasource_config(ds_name)
        test_tasks.append(manager.startup_test(lambda c=config: connect(**c)))

    results = await asyncio.gather(*test_tasks, return_exceptions=True)

    success_count = sum(1 for r in results if r is True)
    total_count = len(results)

    if success_count == total_count:
        logger.info(f"[STARTUP] All {total_count} datasource(s) connected successfully")
    else:
        logger.warning(
            f"[STARTUP] {success_count}/{total_count} datasource(s) connected. "
            "Server starting in resilience mode."
        )

    # Log connection states
    for ds_name, manager in get_all_managers().items():
        status = manager.get_status()
        logger.info(f"[STARTUP] Datasource '{ds_name}' state: {status['state']}")

    logger.info("[STARTUP] Starting MCP server...")

    async with stdio_server() as (read_stream, write_stream):
        try:
            await app.run(
                read_stream, write_stream, app.create_initialization_options()
            )
        except Exception as e:
            logger.error(f"[SHUTDOWN] Server error: {e}", exc_info=True)
            raise


if __name__ == "__main__":
    asyncio.run(main())
