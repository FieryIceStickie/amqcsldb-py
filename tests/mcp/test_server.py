import json
from pathlib import Path
from typing import Any, cast

import niquests
import pytest
from helpers import load, mock_response, query_params, request_body
from mcp import Client
from mcp.types import CallToolResult, ElicitRequestParams, ElicitResult
from niquests import PreparedRequest as Request
from niquests import Response
from niquests_mock import MockRouter as Router
from typer.testing import CliRunner

from amqcsl.bundles import CreateGroupBundle, CreateListBundle, LogoutBundle
from amqcsl.cli import app
from amqcsl.clients._client_consts import DB_URL
from amqcsl.exceptions import LoginError, ReadOnlyError
from amqcsl.mcp import MAX_QUERY_SIZE, ReadOnlyClient, build_server
from amqcsl.mcp._server import check_read_only
from amqcsl.objects import CSLArtist, CSLMetadata, CSLSong, from_json, to_json
from amqcsl.objects._json_types import JSONArtist, JSONMetadata, JSONSong, JSONType

pytestmark = pytest.mark.asyncio

type Samples = list[dict[str, JSONType]]


@pytest.fixture
def session_path(tmp_path: Path, mock_id: str) -> Path:
    session_path = tmp_path / 'amq_session.txt'
    session_path.write_text(mock_id)
    return session_path


async def call(session_path: Path, tool: str, **arguments: Any) -> Any:
    """Call a tool on a fresh in-memory server, returning its structured result."""
    async with Client(build_server(session_path)) as client:
        result = await client.call_tool(tool, arguments)
    assert not result.is_error, result.content
    return result.structured_content


def error_text(result: CallToolResult) -> str:
    """Get the error text a failed tool call shows the model."""
    assert result.is_error
    return ' '.join(getattr(content, 'text', '') for content in result.content)


async def call_error(session_path: Path, tool: str, **arguments: Any) -> str:
    """Call a tool that should fail, returning the error text shown to the model."""
    async with Client(build_server(session_path)) as client:
        return error_text(await client.call_tool(tool, arguments))


def mock_pages(router: Router, kind: str, samples: Samples, count: int | None = None) -> list[int]:
    """Serve search pages, recording the offset of each request."""
    calls: list[int] = []

    def page(req: Request) -> Response:
        params = json.loads(request_body(req)) if kind == 'tracks' else query_params(req)
        skip, take = int(params['skip']), int(params['take'])
        calls.append(skip)
        return mock_response(200, json={'count': count or len(samples), kind: samples[skip : skip + take]})

    route = router.post(f'/api/{kind}') if kind == 'tracks' else router.get(path=f'/api/{kind}')
    route.mock(side_effect=page)
    return calls


@pytest.fixture(params=['tracks', 'songs', 'artists'])
def kind(request: pytest.FixtureRequest) -> str:
    return request.param


@pytest.fixture
def samples(kind: str) -> Samples:
    return cast(Samples, load(f'idolypride/{kind}'))[:5]


async def test_search_returns_everything_under_limit(
    router: Router,
    session_path: Path,
    kind: str,
    samples: Samples,
) -> None:
    calls = mock_pages(router, kind, samples)
    result = await call(session_path, f'search_{kind}', search_term='test')
    assert [item['id'] for item in result['results']] == [sample['id'] for sample in samples]
    assert result['truncated'] is False
    assert calls == [0]


async def test_search_truncates_to_limit(
    router: Router,
    session_path: Path,
    kind: str,
    samples: Samples,
) -> None:
    calls = mock_pages(router, kind, samples)
    result = await call(session_path, f'search_{kind}', search_term='test', limit=2)
    assert [item['id'] for item in result['results']] == [sample['id'] for sample in samples[:2]]
    assert result['truncated'] is True
    assert calls == [0]


async def test_search_refuses_large_queries_after_first_page(
    router: Router,
    session_path: Path,
    kind: str,
    samples: Samples,
) -> None:
    calls = mock_pages(router, kind, samples, count=MAX_QUERY_SIZE + 1)
    error = await call_error(session_path, f'search_{kind}', search_term='')
    assert 'max query size' in error
    assert calls == [0]


async def test_search_tracks_resolves_groups_and_lists(router: Router, session_path: Path) -> None:
    group = load('groups')[0]
    csl_list = load('lists')[0]
    route = router.post('/api/tracks').mock(return_value=mock_response(200, json={'count': 0, 'tracks': []}))
    await call(session_path, 'search_tracks', groups=[group['name']], list_name=csl_list['name'])
    body = json.loads(request_body(route.calls[0].request))
    assert body['groupFilters'] == [group['id']]
    assert body['activeListId'] == csl_list['id']


async def test_search_tracks_unknown_group(router: Router, session_path: Path) -> None:
    error = await call_error(session_path, 'search_tracks', groups=['Not a group'])
    assert 'Not a group' in error


async def test_list_groups_and_lists(router: Router, session_path: Path) -> None:
    groups = await call(session_path, 'list_groups')
    lists = await call(session_path, 'list_lists')
    assert [group['id'] for group in groups['result']] == [group['id'] for group in load('groups')]
    assert [csl_list['id'] for csl_list in lists['result']] == [csl_list['id'] for csl_list in load('lists')]


async def test_get_song(router: Router, session_path: Path) -> None:
    song = load('idolypride/songs/blueskysummer')
    router.get(path=f'/api/song/{song["id"]}').mock(return_value=mock_response(200, json=song))
    result = await call(session_path, 'get_song', song_id=song['id'])
    assert result == to_json(from_json(cast(JSONSong, song), CSLSong))


async def test_get_artist(router: Router, session_path: Path) -> None:
    artist = load('sunshine/artists/shukasaitou')
    router.get(path=f'/api/artist/{artist["id"]}').mock(return_value=mock_response(200, json=artist))
    result = await call(session_path, 'get_artist', artist_id=artist['id'])
    assert result == to_json(from_json(cast(JSONArtist, artist), CSLArtist))


async def test_get_track_metadata(router: Router, session_path: Path) -> None:
    track_id = 'mock-id-track-sukiforyou-you'
    meta = load('sunshine/metadata/sukiforyou')
    router.get(path=f'/api/track/{track_id}/metadata').mock(return_value=mock_response(200, json=meta))
    result = await call(session_path, 'get_track_metadata', track_id=track_id)
    assert result == {'result': to_json(from_json(cast(JSONMetadata, meta), CSLMetadata))}


async def test_get_track_metadata_none(router: Router, session_path: Path) -> None:
    track_id = 'mock-id-track-sukiforyou-you'
    router.get(path=f'/api/track/{track_id}/metadata').mock(
        return_value=mock_response(404, json=load('errors/no_meta')),
    )
    result = await call(session_path, 'get_track_metadata', track_id=track_id)
    assert result == {'result': None}


async def test_tools_are_read_only(router: Router, session_path: Path) -> None:
    async with Client(build_server(session_path)) as client:
        tools = (await client.list_tools()).tools
    assert tools
    assert all(tool.annotations is not None and tool.annotations.read_only_hint for tool in tools)


async def test_client_refuses_writes(router: Router, session_path: Path) -> None:
    group_route = router.post('/api/group').respond(status_code=200)
    async with ReadOnlyClient(session_path=session_path) as client:
        with pytest.raises(ReadOnlyError):
            await client.process(CreateGroupBundle('New group'))
        with pytest.raises(ReadOnlyError):
            await client.process(LogoutBundle(session_path))
    assert group_route.call_count == 0
    assert router['logout_you'].call_count == 0


@pytest.mark.parametrize(
    ('method', 'path'),
    [
        ('POST', '/api/login'),
        ('PUT', '/api/track/id'),
        ('DELETE', '/api/song/id'),
        ('POST', '/api/track/id/metadata'),
        ('GET', '/api/track/id/other'),
    ],
)
async def test_check_read_only_rejects(method: str, path: str) -> None:
    with pytest.raises(ReadOnlyError):
        check_read_only(niquests.Request(method, f'{DB_URL}{path}').prepare())


async def test_client_rejects_expired_cookie_without_login(router: Router, tmp_path: Path) -> None:
    session_path = tmp_path / 'session.txt'
    session_path.write_text('expired')
    with pytest.raises(LoginError, match='expired'):
        async with ReadOnlyClient(session_path=session_path):
            pass
    assert router['auth_none'].call_count == 1
    assert router['login_you'].call_count == 0
    assert session_path.read_text() == 'expired'


async def test_client_rejects_missing_session_file(router: Router, tmp_path: Path) -> None:
    session_path = tmp_path / 'missing.txt'
    with pytest.raises(LoginError, match='empty'):
        async with ReadOnlyClient(session_path=session_path):
            pass
    assert router['auth_none'].call_count == 0
    assert not session_path.exists()


async def test_server_fails_to_start_with_bad_cookie(router: Router, tmp_path: Path) -> None:
    session_path = tmp_path / 'session.txt'
    session_path.write_text('expired')
    with pytest.raises(Exception):  # noqa: B017
        async with Client(build_server(session_path)):
            pass
    assert router['login_you'].call_count == 0


async def test_server_picks_up_new_cookie_from_file(router: Router, session_path: Path) -> None:
    cookies: list[str] = []

    def page(req: Request) -> Response:
        cookies.append(str((req.headers or {}).get('Cookie')))
        return mock_response(200, json={'count': 0, 'songs': []})

    router.get(path='/api/songs').mock(side_effect=page)
    async with Client(build_server(session_path)) as client:
        await client.call_tool('search_songs', {})
        session_path.write_text('fresh-cookie\n')
        await client.call_tool('search_songs', {})
    assert cookies == ['session-id=mock-session-id', 'session-id=fresh-cookie']


async def test_expired_cookie_mid_session_names_the_session_file(router: Router, session_path: Path) -> None:
    router.get(path='/api/songs').respond(status_code=401)
    error = await call_error(session_path, 'search_songs')
    assert 'expired' in error
    assert str(session_path) in error


async def test_mcp_command_needs_a_session_file(tmp_path: Path) -> None:
    result = CliRunner().invoke(app, ['mcp', '--session-path', str(tmp_path / 'missing.txt')])
    assert result.exit_code == 1
    assert 'does not exist' in result.output


type Prompts = list[str]


def confirming(prompts: Prompts, *, accept: bool = True) -> Any:
    """Build an elicitation callback that records each prompt and accepts or declines it."""

    async def callback(context: Any, params: ElicitRequestParams) -> ElicitResult:
        prompts.append(params.message)
        if accept:
            return ElicitResult(action='accept', content={'confirm': True})
        return ElicitResult(action='decline')

    return callback


def mock_lists(router: Router) -> list[dict[str, Any]]:
    """Serve the user's lists from a mutable copy, so created and renamed lists show up after a refresh."""
    lists: list[dict[str, Any]] = load('lists')
    router['lists'].mock(side_effect=lambda req: mock_response(200, json=lists))  # pyright: ignore[reportUnknownLambdaType]
    return lists


@pytest.fixture(params=['auto', 'legacy'])
def mode(request: pytest.FixtureRequest) -> str:
    """Confirm over both the input-required protocol and the older mid-call elicitation request."""
    return request.param


async def call_editing(
    session_path: Path,
    tool: str,
    callback: Any,
    mode: str = 'auto',
    **arguments: Any,
) -> CallToolResult:
    """Call a tool on a server with list edits on, using the given elicitation callback."""
    server = build_server(session_path, allow_list_edits=True)
    async with Client(server, elicitation_callback=callback, mode=mode) as client:
        return await client.call_tool(tool, arguments)


async def test_list_edit_tools_need_the_flag(router: Router, session_path: Path) -> None:
    async with Client(build_server(session_path)) as client:
        names = {tool.name for tool in (await client.list_tools()).tools}
    assert not names & {'create_list', 'edit_list'}


async def test_create_list_after_confirming(router: Router, session_path: Path, mode: str) -> None:
    lists = mock_lists(router)
    source = lists[0]

    def create(req: Request) -> Response:
        lists.append({'id': 'mock-id-list-new', 'name': 'New list', 'count': source['count']})
        return mock_response(200)

    route = router.post('/api/list').mock(side_effect=create)
    prompts: Prompts = []
    result = await call_editing(
        session_path, 'create_list', confirming(prompts), mode, name='New list', import_lists=[source['name']]
    )
    assert not result.is_error, result.content
    assert prompts == [f'Create list "New list", importing tracks from {source["name"]}?']
    assert json.loads(request_body(route.calls[0].request)) == {'importListIds': [source['id']], 'name': 'New list'}
    assert result.structured_content['id'] == 'mock-id-list-new'


async def test_edit_list_after_confirming(router: Router, session_path: Path, mode: str) -> None:
    lists = mock_lists(router)
    target = lists[0]
    tracks = load('sunshine/tracks')[:2]
    router.post('/api/tracks').mock(return_value=mock_response(200, json={'count': 2, 'tracks': tracks}))

    def edit(req: Request) -> Response:
        target['name'] = 'Renamed'
        return mock_response(200)

    route = router.put(f'/api/list/{target["id"]}').mock(side_effect=edit)
    prompts: Prompts = []
    result = await call_editing(
        session_path,
        'edit_list',
        confirming(prompts),
        mode,
        list_name=target['name'],
        new_name='Renamed',
        add_track_ids=[tracks[0]['id']],
        remove_track_ids=[tracks[1]['id']],
    )
    assert not result.is_error, result.content
    assert prompts == [
        (
            f'Edit list "bocchi": rename it to "Renamed"; '
            f'add 1 track: {tracks[0]["name"]} ({tracks[0]["originalSimpleArtist"]}); '
            f'remove 1 track: {tracks[1]["name"]} ({tracks[1]["originalSimpleArtist"]})?'
        )
    ]
    body = json.loads(request_body(route.calls[0].request))
    assert body['name'] == 'Renamed'
    assert body['addSongIds'] == [tracks[0]['id']]
    assert body['removeSongIds'] == [tracks[1]['id']]
    assert result.structured_content['name'] == 'Renamed'


async def test_declined_edit_sends_nothing(router: Router, session_path: Path, mode: str) -> None:
    route = router.post('/api/list').respond(status_code=200)
    prompts: Prompts = []
    result = await call_editing(session_path, 'create_list', confirming(prompts, accept=False), mode, name='New list')
    assert result.is_error
    assert 'cancelled' in error_text(result)
    assert len(prompts) == 1
    assert route.call_count == 0


async def test_edit_refused_without_elicitation(router: Router, session_path: Path) -> None:
    route = router.post('/api/list').respond(status_code=200)
    async with Client(build_server(session_path, allow_list_edits=True)) as client:
        result = await client.call_tool('create_list', {'name': 'New list'})
    assert result.is_error
    assert "can't ask" in error_text(result)
    assert route.call_count == 0


@pytest.mark.parametrize(
    ('tool', 'arguments', 'message'),
    [
        ('create_list', {'name': 'bocchi'}, 'already exists'),
        ('create_list', {'name': 'New list', 'import_lists': ['Not a list']}, 'Unknown list'),
        ('edit_list', {'list_name': 'Not a list', 'new_name': 'x'}, 'Unknown list'),
        ('edit_list', {'list_name': 'bocchi'}, 'Nothing to change'),
        ('edit_list', {'list_name': 'bocchi', 'new_name': 'MeiHayasaka'}, "Can't rename"),
        ('edit_list', {'list_name': 'bocchi', 'add_track_ids': ['missing']}, 'Unknown track ids: missing'),
    ],
)
async def test_invalid_edits_fail_before_asking(
    router: Router,
    session_path: Path,
    tool: str,
    arguments: dict[str, Any],
    message: str,
) -> None:
    router.post('/api/tracks').mock(return_value=mock_response(200, json={'count': 0, 'tracks': []}))
    prompts: Prompts = []
    result = await call_editing(session_path, tool, confirming(prompts), **arguments)
    assert result.is_error
    assert message in error_text(result)
    assert prompts == []


async def test_list_edits_need_a_confirmed_block(router: Router, session_path: Path) -> None:
    route = router.post('/api/list').respond(status_code=200)
    async with ReadOnlyClient(session_path=session_path, allow_list_edits=True) as client:
        with pytest.raises(ReadOnlyError):
            await client.process(CreateListBundle('New list'))
        with client.confirmed_writes():
            await client.process(CreateListBundle('New list'))
    assert route.call_count == 1


async def test_confirmed_block_does_nothing_without_the_flag(router: Router, session_path: Path) -> None:
    route = router.post('/api/list').respond(status_code=200)
    async with ReadOnlyClient(session_path=session_path) as client:
        with client.confirmed_writes(), pytest.raises(ReadOnlyError):
            await client.process(CreateListBundle('New list'))
    assert route.call_count == 0


async def test_confirmed_block_still_refuses_other_writes(router: Router, session_path: Path) -> None:
    route = router.post('/api/group').respond(status_code=200)
    async with ReadOnlyClient(session_path=session_path, allow_list_edits=True) as client:
        with client.confirmed_writes(), pytest.raises(ReadOnlyError):
            await client.process(CreateGroupBundle('New group'))
    assert route.call_count == 0


@pytest.mark.parametrize('flag', [[], ['--allow-list-edits']])
async def test_mcp_command_passes_list_edit_flag(
    monkeypatch: pytest.MonkeyPatch,
    session_path: Path,
    flag: list[str],
) -> None:
    built: list[bool] = []

    class FakeServer:
        def run(self) -> None:
            pass

    def fake_build(path: Path, *, allow_list_edits: bool = False) -> FakeServer:
        built.append(allow_list_edits)
        return FakeServer()

    monkeypatch.setattr('amqcsl.mcp.build_server', fake_build)
    result = CliRunner().invoke(app, ['mcp', '--session-path', str(session_path), *flag])
    assert result.exit_code == 0, result.output
    assert built == [bool(flag)]
