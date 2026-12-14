"""Track, song, and artist fields confirmed against the database's search filters."""

from datetime import datetime
from typing import final

from attrs import frozen

from amqcsl.objects._obj_consts import ArtistType, SongRelationType, TrackType

from ._expr import CollectionField, ComparableField, Condition, Field, StringField


@final
class TrackRecord:
    """Marks expressions that apply to track searches; never instantiated."""


@final
class SongRecord:
    """Marks expressions that apply to song searches; never instantiated."""


@final
class ArtistRecord:
    """Marks expressions that apply to artist searches; never instantiated."""


@final
class GroupRecord:
    """Marks expressions inside ``track.groups.any(...)``; never instantiated."""


@final
class RelationRecord:
    """Marks expressions inside ``artist.forward_relations.any(...)``; never instantiated."""


@frozen
class GroupFields:
    """Fields of one group, used inside ``track.groups.any(...)``."""

    id: Field[GroupRecord, str]
    name: StringField[GroupRecord]


@frozen
class LinkedSongFields:
    """Fields of a track's linked song."""

    id: Field[TrackRecord, str]
    name: StringField[TrackRecord]
    disambiguation: StringField[TrackRecord]
    created_at: ComparableField[TrackRecord, datetime]


@frozen
class SongFields:
    """Fields available for filtering and ordering :py:meth:`~amqcsl.DBClient.iter_songs`.

    Songs have no update time, so filter new songs with ``created_at``.

    Attributes:
        has_artist_credits: Matches songs with artist credit metadata.
        has_extra_metadata: Matches songs with extra metadata, such as characters.
    """

    id: Field[SongRecord, str]
    name: StringField[SongRecord]
    disambiguation: StringField[SongRecord]
    created_at: ComparableField[SongRecord, datetime]
    has_artist_credits: Condition[SongRecord]
    has_extra_metadata: Condition[SongRecord]


@frozen
class RelatedArtistFields:
    """Fields of the artist on the other side of a relation."""

    id: Field[RelationRecord, str]
    name: StringField[RelationRecord]
    original_name: StringField[RelationRecord]
    disambiguation: StringField[RelationRecord]
    type: Field[RelationRecord, ArtistType]


@frozen
class ForwardRelationFields:
    """Fields of one relation inside ``artist.forward_relations.any(...)``.

    The database only exposes the relation's own side here, so the related artist can't be filtered on;
    search for that artist's ``reverse_relations`` instead.
    """

    type: Field[RelationRecord, SongRelationType]


@frozen
class ReverseRelationFields:
    """Fields of one relation inside ``artist.reverse_relations.any(...)``.

    Attributes:
        artist: The other artist in the relation, such as the group a member belongs to.
    """

    type: Field[RelationRecord, SongRelationType]
    artist: RelatedArtistFields


@frozen
class ArtistFields:
    """Fields available for filtering and ordering :py:meth:`~amqcsl.DBClient.iter_artists`.

    ``forward_relations`` are relations this artist has to others, like a group's members, and
    ``reverse_relations`` are other artists' relations to this one, like the groups a member is in.
    """

    id: Field[ArtistRecord, str]
    name: StringField[ArtistRecord]
    original_name: StringField[ArtistRecord]
    disambiguation: StringField[ArtistRecord]
    type: Field[ArtistRecord, ArtistType]
    created_at: ComparableField[ArtistRecord, datetime]
    updated_at: ComparableField[ArtistRecord, datetime]
    forward_relations: CollectionField[ArtistRecord, RelationRecord, ForwardRelationFields]
    reverse_relations: CollectionField[ArtistRecord, RelationRecord, ReverseRelationFields]


@frozen
class TrackFields:
    """Fields available for filtering and ordering :py:meth:`~amqcsl.DBClient.iter_tracks`.

    Attributes:
        has_song: Matches tracks linked to a song; use ``~track.has_song`` for unlinked tracks.
    """

    id: Field[TrackRecord, str]
    name: StringField[TrackRecord]
    original_name: StringField[TrackRecord]
    original_simple_artist: StringField[TrackRecord]
    album: StringField[TrackRecord]
    original_album: StringField[TrackRecord]
    track_number: ComparableField[TrackRecord, int]
    track_total: ComparableField[TrackRecord, int]
    disc_number: ComparableField[TrackRecord, int]
    disc_total: ComparableField[TrackRecord, int]
    year: ComparableField[TrackRecord, int]
    type: Field[TrackRecord, TrackType]
    disabled: Field[TrackRecord, bool]
    created_at: ComparableField[TrackRecord, datetime]
    updated_at: ComparableField[TrackRecord, datetime]
    song: LinkedSongFields
    has_song: Condition[TrackRecord]
    groups: CollectionField[TrackRecord, GroupRecord, GroupFields]


#: Fields for building ``where`` and ``order_by`` in :py:meth:`~amqcsl.DBClient.iter_tracks`
track = TrackFields(
    id=Field('Id'),
    name=StringField('Name'),
    original_name=StringField('OriginalName'),
    original_simple_artist=StringField('OriginalSimpleArtist'),
    album=StringField('Album'),
    original_album=StringField('OriginalAlbum'),
    track_number=ComparableField('TrackNumber'),
    track_total=ComparableField('TrackTotal'),
    disc_number=ComparableField('DiscNumber'),
    disc_total=ComparableField('DiscTotal'),
    year=ComparableField('Year'),
    type=Field('Type'),
    disabled=Field('Disabled'),
    created_at=ComparableField('CreatedAt'),
    updated_at=ComparableField('UpdatedAt'),
    song=LinkedSongFields(
        id=Field('Song.Id'),
        name=StringField('Song.Name'),
        disambiguation=StringField('Song.Disambiguation'),
        created_at=ComparableField('Song.CreatedAt'),
    ),
    has_song=Condition('Song != null'),
    groups=CollectionField('Groups', GroupFields(id=Field('Id'), name=StringField('Name'))),
)

#: Fields for building ``where`` and ``order_by`` in :py:meth:`~amqcsl.DBClient.iter_songs`
song = SongFields(
    id=Field('Id'),
    name=StringField('Name'),
    disambiguation=StringField('Disambiguation'),
    created_at=ComparableField('CreatedAt'),
    has_artist_credits=Condition('ArtistCredits.Any()'),
    has_extra_metadata=Condition('ExtraMetas.Any()'),
)

_reverse_relation = ReverseRelationFields(
    type=Field('Type'),
    artist=RelatedArtistFields(
        id=Field('Artist.Id'),
        name=StringField('Artist.Name'),
        original_name=StringField('Artist.OriginalName'),
        disambiguation=StringField('Artist.Disambiguation'),
        type=Field('Artist.Type'),
    ),
)

#: Fields for building ``where`` and ``order_by`` in :py:meth:`~amqcsl.DBClient.iter_artists`
artist = ArtistFields(
    id=Field('Id'),
    name=StringField('Name'),
    original_name=StringField('OriginalName'),
    disambiguation=StringField('Disambiguation'),
    type=Field('Type'),
    created_at=ComparableField('CreatedAt'),
    updated_at=ComparableField('UpdatedAt'),
    forward_relations=CollectionField('ForwardRelations', ForwardRelationFields(type=Field('Type'))),
    reverse_relations=CollectionField('ReverseRelations', _reverse_relation),
)
