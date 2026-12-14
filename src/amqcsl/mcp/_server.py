import logging
import re
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Generator, Sequence
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from functools import cached_property, reduce
from pathlib import Path
from typing import Annotated, Any, override
from urllib.parse import urlsplit

import niquests
from attrs import define, field
from mcp.server.mcpserver import AcceptedElicitation, Context, Elicit, ElicitationResult, MCPServer, Resolve
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

from amqcsl.bundles._core import Bundle
from amqcsl.bundles._misc import (
    GetArtistBundle,
    GetMetadataBundle,
    GetSongBundle,
    SessionAuthBundle,
    set_session_cookie,
)
from amqcsl.clients._async_client import AsyncDBClient
from amqcsl.clients._client_consts import DEFAULT_SESSION_PATH
from amqcsl.exceptions import QueryError, ReadOnlyError
from amqcsl.objects._db_types import CSLGroup, CSLList, CSLTrack, CSLTrackRef
from amqcsl.objects._serialization import DatabaseObject, to_json
from amqcsl.query import track as track_query

logger = logging.getLogger('amqcsl.mcp')

#: Queries matching more rows than this are refused after the first page
MAX_QUERY_SIZE = 10_000
#: Default number of results returned by a search tool
DEFAULT_LIMIT = 50
#: Most tracks a single list edit can add and remove
MAX_EDIT_TRACKS = 500
#: Most tracks of each kind named in a confirmation prompt
MAX_PROMPT_TRACKS = 20

#: Every request the read-only client may send, as (method, path pattern)
READ_ONLY_ROUTES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ('GET', re.compile(r'/api/auth/me')),
    ('GET', re.compile(r'/api/lists')),
    ('GET', re.compile(r'/api/groups')),
    ('GET', re.compile(r'/api/songs')),
    ('GET', re.compile(r'/api/artists')),
    ('GET', re.compile(r'/api/song/[^/]+')),
    ('GET', re.compile(r'/api/artist/[^/]+')),
    ('GET', re.compile(r'/api/track/[^/]+/metadata')),
    ('POST', re.compile(r'/api/tracks')),
)
#: List edits, only sent inside a write the user confirmed
LIST_EDIT_ROUTES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ('POST', re.compile(r'/api/list')),
    ('PUT', re.compile(r'/api/list/[^/]+')),
)

READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=True)


def check_read_only(req: niquests.PreparedRequest, *, allow_list_edits: bool = False) -> None:
    """Refuse any request that isn't on the read-only allowlist.

    Args:
        req: Request about to be sent
        allow_list_edits: Also allow list creation and edits

    Raises:
        ReadOnlyError: If the method and path aren't allowed
    """
    path = urlsplit(req.url or '').path
    routes = (*READ_ONLY_ROUTES, *LIST_EDIT_ROUTES) if allow_list_edits else READ_ONLY_ROUTES
    if not any(req.method == method and pattern.fullmatch(path) for method, pattern in routes):
        raise ReadOnlyError(f'{req.method} {path} is not allowed by the read-only client')


@define
class ReadOnlyClient(AsyncDBClient):
    """Async client that authenticates with the cookie in a session file and can only send read requests.

    The file is only ever read, so it can be updated while the client is open. With ``allow_list_edits``,
    list creation and edits are also sent, but only inside :py:meth:`confirmed_writes`.
    """

    #: File holding the session cookie, read but never written
    session_path: Path = field(default=Path(DEFAULT_SESSION_PATH), converter=Path, kw_only=True)
    #: Allow list creation and edits inside confirmed_writes
    allow_list_edits: bool = field(default=False, kw_only=True)
    _session_cookie: str = field(default='', init=False, repr=False)

    @cached_property
    def _writes_confirmed(self) -> ContextVar[bool]:
        """Whether the current task is inside a write the user confirmed, scoped to this client."""
        return ContextVar('writes_confirmed', default=False)

    @contextmanager
    def confirmed_writes(self) -> Generator[None]:
        """Allow list edits for requests sent inside this block, if the client allows them at all."""
        token = self._writes_confirmed.set(True)
        try:
            yield
        finally:
            self._writes_confirmed.reset(token)

    def read_session_cookie(self) -> str:
        """Read the cookie from the session file.

        Returns:
            The cookie, or an empty string if the file doesn't exist
        """
        try:
            return self.session_path.read_text().strip()
        except FileNotFoundError:
            return ''

    def refresh_session(self) -> None:
        """Switch to the session file's cookie if it changed since the last request."""
        session_cookie = self.read_session_cookie()
        if session_cookie != self._session_cookie:
            logger.info('Session file changed, using the new cookie')
            set_session_cookie(self.client, session_cookie)
            self._session_cookie = session_cookie

    @override
    def _auth_bundle(self) -> Bundle[None]:
        """Verify the session file's cookie, never falling back to a login."""
        self._session_cookie = self.read_session_cookie()
        return SessionAuthBundle(self._session_cookie)

    @override
    async def _send_request(self, req: niquests.PreparedRequest) -> niquests.Response:
        """Check the allowlist before sending anything."""
        check_read_only(req, allow_list_edits=self.allow_list_edits and self._writes_confirmed.get())
        return await super()._send_request(req)


def _client(ctx: Context[ReadOnlyClient, Any]) -> ReadOnlyClient:
    """Get the client opened by the server lifespan, picking up any new cookie in the session file."""
    client = ctx.request_context.lifespan_context
    client.refresh_session()
    return client


async def _guard[T](client: ReadOnlyClient, call: Awaitable[T]) -> T:
    """Turn expected db errors into tool errors the model can read and act on."""
    try:
        return await call
    except (QueryError, ReadOnlyError) as error:
        raise ToolError(str(error)) from error
    except niquests.exceptions.HTTPError as error:
        match error.response:
            case niquests.Response(status_code=401):
                raise ToolError(
                    f'The session cookie is invalid or expired, put a fresh one in {client.session_path}'
                ) from error
            case niquests.Response(status_code=status):
                raise ToolError(f'The db responded with status {status}') from error
            case _:
                raise ToolError('The db request failed') from error


async def _collect(items: AsyncIterator[DatabaseObject], limit: int) -> dict[str, Any]:
    """Take up to limit items, noting whether there were more.

    Args:
        items: Search results
        limit: Maximum number of results to return

    Returns:
        ``{'results': [...], 'truncated': bool}``
    """
    if limit <= 0:
        raise ToolError('limit must be positive')
    results: list[Any] = []
    truncated = False
    try:
        async for item in items:
            if len(results) == limit:
                truncated = True
                break
            results.append(to_json(item))
    finally:
        # iter_* are async generators, so close them to stop paging once the limit is hit
        if isinstance(items, AsyncGenerator):
            await items.aclose()
    return {'results': results, 'truncated': truncated}


def _page_size(client: ReadOnlyClient, limit: int) -> int:
    """Fetch only one page when the limit fits in it, plus one item to detect truncation."""
    return max(1, min(limit + 1, client.max_batch_size))


class Confirm(BaseModel):
    """Form shown to the user before a list edit."""

    confirm: bool = Field(description='Make this change')


def _ask(ctx: Context[ReadOnlyClient, Any], message: str) -> Elicit[Confirm]:
    """Ask the user, not the model, to confirm a change through the MCP client.

    Raises:
        ToolError: If the client can't show the user a confirmation
    """
    capabilities = ctx.client_capabilities
    if capabilities is None or capabilities.elicitation is None:
        raise ToolError("This MCP client can't ask the user to confirm edits, so list edits are disabled")
    return Elicit(message, Confirm)


def _check_confirmed(confirmation: ElicitationResult[Confirm]) -> None:
    """Stop unless the user accepted and ticked confirm.

    Raises:
        ToolError: If the user declined, cancelled, or left confirm unticked
    """
    match confirmation:
        case AcceptedElicitation(data=Confirm(confirm=True)):
            pass
        case _:
            raise ToolError('The user cancelled the change')


def _get_list(client: ReadOnlyClient, name: str) -> CSLList:
    """Look up one of the user's lists by name.

    Raises:
        ToolError: If there's no list with that name
    """
    try:
        return client.lists[name]
    except KeyError:
        raise ToolError(f'Unknown list: {name}') from None


async def _resolve_tracks(client: ReadOnlyClient, track_ids: Sequence[str]) -> dict[str, CSLTrack]:
    """Fetch tracks by id so a confirmation can name them.

    Raises:
        ToolError: If any id doesn't match a track
    """
    if not track_ids:
        return {}
    where = reduce(lambda left, right: left | right, (track_query.id == track_id for track_id in track_ids))
    tracks = client.iter_tracks(where=where, batch_size=min(len(track_ids), client.max_batch_size))
    found = {track.id: track async for track in tracks}
    if missing := [track_id for track_id in track_ids if track_id not in found]:
        raise ToolError(f'Unknown track ids: {", ".join(missing)}')
    return found


def _describe_tracks(verb: str, tracks: Sequence[CSLTrack]) -> str:
    """Name the first few tracks being added or removed for a confirmation prompt."""
    names = [f'{track.name or track.original_name} ({track.original_simple_artist})' for track in tracks]
    shown = ', '.join(names[:MAX_PROMPT_TRACKS])
    more = f', and {len(names) - MAX_PROMPT_TRACKS} more' if len(names) > MAX_PROMPT_TRACKS else ''
    return f'{verb} {len(names)} track{"" if len(names) == 1 else "s"}: {shown}{more}'


def _create_list_sources(client: ReadOnlyClient, name: str, import_lists: list[str] | None) -> list[CSLList]:
    """Check a new list's name and look up the lists it imports from.

    Raises:
        ToolError: If the name is empty or taken, or an import list doesn't exist
    """
    if not name:
        raise ToolError('name must not be empty')
    if name in client.lists:
        raise ToolError(f'A list named {name} already exists')
    return [_get_list(client, source) for source in import_lists or ()]


async def _confirm_create_list(
    ctx: Context[ReadOnlyClient, Any],
    name: str,
    import_lists: list[str] | None = None,
) -> Elicit[Confirm]:
    """Validate a new list and ask the user to confirm creating it."""
    sources = _create_list_sources(_client(ctx), name, import_lists)
    imports = f', importing tracks from {", ".join(source.name for source in sources)}' if sources else ''
    return _ask(ctx, f'Create list "{name}"{imports}?')


@define
class _ListEdit:
    """A validated list edit, with duplicate ids dropped."""

    csl_list: CSLList
    new_name: str | None
    add_ids: list[str]
    remove_ids: list[str]


def _list_edit(
    client: ReadOnlyClient,
    list_name: str,
    new_name: str | None,
    add_track_ids: list[str] | None,
    remove_track_ids: list[str] | None,
) -> _ListEdit:
    """Check a list edit before asking about it.

    Raises:
        ToolError: If the list doesn't exist, nothing changes, the new name is taken, or too many tracks change
    """
    csl_list = _get_list(client, list_name)
    (*add_ids,) = dict.fromkeys(add_track_ids or ())
    (*remove_ids,) = dict.fromkeys(remove_track_ids or ())
    if new_name is None and not add_ids and not remove_ids:
        raise ToolError('Nothing to change')
    if new_name is not None and (not new_name or new_name in client.lists):
        raise ToolError(f'Can\'t rename the list to "{new_name}"')
    if len(add_ids) + len(remove_ids) > MAX_EDIT_TRACKS:
        raise ToolError(f'A single edit can change at most {MAX_EDIT_TRACKS} tracks')
    return _ListEdit(csl_list, new_name, add_ids, remove_ids)


async def _confirm_edit_list(
    ctx: Context[ReadOnlyClient, Any],
    list_name: str,
    new_name: str | None = None,
    add_track_ids: list[str] | None = None,
    remove_track_ids: list[str] | None = None,
) -> Elicit[Confirm]:
    """Validate a list edit and ask the user to confirm it, naming the tracks involved."""
    client = _client(ctx)
    edit = _list_edit(client, list_name, new_name, add_track_ids, remove_track_ids)
    tracks = await _guard(client, _resolve_tracks(client, [*edit.add_ids, *edit.remove_ids]))
    changes = [
        *([f'rename it to "{new_name}"'] if new_name is not None else []),
        *([_describe_tracks('add', [tracks[track_id] for track_id in edit.add_ids])] if edit.add_ids else []),
        *([_describe_tracks('remove', [tracks[track_id] for track_id in edit.remove_ids])] if edit.remove_ids else []),
    ]
    return _ask(ctx, f'Edit list "{list_name}": {"; ".join(changes)}?')


def _add_list_edit_tools(server: MCPServer[ReadOnlyClient]) -> None:
    """Register the list tools. Each asks the user, through a resolver, before changing anything."""

    @server.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=True))
    async def create_list(  # pyright: ignore[reportUnusedFunction]
        ctx: Context[ReadOnlyClient, Any],
        confirmation: Annotated[ElicitationResult[Confirm], Resolve(_confirm_create_list)],
        name: str,
        import_lists: list[str] | None = None,
    ) -> dict[str, Any]:
        """Create a list, after the user confirms.

        Args:
            name: Name of the new list
            import_lists: Names of existing lists to copy tracks from
        """
        _check_confirmed(confirmation)
        client = _client(ctx)
        sources = _create_list_sources(client, name, import_lists)
        with client.confirmed_writes():
            created = await _guard(client, client.create_list(name, *sources))
        logger.info(f'Created list {name}')
        return {**to_json(created)}

    @server.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=True))
    async def edit_list(  # pyright: ignore[reportUnusedFunction]
        ctx: Context[ReadOnlyClient, Any],
        confirmation: Annotated[ElicitationResult[Confirm], Resolve(_confirm_edit_list)],
        list_name: str,
        new_name: str | None = None,
        add_track_ids: list[str] | None = None,
        remove_track_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        """Rename a list, or add and remove tracks, after the user confirms.

        Args:
            list_name: Name of the list to edit
            new_name: New name for the list
            add_track_ids: Ids of tracks to add, from search_tracks
            remove_track_ids: Ids of tracks to remove
        """
        _check_confirmed(confirmation)
        client = _client(ctx)
        edit = _list_edit(client, list_name, new_name, add_track_ids, remove_track_ids)
        with client.confirmed_writes():
            await _guard(
                client,
                client.list_edit(
                    edit.csl_list,
                    name=new_name,
                    add=[CSLTrackRef(track_id) for track_id in edit.add_ids],
                    remove=[CSLTrackRef(track_id) for track_id in edit.remove_ids],
                ),
            )
        await _guard(client, client.refresh_lists())
        logger.info(f'Edited list {list_name}')
        return {**to_json(client.lists[new_name or list_name])}


def build_server(session_path: Path, *, allow_list_edits: bool = False) -> MCPServer[ReadOnlyClient]:
    """Build a read-only MCP server for the db.

    Args:
        session_path: File holding the session cookie, reread before every tool call
        allow_list_edits: Add tools for creating and editing lists, which ask the user to confirm each change

    Returns:
        Server ready to ``run()``
    """

    @asynccontextmanager
    async def lifespan(_server: MCPServer[ReadOnlyClient]) -> AsyncGenerator[ReadOnlyClient]:
        async with ReadOnlyClient(
            session_path=session_path,
            max_query_size=MAX_QUERY_SIZE,
            allow_list_edits=allow_list_edits,
        ) as client:
            yield client

    server = MCPServer[ReadOnlyClient](
        'amqcsl',
        instructions=(
            'Read-only access to the AMQ custom song list db. '
            'Searches refuse queries matching more than 10,000 rows; narrow them with a search term or filter. '
            "`where` and `order_by` take Dynamic LINQ strings using the db's field names, for example "
            '`Name.Contains("Aqours")`, `(Year >= 2020) && (!(Type == "OffVocal"))`, '
            '`Groups.Any(Name.Contains("Liella"))`, `!(ExtraMetas.Any())`, and `Year desc, Id`.'
            + (' Creating and editing lists asks the user to confirm each change.' if allow_list_edits else '')
        ),
        lifespan=lifespan,
    )

    @server.tool(annotations=READ_ONLY)
    def list_groups(ctx: Context[ReadOnlyClient, Any]) -> list[dict[str, Any]]:  # pyright: ignore[reportUnusedFunction]
        """List every group in the db."""
        return [{**to_json(group)} for group in _client(ctx).groups.values()]

    @server.tool(annotations=READ_ONLY)
    def list_lists(ctx: Context[ReadOnlyClient, Any]) -> list[dict[str, Any]]:  # pyright: ignore[reportUnusedFunction]
        """List the user's lists."""
        return [{**to_json(csl_list)} for csl_list in _client(ctx).lists.values()]

    @server.tool(annotations=READ_ONLY)
    async def search_tracks(  # pyright: ignore[reportUnusedFunction]
        ctx: Context[ReadOnlyClient, Any],
        search_term: str = '',
        groups: list[str] | None = None,
        list_name: str | None = None,
        missing_audio: bool = False,
        missing_info: bool = False,
        where: str | None = None,
        order_by: str | None = None,
        limit: int = DEFAULT_LIMIT,
    ) -> dict[str, Any]:
        """Search tracks.

        Args:
            search_term: Text to search for
            groups: Group names to restrict to, from list_groups
            list_name: Only tracks in this list, from list_lists
            missing_audio: Only tracks without audio
            missing_info: Only tracks missing info
            where: Dynamic LINQ filter, e.g. `Name.Contains("Aqours")`
            order_by: Dynamic LINQ sort; include a unique key such as `Id`
            limit: Maximum number of tracks to return
        """
        client = _client(ctx)
        try:
            selected: list[CSLGroup] = [client.groups[name] for name in groups or ()]
            active_list = client.lists[list_name] if list_name is not None else None
        except KeyError as error:
            raise ToolError(f'Unknown group or list: {error.args[0]}') from error
        tracks = client.iter_tracks(
            search_term,
            groups=selected,
            active_list=active_list,
            missing_audio=missing_audio,
            missing_info=missing_info,
            batch_size=_page_size(client, limit),
            where=where,
            order_by=order_by,
        )
        return await _guard(client, _collect(tracks, limit))

    @server.tool(annotations=READ_ONLY)
    async def search_songs(  # pyright: ignore[reportUnusedFunction]
        ctx: Context[ReadOnlyClient, Any],
        search_term: str = '',
        where: str | None = None,
        order_by: str | None = None,
        limit: int = DEFAULT_LIMIT,
    ) -> dict[str, Any]:
        """Search songs.

        Args:
            search_term: Text to search for
            where: Dynamic LINQ filter
            order_by: Dynamic LINQ sort; include a unique key such as `Id`
            limit: Maximum number of songs to return
        """
        client = _client(ctx)
        songs = client.iter_songs(search_term, batch_size=_page_size(client, limit), where=where, order_by=order_by)
        return await _guard(client, _collect(songs, limit))

    @server.tool(annotations=READ_ONLY)
    async def search_artists(  # pyright: ignore[reportUnusedFunction]
        ctx: Context[ReadOnlyClient, Any],
        search_term: str = '',
        where: str | None = None,
        order_by: str | None = None,
        limit: int = DEFAULT_LIMIT,
    ) -> dict[str, Any]:
        """Search artists.

        Args:
            search_term: Text to search for
            where: Dynamic LINQ filter
            order_by: Dynamic LINQ sort; include a unique key such as `Id`
            limit: Maximum number of artists to return
        """
        client = _client(ctx)
        artists = client.iter_artists(search_term, batch_size=_page_size(client, limit), where=where, order_by=order_by)
        return await _guard(client, _collect(artists, limit))

    @server.tool(annotations=READ_ONLY)
    async def get_song(ctx: Context[ReadOnlyClient, Any], song_id: str) -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        """Get a song's full details, including artists and relations."""
        client = _client(ctx)
        song = await _guard(client, client.process(GetSongBundle(CSLTrackRef(song_id))))
        return {**to_json(song)}

    @server.tool(annotations=READ_ONLY)
    async def get_artist(ctx: Context[ReadOnlyClient, Any], artist_id: str) -> dict[str, Any]:  # pyright: ignore[reportUnusedFunction]
        """Get an artist's full details, including groups and members."""
        client = _client(ctx)
        artist = await _guard(client, client.process(GetArtistBundle(CSLTrackRef(artist_id))))
        return {**to_json(artist)}

    @server.tool(annotations=READ_ONLY)
    async def get_track_metadata(ctx: Context[ReadOnlyClient, Any], track_id: str) -> dict[str, Any] | None:  # pyright: ignore[reportUnusedFunction]
        """Get a track's metadata, or null if it has none."""
        client = _client(ctx)
        metadata = await _guard(client, client.process(GetMetadataBundle(CSLTrackRef(track_id))))
        return None if metadata is None else {**to_json(metadata)}

    if allow_list_edits:
        _add_list_edit_tools(server)
    return server
