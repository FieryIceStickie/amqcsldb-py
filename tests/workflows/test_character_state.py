import json
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from amqcsl.objects import CSLArtistSample, CSLTrack
from amqcsl.workflows import character as cm


def test_round_trip_and_missing_file(tmp_path: Path, track: CSLTrack) -> None:
    path = tmp_path / 'script.state.json'
    assert cm.CharacterState.load(path) == cm.CharacterState()
    state = cm.CharacterState(last_run=datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone(timedelta(hours=10))))
    state.exclude([CSLArtistSample('artist-id', 'Artist', 'Artist', None, 1)])
    state.ignore(track)
    state.save(path)
    loaded = cm.CharacterState.load(path)
    assert loaded == state
    assert loaded.last_run is not None and loaded.last_run.tzinfo is UTC
    assert json.loads(path.read_text()) == {
        'last_run': '2026-01-01T17:04:05+00:00',
        'excluded_artists': {'artist-id': 'Artist'},
        'ignored_tracks': {track.id: track.name},
    }
    assert [*tmp_path.iterdir()] == [path]


def test_forget_artists() -> None:
    state = cm.CharacterState({'a': 'A', 'b': 'B'})
    state.forget_artists(['a', 'missing'])
    assert state.excluded_artists == {'b': 'B'}


@pytest.mark.parametrize(
    ('data', 'error'),
    [
        ({'excluded_artists': []}, TypeError),
        ({'ignored_tracks': {'id': 1}}, TypeError),
        ({'last_run': 1}, TypeError),
        ({'last_run': 'not a date'}, ValueError),
        ({'last_run': '2026-01-02T03:04:05'}, ValueError),
    ],
)
def test_malformed_state_is_rejected(data: dict[str, Any], error: type[Exception]) -> None:
    with pytest.raises(error):
        cm.CharacterState.from_json(data)


def test_load_rejects_non_object(tmp_path: Path) -> None:
    path = tmp_path / 'state.json'
    path.write_text('[]')
    with pytest.raises(TypeError, match='object'):
        cm.CharacterState.load(path)


def test_failed_save_keeps_existing_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / 'state.json'
    path.write_text('original')

    def fail(*_: object, **__: object) -> None:
        raise OSError('disk full')

    monkeypatch.setattr('amqcsl.workflows.character._state.os.replace', fail)
    with pytest.raises(OSError, match='disk full'):
        cm.CharacterState().save(path)
    assert path.read_text() == 'original'
    assert [*tmp_path.iterdir()] == [path]
