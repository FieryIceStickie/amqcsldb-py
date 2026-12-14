import asyncio
import json
from pathlib import Path

import pytest
from attrs import evolve
from helpers import mock_response
from niquests_mock import MockRouter as Router
from rich.progress import Progress
from typer.testing import CliRunner

from amqcsl.cli import app
from amqcsl.cli._queue import _watch_progress  # type: ignore[reportPrivateUsage]
from amqcsl.objects import CSLExtraMetadata, CSLSong, CSLTrack
from amqcsl.queues import GroupedQueue, StandardQueue


@pytest.mark.parametrize('queue_class', [StandardQueue, GroupedQueue])
def test_display_loads_saved_queue_without_network(
    tmp_path: Path,
    track: CSLTrack,
    queue_class: type[StandardQueue] | type[GroupedQueue],
) -> None:
    queue = queue_class()
    queue.track_edit(track, name='Proposed name')
    path = tmp_path / 'queue.json'
    with path.open('w') as stream:
        queue.to_file(stream)
    original = path.read_bytes()
    result = CliRunner().invoke(app, ['queue', 'display', str(path)])
    assert result.exit_code == 0, result.output
    assert 'Proposed name' in result.output and track.id in result.output
    assert path.read_bytes() == original


@pytest.mark.parametrize('queue_class', [StandardQueue, GroupedQueue])
@pytest.mark.parametrize('failure', [False, True])
def test_run_processes_bundles_and_outputs_remaining_work(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    router: Router,
    track: CSLTrack,
    username: str,
    password: str,
    queue_class: type[StandardQueue] | type[GroupedQueue],
    failure: bool,
) -> None:
    monkeypatch.chdir(tmp_path)
    for name in ('AMQ_USERNAME', 'AMQ_PASSWORD', 'SESSION_PATH'):
        monkeypatch.delenv(name, raising=False)
    (tmp_path / '.env').write_text(f'AMQ_USERNAME={username}\nAMQ_PASSWORD={password}\nSESSION_PATH=cli-session.txt\n')
    queue = queue_class()
    queue.track_edit(track, name='Proposed name')
    path = tmp_path / 'queue.json'
    with path.open('w') as stream:
        queue.to_file(stream)
    original = path.read_bytes()
    edit = router.put(path=f'/api/track/{track.id}').mock(return_value=mock_response(500 if failure else 200))
    result = CliRunner().invoke(app, ['queue', 'run', str(path)])
    assert (result.exit_code != 0) is failure, result.output
    assert edit.call_count == 1
    assert router['login_you'].called
    assert (tmp_path / 'cli-session.txt').exists()
    restored = queue_class.from_json(json.loads(result.stdout))
    assert len(restored) == int(failure)
    assert ('0/1' if failure else '1/1') in result.stderr
    assert path.read_bytes() == original


@pytest.mark.asyncio
async def test_run_progress_counts_finished_bundles_while_running(track: CSLTrack) -> None:
    queue = StandardQueue()
    queue.track_edit(track, name='First')
    queue.track_edit(evolve(track, id='other-track'), name='Second')
    progress = Progress(disable=True)
    task = progress.add_task('Running queue', total=2)
    watcher = asyncio.create_task(_watch_progress(queue, 2, progress, task))
    await asyncio.sleep(0)
    assert progress.tasks[0].completed == 0
    (first,) = next(iter(queue)).bundles[:1]
    queue.complete(first)
    await asyncio.sleep(0.3)
    watcher.cancel()
    await asyncio.gather(watcher, return_exceptions=True)
    assert progress.tasks[0].completed == 1


@pytest.mark.parametrize('command', ['run', 'display'])
@pytest.mark.parametrize(
    'document',
    ['not json', '[]', '{"queue_type": "unknown"}', '{"queue_type": "grouped", "version": "9.0"}'],
)
def test_invalid_queue_is_rejected_before_execution(tmp_path: Path, command: str, document: str) -> None:
    path = tmp_path / 'queue.json'
    path.write_text(document)
    result = CliRunner().invoke(app, ['queue', command, str(path)])
    assert result.exit_code == 2
    assert 'Cannot load queue' in result.output
    assert path.read_text() == document


def test_run_requires_a_session_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    router: Router,
    track: CSLTrack,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv('SESSION_PATH', raising=False)
    queue = StandardQueue()
    queue.track_edit(track, name='Proposed name')
    path = tmp_path / 'queue.json'
    with path.open('w') as stream:
        queue.to_file(stream)
    result = CliRunner().invoke(app, ['queue', 'run', str(path)])
    assert result.exit_code == 2
    assert 'SESSION_PATH is required' in result.output
    assert not router['login_you'].called and not router['auth_you'].called


@pytest.mark.parametrize('command', ['run', 'display'])
def test_queue_command_requires_an_existing_file(tmp_path: Path, command: str) -> None:
    for path in (tmp_path, tmp_path / 'missing.json'):
        result = CliRunner().invoke(app, ['queue', command, str(path)])
        assert result.exit_code == 2


def test_display_filters_grouped_queue(tmp_path: Path, track: CSLTrack) -> None:
    removal = evolve(track, id='track-removal')
    song = CSLSong('song-edit', 'Song', None, '2026-01-01', [], [])
    queue = GroupedQueue()
    queue.track_edit(evolve(track, id='track-edit'), name='Edited')
    queue.track_remove_metadata(removal, CSLExtraMetadata('extra', 2, 'Character', 'Old character'))
    queue.song_edit(song, 'New name', None)
    path = tmp_path / 'queue.json'
    with path.open('w') as stream:
        queue.to_file(stream)

    def shown(*args: str) -> list[str]:
        result = CliRunner().invoke(app, ['queue', 'display', str(path), *args])
        assert result.exit_code == 0, result.output
        return [target for target in ('track-edit', 'track-removal', 'song-edit') if target in result.output]

    assert shown() == ['track-edit', 'track-removal', 'song-edit']
    assert shown('--kind', 'tracks') == ['track-edit', 'track-removal']
    assert shown('--kind=tracks,songs') == ['track-edit', 'track-removal', 'song-edit']
    assert shown('--kind', 'songs, tracks') == ['track-edit', 'track-removal', 'song-edit']
    assert shown('--kind', 'tracks', '--kind', 'songs') == ['track-edit', 'track-removal', 'song-edit']
    assert shown('--only-metadata-removals') == ['track-removal']
    assert shown('--kind', 'songs', '--only-metadata-removals') == []


@pytest.mark.parametrize('args', [['--kind', 'tracks'], ['--only-metadata-removals']])
def test_display_filters_reject_standard_queue(tmp_path: Path, track: CSLTrack, args: list[str]) -> None:
    queue = StandardQueue()
    queue.track_edit(track, name='Proposed name')
    path = tmp_path / 'queue.json'
    with path.open('w') as stream:
        queue.to_file(stream)
    result = CliRunner().invoke(app, ['queue', 'display', str(path), *args])
    assert result.exit_code == 2
    assert 'only supported for grouped queues' in result.output


def test_display_rejects_unknown_kind(tmp_path: Path, track: CSLTrack) -> None:
    queue = GroupedQueue()
    queue.track_edit(track, name='Proposed name')
    path = tmp_path / 'queue.json'
    with path.open('w') as stream:
        queue.to_file(stream)
    result = CliRunner().invoke(app, ['queue', 'display', str(path), '--kind=tracks,albums'])
    assert result.exit_code == 2
    assert "Unknown kind 'albums'" in result.output
