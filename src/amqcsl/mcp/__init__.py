"""Read-only MCP server for browsing the db. Requires the ``mcp`` extra."""

from ._server import MAX_QUERY_SIZE, ReadOnlyClient, build_server

__all__ = [
    'MAX_QUERY_SIZE',
    'ReadOnlyClient',
    'build_server',
]
