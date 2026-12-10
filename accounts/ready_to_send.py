"""Ready to send: a business's saved items, sent into any chat in two taps.

A business answers the same questions all day ("Where is your shop?",
"Do you have a price list?"). Ready to send keeps the answers on hand: the
shop's location, a catalogue or menu file, a short saved message. In a chat
the business picks one, previews it, and sends it as an ordinary message
(the app uses the normal location / document / text send for that, so every
send guard and fan-out applies as for anything typed or attached).

The business card itself is not stored here: the app builds it from the
business profile, so it can never go stale.

Endpoints (business accounts only; anyone else gets 403 ``not_business``):

* ``GET    business/ready-to-send/``           the items and the limits
* ``POST   business/ready-to-send/``           add one (JSON, or multipart
  with ``file`` for a document)
* ``PATCH  business/ready-to-send/<id>/``      change its title, text, place
  or file
* ``DELETE business/ready-to-send/<id>/``      remove it (and its file)
* ``GET    business/ready-to-send/<id>/file/`` a document item's file
* ``POST   business/ready-to-send/reorder/``   ``{"ids": [...]}``, new order

Items live with the business's preferences (``business.ready_to_send``), like
its products and offers; document files live in storage under
``business/ready/<user id>/``.
"""

import os
import uuid

from django.core.files.storage import default_storage
from django.http import FileResponse
from django.utils import timezone
from rest_framework import permissions, status
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from .user_preferences import get_section_preferences, update_section_preferences

_SECTION = "business"
_KEY = "ready_to_send"

KIND_LOCATION = "location"
KIND_DOCUMENT = "document"
KIND_TEXT = "text"
KINDS = (KIND_LOCATION, KIND_DOCUMENT, KIND_TEXT)

MAX_ITEMS = 20
MAX_TITLE_LENGTH = 60
MAX_TEXT_LENGTH = 1000
MAX_ADDRESS_LENGTH = 200
MAX_FILE_BYTES = 25 * 1024 * 1024
ALLOWED_EXTENSIONS = (
    "pdf",
    "doc",
    "docx",
    "xls",
    "xlsx",
    "ppt",
    "pptx",
    "csv",
    "txt",
    "jpg",
    "jpeg",
    "png",
)


class ReadyToSendError(ValueError):
    """A refused item: [message] for the person, [code] for the app."""

    def __init__(self, message, code="invalid", field=None):
        super().__init__(message)
        self.message = message
        self.code = code
        self.field = field


def _error(exc, status_code=status.HTTP_400_BAD_REQUEST):
    body = {"detail": exc.message, "code": exc.code}
    if exc.field:
        body["field"] = exc.field
    return Response(body, status=status_code)


def _not_business():
    return Response(
        {
            "detail": "Ready to send is for business accounts.",
            "code": "not_business",
        },
        status=status.HTTP_403_FORBIDDEN,
    )


# ── Storage ──────────────────────────────────────────────────────────────


def _load(user):
    prefs = get_section_preferences(user.id, _SECTION) or {}
    items = prefs.get(_KEY)
    return prefs, [i for i in items if isinstance(i, dict)] if isinstance(items, list) else []


def _save(user, prefs, items):
    prefs = dict(prefs)
    prefs[_KEY] = items
    update_section_preferences(user.id, _SECTION, prefs)


def _find(items, item_id):
    for i, item in enumerate(items):
        if item.get("id") == item_id:
            return i, item
    return None, None


def _delete_file(item):
    path = (item.get("document") or {}).get("path")
    if not path:
        return
    try:
        default_storage.delete(path)
    except Exception:  # pragma: no cover - storage hiccups must not block
        pass


# ── Validation ───────────────────────────────────────────────────────────


def _clean_line(value, limit, field, label, required=True):
    text = " ".join(str(value or "").split())
    if not text and required:
        raise ReadyToSendError(f"Add a {label}.", "required", field)
    if len(text) > limit:
        raise ReadyToSendError(
            f"Keep the {label} under {limit} characters.", "too_long", field
        )
    return text


def _clean_text(value):
    text = str(value or "").strip()
    if not text:
        raise ReadyToSendError("Write the message to send.", "required", "text")
    if len(text) > MAX_TEXT_LENGTH:
        raise ReadyToSendError(
            f"Keep the message under {MAX_TEXT_LENGTH} characters.",
            "too_long",
            "text",
        )
    return text


def _coordinate(value, field, low, high):
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ReadyToSendError("Pick the place on the map.", "invalid", field)
    if not (low <= number <= high):
        raise ReadyToSendError("That place isn't on the map.", "invalid", field)
    return round(number, 7)


def _clean_location(data, current=None):
    current = current or {}
    raw = data.get("location") if isinstance(data.get("location"), dict) else data
    lat = raw.get("latitude", current.get("latitude"))
    lng = raw.get("longitude", current.get("longitude"))
    address = raw.get("address", current.get("address", ""))
    return {
        "latitude": _coordinate(lat, "latitude", -90, 90),
        "longitude": _coordinate(lng, "longitude", -180, 180),
        "address": _clean_line(
            address, MAX_ADDRESS_LENGTH, "address", "address", required=False
        ),
    }


def _store_file(user, upload):
    if upload is None:
        raise ReadyToSendError("Choose a file.", "required", "file")
    name = os.path.basename(str(upload.name or "")).strip() or "file"
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if ext not in ALLOWED_EXTENSIONS:
        raise ReadyToSendError(
            "That file type can't be saved. Use a PDF, document, sheet, "
            "slides or an image.",
            "file_type",
            "file",
        )
    if upload.size > MAX_FILE_BYTES:
        raise ReadyToSendError(
            f"Files can be up to {MAX_FILE_BYTES // (1024 * 1024)} MB.",
            "file_too_large",
            "file",
        )
    path = default_storage.save(
        f"business/ready/{user.id}/{uuid.uuid4().hex}/{name}", upload
    )
    return {
        "name": name[:120],
        "size": upload.size,
        "mime_type": getattr(upload, "content_type", "") or "",
        "path": path,
    }


# ── Wire format ──────────────────────────────────────────────────────────


def serialize(item):
    """[item] for the app: the stored record without storage internals."""
    out = {
        "id": item["id"],
        "kind": item["kind"],
        "title": item.get("title", ""),
        "created_at": item.get("created_at"),
        "updated_at": item.get("updated_at") or item.get("created_at"),
    }
    if item["kind"] == KIND_LOCATION:
        out["location"] = item.get("location") or {}
    elif item["kind"] == KIND_DOCUMENT:
        doc = item.get("document") or {}
        out["document"] = {
            "name": doc.get("name", ""),
            "size": doc.get("size", 0),
            "mime_type": doc.get("mime_type", ""),
            "download_url": f"business/ready-to-send/{item['id']}/file/",
        }
    elif item["kind"] == KIND_TEXT:
        out["text"] = item.get("text", "")
    return out


def payload(items):
    return {
        "items": [serialize(i) for i in items],
        "total": len(items),
        "max_items": MAX_ITEMS,
        "max_title_length": MAX_TITLE_LENGTH,
        "max_text_length": MAX_TEXT_LENGTH,
        "max_file_bytes": MAX_FILE_BYTES,
        "allowed_extensions": list(ALLOWED_EXTENSIONS),
    }


# ── Views ────────────────────────────────────────────────────────────────


class _BusinessOnly(APIView):
    permission_classes = [permissions.IsAuthenticated]
    parser_classes = [JSONParser, MultiPartParser, FormParser]

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        self._is_business = bool(getattr(request.user, "is_business", False))


class ReadyToSendListView(_BusinessOnly):
    def get(self, request):
        if not self._is_business:
            return _not_business()
        _, items = _load(request.user)
        return Response(payload(items))

    def post(self, request):
        if not self._is_business:
            return _not_business()
        prefs, items = _load(request.user)
        if len(items) >= MAX_ITEMS:
            return _error(
                ReadyToSendError(
                    f"You can keep up to {MAX_ITEMS} items. Remove one first.",
                    "limit_reached",
                )
            )
        kind = str(request.data.get("kind") or "").strip().lower()
        if kind not in KINDS:
            return _error(
                ReadyToSendError("Choose what to save.", "invalid_kind", "kind")
            )
        now = timezone.now().isoformat()
        item = {"id": uuid.uuid4().hex, "kind": kind, "created_at": now, "updated_at": now}
        try:
            item["title"] = _clean_line(
                request.data.get("title"), MAX_TITLE_LENGTH, "title", "name"
            )
            if kind == KIND_LOCATION:
                item["location"] = _clean_location(request.data)
            elif kind == KIND_TEXT:
                item["text"] = _clean_text(request.data.get("text"))
            else:
                item["document"] = _store_file(
                    request.user, request.FILES.get("file")
                )
        except ReadyToSendError as exc:
            return _error(exc)
        items.append(item)
        _save(request.user, prefs, items)
        return Response(serialize(item), status=status.HTTP_201_CREATED)


class ReadyToSendDetailView(_BusinessOnly):
    def get(self, request, item_id):
        if not self._is_business:
            return _not_business()
        _, items = _load(request.user)
        _, item = _find(items, item_id)
        if item is None:
            return Response({"detail": "Not found.", "code": "not_found"}, status=404)
        return Response(serialize(item))

    def patch(self, request, item_id):
        if not self._is_business:
            return _not_business()
        prefs, items = _load(request.user)
        index, item = _find(items, item_id)
        if item is None:
            return Response({"detail": "Not found.", "code": "not_found"}, status=404)
        updated = dict(item)
        old_file = None
        try:
            if "title" in request.data:
                updated["title"] = _clean_line(
                    request.data.get("title"), MAX_TITLE_LENGTH, "title", "name"
                )
            if item["kind"] == KIND_LOCATION and any(
                k in request.data for k in ("location", "latitude", "longitude", "address")
            ):
                updated["location"] = _clean_location(
                    request.data, item.get("location")
                )
            elif item["kind"] == KIND_TEXT and "text" in request.data:
                updated["text"] = _clean_text(request.data.get("text"))
            elif item["kind"] == KIND_DOCUMENT and "file" in request.FILES:
                updated["document"] = _store_file(request.user, request.FILES["file"])
                old_file = item
        except ReadyToSendError as exc:
            return _error(exc)
        updated["updated_at"] = timezone.now().isoformat()
        items[index] = updated
        _save(request.user, prefs, items)
        if old_file is not None:
            _delete_file(old_file)
        return Response(serialize(updated))

    def delete(self, request, item_id):
        if not self._is_business:
            return _not_business()
        prefs, items = _load(request.user)
        index, item = _find(items, item_id)
        if item is None:
            # Already gone is as good as deleted.
            return Response(status=status.HTTP_204_NO_CONTENT)
        items.pop(index)
        _save(request.user, prefs, items)
        _delete_file(item)
        return Response(status=status.HTTP_204_NO_CONTENT)


class ReadyToSendFileView(_BusinessOnly):
    def get(self, request, item_id):
        if not self._is_business:
            return _not_business()
        _, items = _load(request.user)
        _, item = _find(items, item_id)
        path = (item or {}).get("document", {}).get("path") if item else None
        if not path or not default_storage.exists(path):
            return Response(
                {"detail": "This file isn't available any more.", "code": "not_found"},
                status=404,
            )
        doc = item["document"]
        return FileResponse(
            default_storage.open(path, "rb"),
            as_attachment=True,
            filename=doc.get("name") or os.path.basename(path),
            content_type=doc.get("mime_type") or "application/octet-stream",
        )


class ReadyToSendReorderView(_BusinessOnly):
    def post(self, request):
        if not self._is_business:
            return _not_business()
        ids = request.data.get("ids")
        if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
            return _error(ReadyToSendError("Send the new order as a list of ids.", "invalid", "ids"))
        prefs, items = _load(request.user)
        by_id = {i["id"]: i for i in items}
        ordered = [by_id.pop(i) for i in ids if i in by_id]
        # Anything the app didn't mention (added on another phone meanwhile)
        # keeps its place at the end rather than being dropped.
        ordered.extend(i for i in items if i["id"] in by_id)
        _save(request.user, prefs, ordered)
        return Response(payload(ordered))
