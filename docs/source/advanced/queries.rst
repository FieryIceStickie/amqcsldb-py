Queries
=======

Searches can be filtered and sorted by the database itself, so you only page through the results you want.
Build a filter from the fields in :py:data:`amqcsl.query.track`, :py:data:`amqcsl.query.song`, or
:py:data:`amqcsl.query.artist`, and pass it to :py:meth:`~amqcsl.DBClient.iter_tracks`,
:py:meth:`~amqcsl.DBClient.iter_songs`, or :py:meth:`~amqcsl.DBClient.iter_artists` as ``where``:

.. code-block:: python

    from datetime import UTC, datetime
    from amqcsl.query import track as t

    tracks = client.iter_tracks(
        groups=[client.groups['Love Live! Superstar!!']],
        where=(t.updated_at >= datetime(2026, 12, 1, tzinfo=UTC)) & (t.type == 'Vocal'),
        order_by=[t.created_at.desc(), t.id],
    )

Conditions
----------

Fields compare with the usual operators: ``==`` and ``!=`` on anything, plus ``<``, ``<=``, ``>``, and ``>=``
on numbers and dates. You can compare against a value or another field, and ``== None`` checks for a missing value:

.. code-block:: python

    t.year >= 2020
    t.name == t.original_name
    t.original_album == None

Text fields also have ``contains``, ``startswith``, and ``endswith``, each with an ``ignore_case`` option:

.. code-block:: python

    t.name.contains('live', ignore_case=True)

Combine conditions with ``&`` (and), ``|`` (or), and ``~`` (not). Python's ``and``, ``or``, and ``not`` can't be
used here, so they raise an error instead of quietly dropping part of the filter. Since ``&`` and ``|`` bind tighter
than comparisons, wrap each comparison in parentheses:

.. code-block:: python

    (t.year >= 2020) & ~(t.type == 'OffVocal')

Dates need a timezone, like ``datetime(2026, 12, 1, tzinfo=UTC)``. They're compared in UTC, to the microsecond, so ``==`` matches a
timestamp from a track or song exactly.

Track fields
------------

* Text: ``name``, ``original_name``, ``original_simple_artist``, ``album``, ``original_album``
* Numbers: ``track_number``, ``track_total``, ``disc_number``, ``disc_total``, ``year``
* Dates: ``created_at``, ``updated_at``
* Other: ``id``, ``type`` (a track type name like ``'Vocal'``), ``disabled``
* The linked song: ``song.id``, ``song.name``, ``song.disambiguation``, ``song.created_at``, and ``has_song``
  for tracks linked to a song (``~t.has_song`` for unlinked ones)
* Groups: ``groups.any(...)`` matches tracks where at least one group passes the condition:

.. code-block:: python

    t.groups.any(lambda group: group.name.contains('Liella'))
    t.groups.any()  # tracks in any group

Artist credits and audio can't be filtered yet, since the database names those fields differently.

Song fields
-----------

Use :py:data:`amqcsl.query.song` with :py:meth:`~amqcsl.DBClient.iter_songs`:

* Text: ``name``, ``disambiguation``
* Other: ``id``, ``created_at``. Songs don't have an update time.
* ``has_artist_credits`` and ``has_extra_metadata`` match songs with that kind of metadata

.. code-block:: python

    from amqcsl.query import song as s

    client.iter_songs('Aqours', where=~s.has_extra_metadata, order_by=[s.name, s.id])

Artist fields
-------------

Use :py:data:`amqcsl.query.artist` with :py:meth:`~amqcsl.DBClient.iter_artists`:

* Text: ``name``, ``original_name``, ``disambiguation``
* Dates: ``created_at``, ``updated_at``
* Other: ``id``, ``type`` (an artist type name like ``'Group'``)
* Relations: ``forward_relations`` are this artist's relations to others (a group's members), and
  ``reverse_relations`` are other artists' relations to this one (the groups a member is in). Inside ``any``,
  each relation has a ``type`` (like ``'GroupMember'``). Reverse relations also have the other ``artist``'s
  ``id``, ``name``, ``original_name``, ``disambiguation``, and ``type``. Forward relations don't, since the
  database doesn't expose the related artist on that side; to find a group by its members, search for the members
  and look at their reverse relations instead.

.. code-block:: python

    from amqcsl.query import artist as a

    # Groups with at least one member
    client.iter_artists('', where=(a.type == 'Group') & a.forward_relations.any(
        lambda relation: relation.type == 'GroupMember'
    ))

    # Members of a group named Liella!
    client.iter_artists('', where=a.reverse_relations.any(
        lambda relation: (relation.type == 'GroupMember') & (relation.artist.name == 'Liella!')
    ))

Each condition knows which kind of search it's for, so a type checker like pyright flags a track condition
passed to ``iter_artists``, or a track condition combined with an artist one. The same goes for ``order_by``.
Without a type checker, the database rejects the search instead.

Ordering
--------

``order_by`` takes a field, ``field.desc()``, or a list of them. Results are fetched a page at a time, and the
async client fetches pages in parallel, so finish with a unique field like ``t.id`` to keep results with the same
sort value from shifting between pages.

Raw expressions
---------------

Both ``where`` and ``order_by`` also take strings, which are passed straight to the database. They're
`Dynamic LINQ <https://dynamic-linq.net/>`_ expressions using the server's field names:

.. code-block:: python

    client.iter_tracks(where='Year >= 2020 && Song != null', order_by='Year desc, Id')
