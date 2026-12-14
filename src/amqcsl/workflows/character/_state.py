"""Remember exclusion answers and the last completed run between character script runs."""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from os import PathLike
from pathlib import Path
from typing import Any, Self, cast

import attrs
from attrs import define, field

from amqcsl.objects._db_types import CSLArtistSample, CSLTrack


def _names(data: Mapping[str, Any], key: str) -> dict[str, str]:
    """Read an ID-to-name object from saved state.

    Args:
        data: Saved state document.
        key: Name of the object to read.

    Returns:
        A copy of the object, or an empty dict when it's missing.

    Raises:
        TypeError: The value isn't an object of strings.
    """
    value = data.get(key, {})
    if not isinstance(value, dict) or any(
        not isinstance(item_id, str) or not isinstance(name, str)
        for item_id, name in cast(dict[object, object], value).items()
    ):
        raise TypeError(f'{key} must be an object mapping IDs to names')
    return {**cast(dict[str, str], value)}


def _utc(value: datetime | None) -> datetime | None:
    """Normalize a timezone-aware run time to UTC.

    Raises:
        ValueError: The time has no timezone.
    """
    if value is None:
        return None
    if value.tzinfo is None:
        raise ValueError('last_run must include a timezone')
    return value.astimezone(UTC)


@define
class CharacterState:
    """Saved answers and progress for one character script.

    Names are stored alongside IDs only so the file is readable; IDs decide matches.
    """

    #: Artist IDs excluded at a prompt, mapped to their names
    excluded_artists: dict[str, str] = field(factory=dict[str, str])
    #: Track IDs ignored at a prompt, mapped to their names
    ignored_tracks: dict[str, str] = field(factory=dict[str, str])
    #: Start time of the last run whose edits were all processed, in UTC
    last_run: datetime | None = field(default=None, converter=_utc, on_setattr=attrs.setters.convert)

    def exclude(self, artists: Iterable[CSLArtistSample]) -> None:
        """Remember artists excluded at a prompt."""
        self.excluded_artists.update((artist.id, artist.name) for artist in artists)

    def ignore(self, track: CSLTrack) -> None:
        """Remember a track ignored at a prompt."""
        self.ignored_tracks[track.id] = track.name if track.name is not None else track.original_name

    def forget_artists(self, artist_ids: Iterable[str]) -> None:
        """Drop saved exclusions, such as artists that now have character metadata."""
        for artist_id in artist_ids:
            self.excluded_artists.pop(artist_id, None)

    def to_json(self) -> dict[str, Any]:
        """Encode the state as a JSON-compatible object."""
        return {
            'last_run': self.last_run.isoformat() if self.last_run is not None else None,
            'excluded_artists': {**self.excluded_artists},
            'ignored_tracks': {**self.ignored_tracks},
        }

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> Self:
        """Restore saved state.

        Args:
            data: Object written by :py:meth:`to_json`.

        Returns:
            The restored state.

        Raises:
            TypeError: A value has the wrong type.
            ValueError: ``last_run`` is invalid or has no timezone.
        """
        last_run = data.get('last_run')
        if last_run is not None:
            if not isinstance(last_run, str):
                raise TypeError('last_run must be an ISO 8601 string or null')
            last_run = datetime.fromisoformat(last_run)
        return cls(_names(data, 'excluded_artists'), _names(data, 'ignored_tracks'), last_run)

    @classmethod
    def load(cls, path: str | PathLike[str]) -> Self:
        """Read saved state, starting fresh when the file doesn't exist yet.

        Args:
            path: State file, usually next to the script.

        Returns:
            The saved state, or an empty one.

        Raises:
            TypeError: The file isn't a JSON object or has wrongly typed values.
            ValueError: The file isn't valid JSON or ``last_run`` is invalid.
        """
        try:
            text = Path(path).read_text(encoding='utf-8')
        except FileNotFoundError:
            return cls()
        data = json.loads(text)
        if not isinstance(data, dict):
            raise TypeError('Expected a character state JSON object')
        return cls.from_json(cast(dict[str, Any], data))

    def save(self, path: str | PathLike[str]) -> None:
        """Write the state, replacing the file only once the new contents are complete.

        Args:
            path: State file to write.
        """
        destination = Path(path)
        fd, name = tempfile.mkstemp(dir=destination.parent, prefix=f'.{destination.name}.', suffix='.tmp')
        temp = Path(name)
        try:
            with open(fd, 'w', encoding='utf-8') as stream:
                json.dump(self.to_json(), stream, indent=2, ensure_ascii=False)
                stream.write('\n')
            os.replace(temp, destination)
        except BaseException:
            temp.unlink(missing_ok=True)
            raise
