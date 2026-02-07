# MCP Server Configuration Templates

## Usage

### For OpenCode

1. Copy `opencode.json.template` content
2. Replace passwords with actual values
3. Merge into `~/.config/opencode/opencode.json`

### For Kiro

1. Copy `kiro-mcp.json.template` content  
2. Replace passwords with actual values
3. Save to `~/.kiro/settings/mcp.json`

## Environment Variables

| Variable | Description | Default |
|----------|-------------|---------|
| `MYSQL_DATASOURCES` | JSON object with datasource configs | Required |
| `MYSQL_DEFAULT_DATASOURCE` | Default active datasource | First key in MYSQL_DATASOURCES |
| `MYSQL_CONNECT_TIMEOUT` | Connection timeout in seconds | 30 |
| `MYSQL_CHARSET` | Character set | utf8mb4 |
| `MYSQL_COLLATION` | Collation | utf8mb4_unicode_ci |

## Datasource JSON Format

```json
{
  "datasource_name": {
    "host": "hostname",
    "port": 3306,
    "user": "username",
    "password": "password",
    "database": "database_name"
  }
}
```

## Available Tools

| Tool | Description |
|------|-------------|
| `execute_sql` | Execute SQL query (dangerous ops blocked) |
| `list_tables` | List all tables |
| `describe_table` | Show table structure |
| `switch_datasource` | Switch between datasources |
| `list_datasources` | List available datasources |
| `create_table` | Create new table |
| `insert_data` | Insert row into table |
| `fetch_data` | Execute SELECT query |

## Blocked Operations

The following dangerous operations are blocked:
- DROP DATABASE/TABLE/INDEX
- TRUNCATE
- DELETE without WHERE clause
- UPDATE/DELETE with WHERE 1=1
- GRANT/REVOKE
- User management (CREATE/ALTER/DROP USER)
