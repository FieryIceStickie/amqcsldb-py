from collections.abc import Callable
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest

from amqcsl.query import Condition, artist, song, track
from amqcsl.query._expr import render_order_by, render_value, render_where


@pytest.mark.parametrize(
    ('condition', 'expected'),
    [
        (track.year == 2024, 'Year == 2024'),
        (track.year != 2024, 'Year != 2024'),
        (track.year < 2024, 'Year < 2024'),
        (track.year <= 2024, 'Year <= 2024'),
        (track.year > 2024, 'Year > 2024'),
        (track.year >= 2024, 'Year >= 2024'),
        (track.year == None, 'Year == null'),
        (track.disabled == True, 'Disabled == true'),
        (track.type == 'OffVocal', 'Type == "OffVocal"'),
        (track.name == track.original_name, 'Name == OriginalName'),
        (track.song.name == 'Song', 'Song.Name == "Song"'),
        (track.id == 'track-id', 'Id == "track-id"'),
        (track.has_song, 'Song != null'),
    ],
)
def test_comparisons_render_dynamic_linq(condition: Condition[Any], expected: str) -> None:
    assert str(condition) == expected


def test_combinations_are_parenthesized() -> None:
    a, b, c = track.year == 1, track.year == 2, track.year == 3
    assert str(a & b | ~c) == '((Year == 1) && (Year == 2)) || (!(Year == 3))'
    assert str(a | b & c) == '(Year == 1) || ((Year == 2) && (Year == 3))'


def _and(condition: Condition[Any]) -> object:
    return condition and condition


def _not(condition: Condition[Any]) -> object:
    return not condition


def _chained(_: Condition[Any]) -> object:
    return 1 < track.year < 3


@pytest.mark.parametrize('use', [_and, _not, _chained])
def test_conditions_cannot_be_used_as_bools(use: Callable[[Condition[Any]], object]) -> None:
    with pytest.raises(TypeError, match='&, |, and ~'):
        use(track.year == 1)


def test_strings_are_escaped() -> None:
    assert render_value('a"b\\c') == '"a\\"b\\\\c"'
    assert str(track.name == 'He said "hi"') == 'Name == "He said \\"hi\\""'


@pytest.mark.parametrize(
    ('method', 'expected'),
    [('contains', 'Contains'), ('startswith', 'StartsWith'), ('endswith', 'EndsWith')],
)
def test_string_methods_and_ignore_case(method: str, expected: str) -> None:
    assert str(getattr(track.name, method)('Live')) == f'Name.{expected}("Live")'
    assert str(getattr(track.name, method)('Live', ignore_case=True)) == f'Name.ToLower().{expected}("live")'


def test_datetimes_render_as_utc_with_microseconds() -> None:
    plus_ten = timezone(timedelta(hours=10))
    when = datetime(2026, 1, 2, 13, 4, 5, 678901, tzinfo=plus_ten)
    assert (
        str(track.updated_at >= when)
        == 'UpdatedAt >= DateTime(2026, 1, 2, 3, 4, 5, 678, DateTimeKind.Utc).AddTicks(9010)'
    )
    whole_ms = datetime(2026, 1, 2, 3, 4, 5, 678000, tzinfo=UTC)
    assert render_value(whole_ms) == 'DateTime(2026, 1, 2, 3, 4, 5, 678, DateTimeKind.Utc)'
    assert (
        render_value(whole_ms.replace(microsecond=1))
        == 'DateTime(2026, 1, 2, 3, 4, 5, 0, DateTimeKind.Utc).AddTicks(10)'
    )
    assert render_value(datetime(2026, 1, 2, tzinfo=UTC)) == 'DateTime(2026, 1, 2, 0, 0, 0, 0, DateTimeKind.Utc)'
    with pytest.raises(ValueError, match='timezone'):
        _ = track.updated_at >= datetime(2026, 1, 2)  # noqa: DTZ001 -- naive datetimes are rejected


def test_collections_match_any_element() -> None:
    assert str(track.groups.any()) == 'Groups.Any()'
    assert str(track.groups.any(lambda group: group.name.contains('Liella'))) == 'Groups.Any(Name.Contains("Liella"))'
    assert str(track.groups.any(lambda group: group.id == 'g')) == 'Groups.Any(Id == "g")'


def test_where_and_order_by_rendering() -> None:
    assert render_where(None) == ''
    assert render_where('Year > 1') == 'Year > 1'
    assert render_where(track.year > 1) == 'Year > 1'
    assert render_order_by(None) == ''
    assert render_order_by('Name desc') == 'Name desc'
    assert render_order_by(track.name) == 'Name'
    assert render_order_by(track.created_at.desc()) == 'CreatedAt desc'
    assert render_order_by([track.created_at.desc(), track.song.name, 'Id']) == 'CreatedAt desc, Song.Name, Id'


def test_fields_stay_hashable() -> None:
    assert len({track.name, track.name, track.album}) == 2


@pytest.mark.parametrize(
    ('condition', 'expected'),
    [
        (song.name.contains('Aqours'), 'Name.Contains("Aqours")'),
        (song.disambiguation == None, 'Disambiguation == null'),
        (
            song.created_at >= datetime(2026, 1, 2, tzinfo=UTC),
            'CreatedAt >= DateTime(2026, 1, 2, 0, 0, 0, 0, DateTimeKind.Utc)',
        ),
        (song.has_artist_credits, 'ArtistCredits.Any()'),
        (~song.has_extra_metadata, '!(ExtraMetas.Any())'),
        (artist.type == 'Group', 'Type == "Group"'),
        (artist.original_name == artist.name, 'OriginalName == Name'),
        (
            artist.updated_at < datetime(2026, 1, 2, tzinfo=UTC),
            'UpdatedAt < DateTime(2026, 1, 2, 0, 0, 0, 0, DateTimeKind.Utc)',
        ),
        (artist.forward_relations.any(), 'ForwardRelations.Any()'),
        (
            artist.forward_relations.any(lambda relation: relation.type == 'GroupMember'),
            'ForwardRelations.Any(Type == "GroupMember")',
        ),
        (
            artist.reverse_relations.any(
                lambda relation: (relation.type == 'GroupMember') & relation.artist.name.contains('Liella')
            ),
            'ReverseRelations.Any((Type == "GroupMember") && (Artist.Name.Contains("Liella")))',
        ),
        (
            artist.reverse_relations.any(lambda relation: relation.artist.type == 'Group'),
            'ReverseRelations.Any(Artist.Type == "Group")',
        ),
    ],
)
def test_song_and_artist_fields(condition: Condition[Any], expected: str) -> None:
    assert str(condition) == expected


def test_song_and_artist_ordering() -> None:
    assert render_order_by([song.created_at.desc(), song.id]) == 'CreatedAt desc, Id'
    assert render_order_by([artist.updated_at, artist.name.desc()]) == 'UpdatedAt, Name desc'
