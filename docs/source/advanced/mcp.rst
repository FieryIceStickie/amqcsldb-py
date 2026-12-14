MCP Server
==========

``amqcsl mcp`` runs an `MCP <https://modelcontextprotocol.io/>`_ server, so assistants like Claude can search and
read the database for you. It's read-only by default: there are no tools for editing, and the client underneath
refuses to send anything that isn't a read, so it can't log in, log out, edit, or upload either. Creating and
editing your lists can be turned on, with you confirming each change (see `List edits`_).

Setup
-----

The server needs the ``mcp`` extra:

.. code-block:: zsh

    pip install "amqcsldb-py[mcp] @ git+https://github.com/FieryIceStickie/amqcsldb-py"

It uses the cookie in your session file, ``--session-path`` (``amq_session.txt`` by default). It never logs in
with your username and password and never writes the file. The file is reread before every tool call, so when the
cookie expires, running any script that logs in (which saves a fresh cookie) fixes it without restarting the
server. The server does need a valid cookie to start, and the account still needs admin.

For Claude Code:

.. code-block:: zsh

    claude mcp add amqcsl -- amqcsl mcp --session-path /path/to/amq_session.txt

For other clients, add something like this to their MCP config:

.. code-block:: json

    {
        "mcpServers": {
            "amqcsl": {
                "command": "uvx",
                "args": [
                    "--from", "amqcsldb-py[mcp] @ git+https://github.com/FieryIceStickie/amqcsldb-py",
                    "amqcsl", "mcp", "--session-path", "/path/to/amq_session.txt"
                ]
            }
        }
    }

Tools
-----

- ``list_groups``, ``list_lists``: every group, and your lists
- ``search_tracks``: search tracks, optionally restricted by group names, a list name, missing audio, or missing info
- ``search_songs``, ``search_artists``: search songs and artists
- ``get_song``, ``get_artist``: full details of a song or artist by id
- ``get_track_metadata``: a track's metadata by id, or nothing if it doesn't have any

Searches take ``where`` and ``order_by`` as raw Dynamic LINQ strings, the same as the clients' search methods (see
:doc:`queries`). They return 50 results by default, which ``limit`` changes, and say whether there were more.

Any search matching more than 10,000 rows is refused after its first page, so the assistant has to narrow it down
with a search term or filter instead of paging through the whole database.

List edits
----------

Start the server with ``--allow-list-edits`` to add two more tools:

- ``create_list``: make a list, optionally copying tracks from your other lists
- ``edit_list``: rename a list, or add and remove tracks by id

Before anything changes, your MCP client shows you what's about to happen, like
``Edit list "bocchi": add 2 tracks: ...; remove 1 track: ...?``, and nothing is sent unless you confirm it.
The assistant can't answer this for you. Clients that can't show a confirmation (MCP elicitation) get an error
instead, so list edits only work in ones that can, like Claude Code.

Deleting lists, and every other kind of edit, stays off either way.

.. code-block:: zsh

    claude mcp add amqcsl -- amqcsl mcp --session-path /path/to/amq_session.txt --allow-list-edits
