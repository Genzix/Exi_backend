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
from django.conf import settings
from django.db.models import Count, Q
from django.urls import reverse

from exi_chat_backend.media_storage import media_url

from .history import page, page_size_from, visible_everywhere, visible_messages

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


def gallery_queryset(user, kind):
    """`user`'s visible messages of [kind] from all their chats together."""
    return visible_everywhere(user).filter(kind_filter(kind))


def kind_counts(visible):
    """How many of each kind are in `visible` (messages a person may see:
    `visible_messages` or `visible_everywhere`), in one query.

    `media` and `all` are left out: they are sums the app can make, and a
    tab per kind is what the counts are for.
    """
    tabs = ('photos', 'videos', 'docs', 'audio', 'links')
    totals = visible.aggregate(
        **{tab: Count('id', filter=kind_filter(tab)) for tab in tabs}
    )
    return {tab: totals.get(tab) or 0 for tab in tabs}


def shared_kind_of(message, kind):
    """The tab a listed message belongs to: its file kind, or `links` when
    it was listed for one (a text message, or a caption with a link)."""
    if kind == 'links':
        return 'links'
    return _KIND_OF_TYPE.get(message.message_type, 'docs')


def shared_page(listed, *, before=None, limit=None):
    """One page of `listed` (`shared_queryset` or `gallery_queryset`), oldest first, and whether older ones remain.

    Pages newest first: no `before` gives the newest `limit`; `before` (a
    message in `listed`) the ones just older than it.
    """
    qs = listed.select_related('media', 'sender').prefetch_related('reactions')
    return page(qs, before=before, limit=page_size_from(limit))


def neighbours(listed, message):
    """What a full-screen viewer needs around `message`: the one just older,
    the one just newer (either may be None), its place counting from the
    newest (1), and how many there are."""
    older_q = Q(created_at__lt=message.created_at) | Q(
        created_at=message.created_at, id__lt=message.id
    )
    newer_q = Q(created_at__gt=message.created_at) | Q(
        created_at=message.created_at, id__gt=message.id
    )
    qs = listed.select_related('media', 'sender').prefetch_related('reactions')
    totals = listed.aggregate(
        total=Count('id'), newer=Count('id', filter=newer_q)
    )
    return {
        'older': qs.filter(older_q).order_by('-created_at', '-id').first(),
        'newer': qs.filter(newer_q).order_by('created_at', 'id').first(),
        'position': totals['newer'] + 1,
        'total': totals['total'],
    }


# ---------------------------------------------------------------------------
# Links for drawing an item
# ---------------------------------------------------------------------------

#: What may be shown in place rather than saved. SVG can carry scripts.
_VIEWABLE = ('image/', 'video/', 'audio/')


def can_view_inline(mime_type):
    mime = (mime_type or '').lower()
    return mime.startswith(_VIEWABLE) and not mime.startswith('image/svg')


def add_view_links(data, message, request):
    """Adds to a serialized `message` what a grid and a viewer draw from.

    * `thumbnail_url`: a small picture, there even after the file itself has
      left the server; None when there is nothing to make one from (a video
      whose sender's app sent no preview).
    * `view_url`: the photo or video itself, seekable; None once it's gone.
    * `view_needs_login`: whether `view_url` needs the Authorization header
      (it must not be sent to a signed storage link).
    """
    has_file = bool(data.get('download_url'))
    data['thumbnail_url'] = None
    if message.attachment_thumbnail or (message.message_type == 'image' and has_file):
        data['thumbnail_url'] = request.build_absolute_uri(
            reverse('message-thumbnail', kwargs={'message_id': message.id})
        )
    data['view_url'] = None
    data['view_needs_login'] = False
    if has_file:
        upload = message.media
        file = upload.file if upload and upload.file else message.attachment
        if getattr(settings, 'USE_S3_MEDIA', False):
            data['view_url'] = media_url(file.name, request) or None
        else:
            data['view_url'] = f"{data['download_url']}?inline=1"
            data['view_needs_login'] = True
    return data
