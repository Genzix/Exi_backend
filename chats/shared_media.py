"""What has been shared in a conversation, by kind, for its "Media, links
and docs" screen (`GET chats/<id>/media/`).

Built on `history.visible_messages`, so this screen never shows something
the chat itself wouldn't: nothing from before a clear, nothing past its
disappearing timer, nothing deleted for this person, nobody else's
scheduled message.

On top of that:

* a file this person cleared from their own view ("Clear media") is not
  listed under its kind, though the message may still be in the chat;
* links are read from the plain text of messages (and captions). An
  end-to-end encrypted message's text is not readable here, so its links
  are left for the app to find on the device.
"""
from django.db.models import Count, Q

from .history import page, page_size_from, visible_messages

#: Kinds the screen has tabs for, and the message types each one holds.
FILE_KINDS = {
    'photos': ('image',),
    'videos': ('video',),
    'media': ('image', 'video'),
    'docs': ('document',),
    'audio': ('audio', 'voice'),
}

#: Every kind a client may ask for. `all` is every file kind together: what
#: this endpoint always returned, so a client that sends no `kind` gets that.
KINDS = (*FILE_KINDS, 'links', 'all')

#: Spellings older or other clients may send, mapped onto [KINDS].
KIND_ALIASES = {
    'photo': 'photos', 'image': 'photos', 'images': 'photos',
    'video': 'videos',
    'doc': 'docs', 'document': 'docs', 'documents': 'docs', 'files': 'docs',
    'link': 'links', 'url': 'links', 'urls': 'links',
    'voice': 'audio', 'voices': 'audio',
    '': 'all',
}

#: Message types whose text can carry a link worth listing: a text message,
#: or the caption of a photo, video or file.
LINK_CARRIERS = ('text', 'image', 'video', 'document')

#: What a link looks like in stored text. Matching runs in the database, so
#: it stays a plain substring test rather than a regex that SQLite and
#: Postgres would read differently; the app makes the exact cut.
_LINK_MARKERS = ('http://', 'https://', 'www.')

_ALL_FILE_TYPES = ('image', 'video', 'document', 'audio', 'voice')

#: The kind each message type is listed under, for `shared_kind` on results.
_KIND_OF_TYPE = {
    'image': 'photos',
    'video': 'videos',
    'document': 'docs',
    'audio': 'audio',
    'voice': 'audio',
}


def normalize_kind(raw):
    """`raw` (a query param) as one of [KINDS], or None when it's none of them."""
    key = (raw or '').strip().lower()
    key = KIND_ALIASES.get(key, key)
    return key if key in KINDS else None


def _link_q():
    q = Q()
    for marker in _LINK_MARKERS:
        q |= Q(content__icontains=marker)
    return q & Q(message_type__in=LINK_CARRIERS, is_encrypted=False)


def _file_q(types):
    # A file cleared from this person's view is no longer theirs to browse.
    return Q(message_type__in=types, cleared_for_me=False)


def kind_filter(kind):
    """The condition for [kind] over `visible_messages`' rows."""
    if kind == 'links':
        return _link_q()
    if kind == 'all':
        return _file_q(_ALL_FILE_TYPES)
    return _file_q(FILE_KINDS[kind])


def shared_queryset(participant, kind):
    """`participant`'s visible messages of [kind] (one of [KINDS])."""
    return visible_messages(participant).filter(kind_filter(kind))


def kind_counts(participant):
    """How many of each kind `participant` can browse, in one query.

    `media` and `all` are left out: they are sums the app can make, and a
    tab per kind is what the counts are for.
    """
    tabs = ('photos', 'videos', 'docs', 'audio', 'links')
    totals = visible_messages(participant).aggregate(
        **{tab: Count('id', filter=kind_filter(tab)) for tab in tabs}
    )
    return {tab: totals.get(tab) or 0 for tab in tabs}


def shared_kind_of(message, kind):
    """The tab a listed message belongs to: its file kind, or `links` when
    it was listed for one (a text message, or a caption with a link)."""
    if kind == 'links':
        return 'links'
    return _KIND_OF_TYPE.get(message.message_type, 'docs')


def shared_page(participant, kind, *, before=None, limit=None):
    """One page of [kind], oldest first, and whether older ones remain.

    Pages newest first: no `before` gives the newest `limit`; `before` (a
    message of this kind) the ones just older than it.
    """
    qs = (
        shared_queryset(participant, kind)
        .select_related('media', 'sender')
        .prefetch_related('reactions')
    )
    return page(qs, before=before, limit=page_size_from(limit))
