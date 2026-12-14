import logging
import time
from collections.abc import Generator, Iterable, Iterator, Sequence
from contextlib import nullcontext
from os import PathLike
from pathlib import Path
from types import TracebackType
from typing import Any, Self, TextIO

import niquests
from attrs import define, field
from attrs.validators import gt

from amqcsl.bundles._core import Items, StreamingBundle
from amqcsl.bundles._misc import (
    AddAudioBundle,
    AuthBundle,
    Bundle,
    CreateAlbumBundle,
    CreateGroupBundle,
    CreateListBundle,
    CSLGroups,
    CSLLists,
    GetArtistBundle,
    GetMetadataBundle,
    GetSongBundle,
    GroupBundle,
    GroupDeleteBundle,
    GroupEditBundle,
    ImportAudioBundle,
    ListBundle,
    ListDeleteBundle,
    ListEditBundle,
    LogoutBundle,
    SongAddMetadataBundle,
    SongDeleteBundle,
    SongDeleteMetadataBundle,
    SongEditBundle,
    TrackAddMetadataBundle,
    TrackDeleteMetadataBundle,
    TrackEditBundle,
)
from amqcsl.bundles._pages import (
    IterArtistsBundle,
    IterSongsBundle,
    IterTracksBundle,
)
from amqcsl.clients._http_utils import MultipartUpload, reject_redirect, request_options, retry_delay
from amqcsl.exceptions import ClientDoesNotExistError
from amqcsl.objects._db_types import (
    AlbumTrack,
    CSLArtist,
    CSLArtistSample,
    CSLExtraMetadata,
    CSLGroup,
    CSLList,
    CSLMetadata,
    CSLSong,
    CSLSongArtistCredit,
    CSLSongSample,
    CSLTrack,
    CSLTrackRef,
    Metadata,
    NewSong,
    TrackPutArtistCredit,
)
from amqcsl.objects._obj_consts import TrackType
from amqcsl.query._expr import OrderBy, Where
from amqcsl.query._fields import ArtistRecord, SongRecord, TrackRecord
from amqcsl.queues._core import Queue, QueueGroup, save_recovery

from ._client_consts import DB_URL

logger = logging.getLogger('amqcsl.client')


@define
class DBClient:
    """Client for accessing the db.
    If session cookie is valid, username and password may be omitted.
    """

    #: DB username
    username: str | None = None
    #: DB password
    password: str | None = None
    #: Required filepath to look for/store the session cookie
    session_path: Path = field(converter=Path, kw_only=True)
    _client: niquests.Session | None = field(default=None, init=False, repr=False)

    #: Maximum batch size when querying db
    max_batch_size: int = field(default=100, validator=gt(0))
    #: Maximum number of queries when iterating
    max_query_size: int = field(default=1500, validator=gt(0))

    _lists: CSLLists | None = None
    _groups: CSLGroups | None = None

    def is_sync(self) -> bool:
        """Check for if client is synchronous

        Returns:
            True
        """
        return True

    @property
    def client(self) -> niquests.Session:
        """Underlying niquests.Session"""
        if self._client is None:
            raise ClientDoesNotExistError
        return self._client

    def _send_request(self, req: niquests.PreparedRequest) -> niquests.Response:
        """Send a prepared request with operation-specific timeouts and reject redirects.

        Transient read failures are retried.
        """
        attempt = 0
        while True:
            body = req.body
            try:
                with body.opened() if isinstance(body, MultipartUpload) else nullcontext():
                    outcome = self.client.send(req, **request_options(req))
            except niquests.exceptions.RequestException as error:
                outcome = error
            if (delay := retry_delay(req, outcome, attempt)) is None:
                break
            attempt += 1
            logger.warning('Retrying %s %s in %ss after %r', req.method, req.url, delay, outcome)
            time.sleep(delay)
        if isinstance(outcome, Exception):
            raise outcome
        reject_redirect(outcome)
        return outcome

    def process[R](self, bundle: Bundle[R]) -> R:
        """Processes a bundle (Mainly for internal use)

        Args:
            bundle: Bundle

        Returns:
            Output of the bundle
        """
        logger.debug(f'Processing {type(bundle)}')
        client = self.client
        g = bundle.vendor(client)
        res: niquests.Response | Sequence[niquests.Response] | None = None
        try:
            while True:
                try:
                    req = g.send(res)  # type: ignore[reportArgumentType]
                except StopIteration as e:
                    return e.value
                match req:
                    case Items():
                        raise TypeError('Use a streaming iterator or .collect() for streaming bundles')
                    case niquests.PreparedRequest():
                        res = self._send_request(req)
                    case reqs:
                        res = [self._send_request(req) for req in reqs]
        finally:
            g.close()

    def _process_queue_group(
        self,
        queue: Queue[Any],
        group: QueueGroup,
        *,
        stop_if_err: bool,
    ) -> None:
        """Execute children sequentially, skipping the rest after a request error.

        Args:
            queue: Queue to update after each successful child.
            group: Ordered snapshot of pending children.
            stop_if_err: Whether request errors propagate instead of being logged.
        """
        for bundle in group.bundles:
            try:
                self.process(bundle)
            except niquests.exceptions.RequestException:
                logger.exception('Queued bundle %r failed', bundle)
                if stop_if_err:
                    raise
                return
            queue.complete(bundle)

    def process_queue(
        self,
        queue: Queue[Any],
        *,
        save_to: TextIO | None = None,
        stop_if_err: bool = True,
    ) -> None:
        """Send pending groups sequentially and save unfinished work to a text stream.

        A failed group skips its remaining children. Successful bundles are removed
        immediately; failed and unattempted bundles remain queued.

        Args:
            queue: Independent queue to process and update.
            save_to: Recovery output stream, or None for the current stdout. Written
                at its current position and left open, including after success.
            stop_if_err: Propagate request errors when True. When False, log them
                and continue with other groups. Programming errors always propagate.

        Raises:
            RuntimeError: The queue is already processing.
            ExceptionGroup: Execution and recovery output both fail.
        """
        with queue.processing() as groups:
            changes_lists, changes_groups = queue.changes_lists(), queue.changes_groups()
            logger.info('Processing %s queued edits', len(queue))
            error: BaseException | None = None
            try:
                for group in groups:
                    self._process_queue_group(queue, group, stop_if_err=stop_if_err)
            except BaseException as caught:
                error = caught
                raise
            finally:
                if changes_lists:
                    self._lists = None
                if changes_groups:
                    self._groups = None
                save_recovery(queue, save_to, error)

    # --- Initialization ---

    def __enter__(self) -> Self:
        logger.info('Creating client')
        self._client = niquests.Session(base_url=DB_URL, timeout=(10, 30))
        try:
            logger.info('Verifying permissions')
            bundle = AuthBundle(self.username, self.password, self.session_path)
            self.process(bundle)
        except Exception:
            self._client.close()
            raise
        else:
            return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ):
        try:
            if exc_type is None:
                logger.info('Closing client')
            else:
                if isinstance(exc_val, niquests.exceptions.HTTPError) and exc_val.response is not None:
                    try:
                        error_data = exc_val.response.json()
                        logger.error('JSON given with error, check logs', extra={'data': error_data})
                    except ValueError:
                        logger.error('No JSON given with error')
                logger.error('Exception encountered, closing client')

        finally:
            if self._client:
                self._client.close()

    def logout(self):
        """Logout the client

        Raises:
            AMQCSLError: niquests client doesn't exist yet
        """
        bundle = LogoutBundle(self.session_path)
        self.process(bundle)

    # --- Batch DB reading ---

    @property
    def lists(self) -> CSLLists:
        """Dictionary of user's lists, indexed by name"""
        if self._lists is None:
            bundle = ListBundle()
            self._lists = self.process(bundle)
        return self._lists

    @property
    def groups(self) -> CSLGroups:
        """Dictionary of DB groups, indexed by name"""
        if self._groups is None:
            bundle = GroupBundle()
            self._groups = self.process(bundle)
        return self._groups

    def _process_stream[R](
        self,
        bundle: StreamingBundle[R],
    ) -> Generator[R, None, None]:
        """Execute HTTP events and expose item events without buffering query results."""
        logger.debug(f'Processing {type(bundle)}')
        vendor = bundle.vendor(self.client)
        reply: niquests.Response | list[niquests.Response] | None = None
        try:
            while True:
                try:
                    event = vendor.send(reply)
                except StopIteration:
                    return
                match event:
                    case Items(values=values):
                        yield from values
                        reply = None
                    case niquests.PreparedRequest():
                        reply = self._send_request(event)
                    case _:
                        reply = [self._send_request(request) for request in event]
        finally:
            vendor.close()

    def iter_tracks(
        self,
        search_term: str = '',
        *,
        groups: Iterable[CSLGroup] = (),
        active_list: CSLList | None = None,
        missing_audio: bool = False,
        missing_info: bool = False,
        from_active_list: bool | None = None,
        batch_size: int = 50,
        where: Where[TrackRecord] | None = None,
        order_by: OrderBy[TrackRecord] | None = None,
    ) -> Iterator[CSLTrack]:
        """Iterate over tracks matching search parameters

        Args:
            search_term: Search term
            groups: List of groups to restrict to, leave empty if no restriction
            active_list: List to restrict search by
            missing_audio: Restrict to songs without audio
            missing_info: Restrict to songs missing info
            from_active_list: Restrict to songs from active list, defaults to True if active_list is given and False otherwise
            batch_size: How many tracks to query at once (page size)
            where: Filter evaluated by the database, built from :py:data:`amqcsl.query.track` or a raw
                Dynamic LINQ string
            order_by: Sort keys from :py:data:`amqcsl.query.track`, or a raw Dynamic LINQ string; include a
                unique key such as ``track.id`` so pages don't overlap

        Yields:
            CSLTrack
        """
        bundle = IterTracksBundle.from_client(
            self,
            search_term=search_term,
            groups=groups,
            active_list=active_list,
            missing_audio=missing_audio,
            missing_info=missing_info,
            from_active_list=from_active_list,
            batch_size=batch_size,
            where=where,
            order_by=order_by,
        )
        yield from self._process_stream(bundle)

    def iter_songs(
        self,
        search_term: str,
        *,
        batch_size: int = 50,
        where: Where[SongRecord] | None = None,
        order_by: OrderBy[SongRecord] | None = None,
    ) -> Iterator[CSLSongSample]:
        """Iterate over songs matching search_term

        Args:
            search_term: Term to search for
            batch_size: Number of songs per page
            where: Filter evaluated by the database, built from :py:data:`amqcsl.query.song` or a raw
                Dynamic LINQ string
            order_by: Sort keys from :py:data:`amqcsl.query.song`, or a raw Dynamic LINQ string; include a
                unique key such as ``song.id`` so pages don't overlap

        Yields:
            CSLSongSample
        """
        bundle = IterSongsBundle.from_client(
            self,
            search_term=search_term,
            batch_size=batch_size,
            where=where,
            order_by=order_by,
        )
        yield from self._process_stream(bundle)

    def iter_artists(
        self,
        search_term: str,
        *,
        batch_size: int = 50,
        where: Where[ArtistRecord] | None = None,
        order_by: OrderBy[ArtistRecord] | None = None,
    ) -> Iterator[CSLArtistSample]:
        """Iterator over artists matching search_term

        Args:
            search_term: Term to search for
            batch_size: Number of artists per page
            where: Filter evaluated by the database, built from :py:data:`amqcsl.query.artist` or a raw
                Dynamic LINQ string
            order_by: Sort keys from :py:data:`amqcsl.query.artist`, or a raw Dynamic LINQ string; include a
                unique key such as ``artist.id`` so pages don't overlap

        Yields:
            CSLArtistSample
        """
        bundle = IterArtistsBundle.from_client(
            self,
            search_term=search_term,
            batch_size=batch_size,
            where=where,
            order_by=order_by,
        )
        yield from self._process_stream(bundle)

    # --- Detailed DB reading ---

    def get_song(self, song: CSLSongSample) -> CSLSong:
        """Fetch detailed song info from db

        Args:
            song: CSLSongSample, probably from iter_songs

        Returns:
            CSLSong
        """
        bundle = GetSongBundle(song)
        return self.process(bundle)

    def get_artist(self, artist: CSLArtistSample) -> CSLArtist:
        """Fetch detailed artist info from db

        Args:
            artist: CSLArtistSample, probably from iter_artists

        Returns:
            CSLArtist
        """
        bundle = GetArtistBundle(artist)
        return self.process(bundle)

    def get_metadata(self, track: CSLTrack) -> CSLMetadata | None:
        """Fetch metadata info from db

        Args:
            track: CSLTrack to get metadata from

        Returns:
            CSLMetadata, or None if it doesn't have any metadata
        """
        bundle = GetMetadataBundle(track)
        return self.process(bundle)

    # --- List operations ---

    def create_list(self, name: str, *csl_lists: CSLList) -> CSLList:
        """Make a list

        Args:
            name: name of the list
            *csl_lists: Lists to pull tracks from

        Returns:
            Newly created list

        Raises:
            niquests.HTTPError: The server rejected the request, for example because the list already exists
        """
        bundle = CreateListBundle(name, csl_lists)
        self.process(bundle)
        self._lists = None
        return self.lists[name]

    def list_edit(
        self,
        csl_list: CSLList,
        *,
        name: str | None = None,
        add: Iterable[CSLTrackRef] = (),
        remove: Iterable[CSLTrackRef] = (),
    ) -> None:
        """Edit a list

        Args:
            csl_list: List to edit
            name: New name
            add_tracks: Tracks to add
            remove_tracks: Tracks to remove
        """
        bundle = ListEditBundle(csl_list, name, add, remove)
        self.process(bundle)

    def list_delete(self, csl_list: CSLList) -> None:
        """Delete a list

        Args:
            csl_list: List to delete
        """
        bundle = ListDeleteBundle(csl_list)
        self.process(bundle)
        self._lists = None

    # --- General Editing ---

    def create_group(self, name: str) -> CSLGroup:
        """Create a group

        Args:
            name: Name of the group

        Returns:
            Newly created group
        """
        bundle = CreateGroupBundle(name)
        return self.process(bundle)

    def group_edit(self, group: CSLGroup, name: str) -> None:
        """Edit a group

        Args:
            group: CSLGroup
            name: New name of the group
        """
        bundle = GroupEditBundle(group, name)
        self.process(bundle)

    def group_delete(self, group: CSLGroup) -> None:
        """Delete a group

        Args:
            group: CSLGroup
        """
        bundle = GroupDeleteBundle(group)
        self.process(bundle)

    def song_edit(
        self,
        song: CSLSong,
        name: str | None = None,
        disambiguation: str | None = None,
    ) -> None:
        """Edit a song

        Args:
            song: CSLSong
            name: New name
            disambiguation: New disambiguation
        """
        bundle = SongEditBundle(song, name, disambiguation)
        self.process(bundle)

    def song_delete(self, song: CSLSong) -> None:
        """Delete a song

        Args:
            song: CSLSong
        """
        bundle = SongDeleteBundle(song)
        self.process(bundle)

    def song_add_metadata(
        self,
        song: CSLSong,
        *metas: Metadata,
    ) -> None:
        """Add metadata to a song

        Args:
            song: CSLSong
            *metas: Metadata to add
        """
        bundle = SongAddMetadataBundle(song, metas)
        self.process(bundle)

    def song_delete_metadata(
        self,
        song: CSLSong,
        meta: CSLSongArtistCredit | CSLExtraMetadata,
    ) -> None:
        """Remove metadata from a song

        Args:
            song: CSLSong
            meta: Metadata to remove
        """
        bundle = SongDeleteMetadataBundle(song, meta)
        self.process(bundle)

    def track_add_metadata(
        self,
        track: CSLTrack,
        *metas: Metadata,
        override: bool | None = None,
        existing_meta: CSLMetadata | None = None,
    ) -> None:
        """Add metadata to a track

        Args:
            track: CSLTrack
            *metas: Metadata to add
            override: Change metadata to override or append
            existing_meta: Existing metadata on the track, pass in to avoid duplicating metadata

        Raises:
            ValueError: If non-metadata is passed into metas
        """
        bundle = TrackAddMetadataBundle(track, metas, override, existing_meta)
        self.process(bundle)

    def track_remove_metadata(
        self,
        track: CSLTrack,
        meta: CSLSongArtistCredit | CSLExtraMetadata,
    ) -> None:
        """Remove metadata from a track

        Args:
            track: CSLTrack
            meta: Metadata to remove
        """
        bundle = TrackDeleteMetadataBundle(track, meta)
        self.process(bundle)

    def track_edit(
        self,
        track: CSLTrack,
        *,
        artist_credits: Sequence[TrackPutArtistCredit] | None = None,
        groups: Sequence[CSLGroup] | None = None,
        name: str | None = None,
        original_artist: str | None = None,
        original_name: str | None = None,
        song: NewSong | CSLSongSample | None = None,
        type: TrackType | None = None,
    ) -> None:
        """Edit a track

        Args:
            track: CSLTrack
            artist_credits: List of new artist credits
            groups: List of new groups
            name: New track name
            original_artist: New track original artist
            original_name: New track original name
            song: New song
            type: New track type

        Returns:
            Newly edited track
        """
        bundle = TrackEditBundle(track, artist_credits, groups, name, original_artist, original_name, song, type)
        self.process(bundle)

    # --- Album Creation ---

    def create_album(
        self,
        name: str,
        original_name: str,
        year: int,
        groups: Iterable[CSLGroup],
        tracks: Sequence[Sequence[AlbumTrack]],
    ) -> None:
        """Create an album

        Args:
            name: Album name
            original_name: Original album name
            year: Year album was created
            groups: Groups associated with album
            tracks: CSLTrack[][], where each CSLTrack[] is a disc
        """
        bundle = CreateAlbumBundle(name, original_name, year, groups, tracks)
        self.process(bundle)

    def add_audio(
        self,
        track: CSLTrack,
        audio_path: str | PathLike[str],
    ) -> None:
        """Add audio to a track

        Args:
            track: CSLTrack
            audio_path: Path to the audio file

        Raises:
            QueryError: Audio path is invalid
        """
        bundle = AddAudioBundle(track, audio_path)
        self.process(bundle)

    def import_audio(
        self,
        track: CSLTrack,
        track_to_import_from: CSLTrack,
    ) -> None:
        """Import audio from an existing track

        Args:
            track: CSLTrack
            track_to_import_from: Other track to import audio from
        """
        bundle = ImportAudioBundle(track, track_to_import_from)
        self.process(bundle)
