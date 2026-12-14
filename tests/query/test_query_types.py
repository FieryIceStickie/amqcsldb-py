# pyright: reportUnnecessaryTypeIgnoreComment=true
"""Type-level checks that conditions can't be used with the wrong kind of search.

Each misuse below ignores exactly the error it should cause. With unnecessary ignores reported in this
file, ``basedpyright`` fails if any of these mistakes stops being a type error.
"""

from datetime import UTC, datetime

from amqcsl import AsyncDBClient, DBClient
from amqcsl.query import artist, song, track


def misuses(client: DBClient, aclient: AsyncDBClient) -> None:
    """Never called; only type checked."""
    client.iter_artists('', where=track.name == 'x')  # pyright: ignore[reportArgumentType]
    client.iter_songs('', where=artist.type == 'Group')  # pyright: ignore[reportArgumentType]
    client.iter_tracks(where=song.has_extra_metadata)  # pyright: ignore[reportArgumentType]
    aclient.iter_artists('', where=track.has_song)  # pyright: ignore[reportArgumentType]
    client.iter_tracks(order_by=artist.name)  # pyright: ignore[reportArgumentType]
    client.iter_tracks(order_by=[track.name, song.id])  # pyright: ignore[reportArgumentType]
    client.iter_songs('', order_by=track.created_at.desc())  # pyright: ignore[reportArgumentType]
    print((track.year == 1) & (artist.name == 'x'))  # pyright: ignore[reportOperatorIssue, reportUnknownArgumentType]
    print((song.name == 'x') | track.has_song)  # pyright: ignore[reportOperatorIssue, reportUnknownArgumentType]
    print(track.name == artist.name)  # pyright: ignore[reportOperatorIssue, reportUnknownArgumentType]
    track.groups.any(lambda group: track.name == 'x')  # pyright: ignore[reportArgumentType]
    artist.forward_relations.any(lambda relation: artist.type == 'Group')  # pyright: ignore[reportArgumentType]
    # A forward relation's artist is the artist being searched, so the field isn't offered.
    artist.forward_relations.any(lambda relation: relation.artist.name == 'x')  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType, reportUnknownLambdaType]
    print(track.year >= 'recent')  # pyright: ignore[reportOperatorIssue, reportUnknownArgumentType]
    # A literal outside the field's choices falls back to str.__eq__ and types as bool, which isn't a filter.
    client.iter_tracks(where=track.type == 'Group')  # pyright: ignore[reportArgumentType]
    client.iter_artists('', where=artist.type == 'Vocal')  # pyright: ignore[reportArgumentType]


def correct_uses(client: DBClient) -> None:
    """Never called; these must type check without ignores."""
    since = datetime(2026, 1, 1, tzinfo=UTC)
    client.iter_tracks(where=(track.updated_at >= since) & track.groups.any(lambda g: g.name == 'x'))
    client.iter_tracks(order_by=[track.created_at.desc(), track.id, 'Name'])
    client.iter_songs('', where=~song.has_extra_metadata, order_by=song.id)
    client.iter_artists(
        '',
        where=artist.reverse_relations.any(lambda r: (r.type == 'GroupMember') & (r.artist.type == 'Group')),
        order_by=[artist.name.desc(), artist.id],
    )
    client.iter_artists('', where='Name == "x"', order_by='Id')


def test_type_checks_run_under_basedpyright() -> None:
    """The checks above are enforced by basedpyright; this keeps the module importable under pytest."""
    assert callable(misuses) and callable(correct_uses)
