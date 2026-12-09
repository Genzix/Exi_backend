"""Albums: several photos or videos sent together, drawn as one.

Each file in an album is still its own Message. That keeps everything that
works per file working per file: the download, the retention clock, the
"saved on my phone" ack, delete-for-everyone on one photo. What ties them
together is three fields the sender's phone fills in on every upload:

    album_id     one UUID the phone made for the whole pick
    album_index  where this file sits in it, from 0
    album_size   how many files the pick held

Clients fold messages with the same sender and album_id back into one
album, in album_index order. album_size lets them know the album is still
filling in (2 of 5 arrived) instead of guessing.

The fields are optional: a send without them is a lone photo, exactly as
before, so older apps keep working.
"""

import uuid

from rest_framework.exceptions import ValidationError

# The most a phone may put in one album. Matches the app's picker.
MAX_ALBUM_SIZE = 30


def album_fields(data):
    """The album fields of an upload request, ready for Message.objects.create.

    Empty when the request names no album. Raises ValidationError (a 400)
    when it names one badly: a malformed id, an index outside the album, a
    size over MAX_ALBUM_SIZE. A partial set is refused rather than guessed
    at, since a wrong guess splits or merges the wrong photos for everyone.
    """
    raw_id = _clean(data.get("album_id"))
    raw_index = _clean(data.get("album_index"))
    raw_size = _clean(data.get("album_size"))
    if raw_id is None and raw_index is None and raw_size is None:
        return {}
    if raw_id is None:
        raise ValidationError({"album_id": ["Required when album_index or album_size is sent."]})

    try:
        album_id = uuid.UUID(str(raw_id))
    except (ValueError, AttributeError, TypeError):
        raise ValidationError({"album_id": ["Must be a UUID."]})

    size = _int(raw_size, "album_size") if raw_size is not None else None
    index = _int(raw_index, "album_index") if raw_index is not None else None
    if size is not None and not 1 <= size <= MAX_ALBUM_SIZE:
        raise ValidationError(
            {"album_size": [f"Must be between 1 and {MAX_ALBUM_SIZE}."]}
        )
    if index is not None and index < 0:
        raise ValidationError({"album_index": ["Must be 0 or more."]})
    if index is not None and size is not None and index >= size:
        raise ValidationError({"album_index": ["Must be less than album_size."]})

    return {"album_id": album_id, "album_index": index, "album_size": size}


def _clean(value):
    if value is None:
        return None
    if isinstance(value, str):
        value = value.strip()
        return value or None
    return value


def _int(value, field):
    try:
        return int(str(value))
    except (TypeError, ValueError):
        raise ValidationError({field: ["Must be a whole number."]})
