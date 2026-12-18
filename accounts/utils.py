import time

from django.core.cache import cache
from django.utils import timezone

from .models import DevicePreKey, UserDevice, UserPrivacySettings


def get_client_ip(request):
    forwarded = request.META.get('HTTP_X_FORWARDED_FOR')
    if forwarded:
        return forwarded.split(',')[0].strip()
    return request.META.get('REMOTE_ADDR')


def log_admin_action(
    request,
    *,
    action,
    summary,
    target_user=None,
    target_type='',
    target_id='',
    metadata=None,
):
    """Persist a staff action for the activity-log feed."""
    from .models import AdminActivityLog

    return AdminActivityLog.objects.create(
        actor=request.user if request.user.is_authenticated else None,
        action=action,
        target_user=target_user,
        target_type=target_type or '',
        target_id=str(target_id) if target_id else '',
        summary=summary[:255],
        metadata=metadata or {},
        ip_address=get_client_ip(request),
    )

def bump_profile_photo_version(user_id):
    """Bump cache-busting version for a user's profile photo across all devices."""
    ver = str(int(time.time() * 1000))
    cache.set(f"profile_photo_ver:{user_id}", ver, timeout=None)
    return ver


def get_profile_photo_url(user, request=None):
    """Return authoritative, cache-busted profile_photo URL for `user`."""
    if not user or not getattr(user, "profile_photo", None):
        return None
    url = user.profile_photo.url
    if request:
        url = request.build_absolute_uri(url)
    ver = cache.get(f"profile_photo_ver:{user.id}")
    if ver and "v=" not in url:
        sep = "&" if "?" in url else "?"
        url = f"{url}{sep}v={ver}"
    return url


def register_or_update_device(user, request, data=None):
    data = data or {}
    device_id = str(data.get('device_id') or '').strip()[:64]
    if not device_id:
        return None

    defaults = {
        # Log in passes these on unchecked: cut to what the columns hold.
        'device_name': str(data.get('device_name') or '')[:100],
        'platform': str(data.get('platform') or 'unknown')[:10],
        'app_version': str(data.get('app_version') or '')[:32],
        'ip_address': get_client_ip(request),
        'user_agent': request.META.get('HTTP_USER_AGENT', '')[:512],
        'is_active': True,
        'last_active': timezone.now(),
    }

    # Only touch the push token when the client sent one: a login or
    # re-register that leaves it out must not silently stop calls ringing.
    push_token = data.get('push_token')
    if push_token is not None:
        defaults['push_token'] = push_token
    voip_token = data.get('voip_token')
    if voip_token is not None:
        defaults['voip_token'] = voip_token
    rich_push = data.get('rich_push')
    if rich_push is not None:
        defaults['rich_push'] = bool(rich_push)

    device, _ = UserDevice.objects.update_or_create(
        user=user,
        device_id=device_id,
        defaults=defaults,
    )
    # One phone, one account: after a log-out / log-in as someone else
    # the old account must not keep ringing this phone.
    if push_token:
        UserDevice.objects.filter(push_token=push_token).exclude(pk=device.pk).update(push_token='')
    if voip_token:
        UserDevice.objects.filter(voip_token=voip_token).exclude(pk=device.pk).update(voip_token='')
    return device


def open_device_session(user, request, data=None):
    """Log [user] in on the device in [data]: its own session, next to the
    ones on their other devices. Returns the device, or None without a
    `device_id`. With SINGLE_DEVICE_LOGIN on, the other devices are logged out."""
    from django.conf import settings as django_settings

    from .sessions import close_ended_sockets, end_sessions, start_session

    data = data or {}
    device_id = str(data.get("device_id") or "").strip()

    if getattr(django_settings, "SINGLE_DEVICE_LOGIN", False):
        user.revoke_all_sessions()
        end_sessions(
            UserDevice.objects.filter(user=user, is_active=True).exclude(device_id=device_id)
        )

    device = register_or_update_device(user, request, data)
    if device is not None:
        start_session(device)
    close_ended_sockets(user.id)
    return device


def get_or_create_privacy_settings(user):
    settings, _ = UserPrivacySettings.objects.get_or_create(user=user)
    return settings


# ---------- Rate limiting / abuse protection ----------

LOGIN_MAX_ATTEMPTS = 5
LOGIN_LOCKOUT_SECONDS = 15 * 60


def rate_limit(key, limit, window_seconds):
    """Sliding-window limiter. Returns (allowed, retry_after_seconds)."""
    now = time.time()
    hits = [hit for hit in cache.get(key, []) if now - hit < window_seconds]

    if len(hits) >= limit:
        return False, int(window_seconds - (now - hits[0])) + 1

    hits.append(now)
    cache.set(key, hits, timeout=window_seconds)
    return True, 0


def throttle_request(request, scope, limit, window_seconds, identifier=None):
    """Rate limit by authenticated user when available, otherwise by client IP."""
    if identifier is None:
        user = getattr(request, 'user', None)
        if user is not None and user.is_authenticated:
            identifier = f'user:{user.id}'
        else:
            identifier = f'ip:{get_client_ip(request)}'
    return rate_limit(f'ratelimit:{scope}:{identifier}', limit, window_seconds)


def _login_failure_key(identifier):
    return f'login_failures:{identifier.strip().lower()}'


def get_login_lockout(identifier):
    """Remaining lockout seconds for an identifier, or 0 when not locked."""
    now = time.time()
    failures = [
        hit
        for hit in cache.get(_login_failure_key(identifier), [])
        if now - hit < LOGIN_LOCKOUT_SECONDS
    ]
    if len(failures) < LOGIN_MAX_ATTEMPTS:
        return 0
    return int(LOGIN_LOCKOUT_SECONDS - (now - failures[0])) + 1


def record_login_failure(identifier):
    key = _login_failure_key(identifier)
    now = time.time()
    failures = [hit for hit in cache.get(key, []) if now - hit < LOGIN_LOCKOUT_SECONDS]
    failures.append(now)
    cache.set(key, failures, timeout=LOGIN_LOCKOUT_SECONDS)


def clear_login_failures(identifier):
    cache.delete(_login_failure_key(identifier))


def wants_security_alert(sec_prefs, pref_key):
    """Whether security alerts are on at all ("Show Security Notifications")
    and this kind of alert with them."""
    sec_prefs = sec_prefs or {}
    shown = sec_prefs.get(
        "show_security_notifications", sec_prefs.get("security_notifications", True)
    )
    return bool(shown) and bool(sec_prefs.get(pref_key, True))


def send_security_alert(user, pref_key, title, body, data=None, always=False):
    """Send an in-app + push security alert if the user has that alert preference enabled.

    `always` is for alerts the account's safety depends on (a PIN reset by
    someone logging in): they go out whatever the preferences say.
    """
    try:
        from accounts.user_preferences import get_section_preferences
        from chats.utils import create_notification

        sec_prefs = get_section_preferences(user.id, "security") or {}
        if not always and not wants_security_alert(sec_prefs, pref_key):
            return None
        return create_notification(
            recipient=user,
            notification_type="system",
            title=title,
            body=body,
            data={"type": pref_key, **(data or {})},
        )
    except Exception:
        return None


def bump_profile_photo_version(user_id):
    """Bump cache-busting version for a user's profile photo across all devices."""
    ver = str(int(time.time() * 1000))
    cache.set(f"profile_photo_ver:{user_id}", ver, timeout=None)
    return ver


def get_profile_photo_url(user, request=None):
    """Return authoritative, cache-busted profile_photo URL for `user`."""
    if not user or not getattr(user, "profile_photo", None):
        return None
    url = user.profile_photo.url
    if request:
        url = request.build_absolute_uri(url)
    ver = cache.get(f"profile_photo_ver:{user.id}")
    if ver and "v=" not in url:
        sep = "&" if "?" in url else "?"
        url = f"{url}{sep}v={ver}"
    return url


def bump_profile_photo_version(user_id):
    """Bump cache-busting version for a user's profile photo across all devices."""
    ver = str(int(time.time() * 1000))
    cache.set(f"profile_photo_ver:{user_id}", ver, timeout=None)
    return ver


def get_profile_photo_url(user, request=None):
    """Return authoritative, cache-busted profile_photo URL for `user`."""
    if not user or not getattr(user, "profile_photo", None):
        return None
    url = user.profile_photo.url
    if request:
        url = request.build_absolute_uri(url)
    ver = cache.get(f"profile_photo_ver:{user.id}")
    if ver and "v=" not in url:
        sep = "&" if "?" in url else "?"
        url = f"{url}{sep}v={ver}"
    return url


# ---------- Privacy controls ----------

def is_user_blocked(user_a, user_b):
    """True if either user has blocked the other."""
    if not user_a or not user_b:
        return False
    from .models import BlockedUser
    from django.db.models import Q
    return BlockedUser.objects.filter(
        Q(blocker=user_a, blocked=user_b) | Q(blocker=user_b, blocked=user_a)
    ).exists()


def get_typing_privacy(user):
    """Whether this user lets others see them typing.

    Read from their saved privacy preference ("typing_indicator": everyone /
    contacts / nobody), which Chat Settings and Privacy Settings both write:
    on unless it's "nobody".
    """
    if not user:
        return True
    user_id = getattr(user, "id", user)
    from .user_preferences import get_section_preferences

    raw = (get_section_preferences(user_id, "privacy") or {}).get("typing_indicator", "everyone")
    if isinstance(raw, bool):
        return raw
    return str(raw).lower().strip() not in ("nobody", "off", "false", "none")


def set_typing_privacy(user, enabled):
    """Turns this user's typing indicator on (everyone) or off (nobody)."""
    if not user:
        return
    user_id = getattr(user, "id", user)
    from .user_preferences import get_section_preferences, update_section_preferences

    privacy = dict(get_section_preferences(user_id, "privacy") or {})
    privacy["typing_indicator"] = "everyone" if enabled else "nobody"
    update_section_preferences(user_id, "privacy", privacy)


def are_contacts(user_a, user_b):
    """Two users are contacts when they share a direct conversation or are in address book contacts."""
    if not user_a or not user_b or user_a.id == user_b.id:
        return False

    from chats.models import Conversation

    if (
        Conversation.objects.filter(type='direct', participants=user_a)
        .filter(participants=user_b)
        .exists()
    ):
        return True

    # Also check saved address book / contacts in user_preferences (by phone, exi_id, or user_id)
    from accounts.models import normalize_phone
    from accounts.user_preferences import get_section_preferences
    for owner, other in [(user_a, user_b), (user_b, user_a)]:
        other_id = other.id
        other_exi = (getattr(other, 'exi_id', '') or '').strip().lower()
        other_phone = normalize_phone(getattr(other, 'phone', '') or '')
        c_prefs = get_section_preferences(owner.id, "contacts")
        contact_list = c_prefs.get("contact_list", []) if c_prefs else []
        for c in contact_list:
            if not isinstance(c, dict):
                continue
            if c.get("matched_user_id") == other_id:
                return True
            c_exi = (c.get("exi_id") or "").strip().lower()
            if other_exi and c_exi and c_exi == other_exi:
                return True
            c_phone = normalize_phone(c.get("phone_number") or "")
            if other_phone and c_phone and c_phone == other_phone:
                return True

    return False


def privacy_settings_or_default(user):
    """Read-only privacy lookup that never writes a row for the user."""
    return UserPrivacySettings.objects.filter(user=user).first() or UserPrivacySettings(
        user=user
    )


def visibility_allows(owner, viewer, setting_value, excluded_list=None):
    """Resolve an 'everyone' / 'contacts' / 'contacts_except' / 'nobody' privacy choice."""
    if viewer is not None and getattr(owner, 'id', None) == getattr(viewer, 'id', None):
        return True
    setting_value = str(setting_value or "").lower().strip()
    if setting_value in ('everyone', 'all', 'anyone'):
        return True
    if setting_value in ('nobody', 'none', 'no_one'):
        return False
    if setting_value in ('contacts_except', 'my_contacts_except'):
        if not are_contacts(owner, viewer):
            return False
        if excluded_list:
            viewer_id = getattr(viewer, 'id', None)
            viewer_phone = getattr(viewer, 'phone', None)
            excluded_strs = {str(x).strip() for x in excluded_list}
            if viewer_id is not None and str(viewer_id) in excluded_strs:
                return False
            if viewer_phone and str(viewer_phone) in excluded_strs:
                return False
        return True
    return are_contacts(owner, viewer)


def can_message(sender, recipient):
    """Whether `sender` is allowed to start/continue a chat with `recipient`."""
    if is_user_blocked(sender, recipient):
        return False
    prefs = privacy_settings_or_default(recipient)
    if not visibility_allows(recipient, sender, prefs.allow_messages_from):
        return False

    # Check Message Requests privacy setting:
    # "Message Requests - if turned off, people who are not your contacts cannot start a chat with you"
    from accounts.user_preferences import get_section_preferences
    recipient_privacy = get_section_preferences(recipient.id, "privacy") or {}
    if not recipient_privacy.get("message_requests", True):
        if not are_contacts(recipient, sender):
            return False

    return True


def can_call(caller, callee):
    if is_user_blocked(caller, callee):
        return False
    from accounts.user_preferences import get_section_preferences
    call_prefs = get_section_preferences(callee.id, "calls") or {}
    db_prefs = privacy_settings_or_default(callee)
    setting = call_prefs.get("who_can_call", call_prefs.get("allow_calls_from", db_prefs.allow_calls_from or "everyone"))
    return visibility_allows(callee, caller, setting)


def can_see_typing(owner, viewer):
    """Whether viewer is allowed to see owner's typing indicator."""
    if not owner or not viewer or getattr(owner, 'id', None) == getattr(viewer, 'id', None):
        return True
    from accounts.user_preferences import get_section_preferences
    user_prefs = get_section_preferences(owner.id, "privacy") or {}
    setting = user_prefs.get("typing_indicator", "everyone")
    if isinstance(setting, bool):
        setting = "everyone" if setting else "nobody"
    except_list = user_prefs.get("typing_indicator_except", user_prefs.get("typing_excluded_contacts", []))
    return visibility_allows(owner, viewer, setting, excluded_list=except_list)


def visible_profile_fields(owner, viewer):
    """Which optional profile fields `viewer` may see on `owner`'s profile."""
    from accounts.user_preferences import get_section_preferences

    if viewer is not None and getattr(viewer, 'id', None) and is_user_blocked(owner, viewer):
        return {
            'online_status': False,
            'last_seen': False,
            'profile_photo': False,
            'exi_id': False,
            'bio': False,
            'profession': False,
            'location': False,
        }

    prefs = privacy_settings_or_default(owner)
    user_prefs = get_section_preferences(owner.id, "privacy") or {}

    # Online status (with same_as_last_seen support)
    online_setting = user_prefs.get("online_status", "everyone")
    last_seen_setting = user_prefs.get("last_seen", "everyone" if prefs.show_last_seen else "nobody")
    last_seen_except = user_prefs.get("last_seen_except", user_prefs.get("last_seen_excluded_contacts", []))

    last_seen_allowed = visibility_allows(owner, viewer, last_seen_setting, excluded_list=last_seen_except)

    if online_setting == "same_as_last_seen":
        online_allowed = last_seen_allowed
    elif online_setting == "nobody":
        online_allowed = False
    elif online_setting in ("contacts_except", "my_contacts_except"):
        online_except = user_prefs.get("online_status_except", [])
        online_allowed = visibility_allows(owner, viewer, "contacts_except", excluded_list=online_except)
    elif online_setting == "contacts":
        online_allowed = visibility_allows(owner, viewer, "contacts")
    else:
        online_allowed = visibility_allows(
            owner, viewer, "everyone" if prefs.show_online_status and online_setting == "everyone" else online_setting
        )

    photo_except = user_prefs.get("profile_photo_except", [])
    photo_allowed = visibility_allows(
        owner, viewer, user_prefs.get("profile_photo", "everyone" if prefs.show_profile_photo else "nobody"),
        excluded_list=photo_except
    )

    # Show EXI ID on profile (if False, hidden from profile when viewed by others)
    is_self = (viewer is not None and getattr(viewer, 'id', None) == owner.id)
    show_exi_id = user_prefs.get("show_exi_id_on_profile", True)
    exi_id_allowed = True if is_self else show_exi_id

    # About / Bio
    about_setting = user_prefs.get("about", "everyone")
    about_except = user_prefs.get("about_except", user_prefs.get("about_excluded_contacts", []))
    about_allowed = visibility_allows(owner, viewer, about_setting, excluded_list=about_except)

    # Profession and location (set under Settings → Profile & EXI Card).
    profession_allowed = visibility_allows(owner, viewer, user_prefs.get("profession", "everyone"))
    location_allowed = visibility_allows(owner, viewer, user_prefs.get("location", "everyone"))

    return {
        'online_status': online_allowed,
        'last_seen': last_seen_allowed,
        'profile_photo': photo_allowed,
        'exi_id': exi_id_allowed,
        'bio': about_allowed,
        'profession': profession_allowed,
        'location': location_allowed,
    }


# ---------- End-to-end encryption key management ----------

MIN_PREKEY_COUNT = 10


def store_device_keys(device, data):
    """Publish a device's public identity/signed prekey bundle and one-time prekeys."""
    device.registration_id = data['registration_id']
    device.identity_key = data['identity_key']
    device.signed_prekey_id = data['signed_prekey_id']
    device.signed_prekey = data['signed_prekey']
    device.signed_prekey_signature = data['signed_prekey_signature']
    device.keys_updated_at = timezone.now()
    device.save(
        update_fields=[
            'registration_id',
            'identity_key',
            'signed_prekey_id',
            'signed_prekey',
            'signed_prekey_signature',
            'keys_updated_at',
        ]
    )

    prekeys = data.get('one_time_prekeys') or []
    if prekeys:
        DevicePreKey.objects.filter(
            device=device,
            key_id__in=[item['key_id'] for item in prekeys],
        ).delete()
        DevicePreKey.objects.bulk_create(
            [
                DevicePreKey(
                    device=device,
                    key_id=item['key_id'],
                    public_key=item['public_key'],
                )
                for item in prekeys
            ]
        )
    return device


def available_prekey_count(device):
    return DevicePreKey.objects.filter(device=device, consumed_at__isnull=True).count()


def take_device_key_bundle(device):
    """Build a key bundle for a peer, consuming one one-time prekey if available."""
    if not device.supports_e2ee:
        return None


def bump_profile_photo_version(user_id):
    """Bump cache-busting version for a user's profile photo across all devices."""
    ver = str(int(time.time() * 1000))
    cache.set(f"profile_photo_ver:{user_id}", ver, timeout=None)
    return ver


def get_profile_photo_url(user, request=None):
    """Return authoritative, cache-busted profile_photo URL for `user`."""
    if not user or not getattr(user, "profile_photo", None):
        return None
    url = user.profile_photo.url
    if request:
        url = request.build_absolute_uri(url)
    ver = cache.get(f"profile_photo_ver:{user.id}")
    if ver and "v=" not in url:
        sep = "&" if "?" in url else "?"
        url = f"{url}{sep}v={ver}"
    return url

    prekey = (
        DevicePreKey.objects.filter(device=device, consumed_at__isnull=True)
        .order_by('key_id')
        .first()
    )
    if prekey:
        DevicePreKey.objects.filter(pk=prekey.pk, consumed_at__isnull=True).update(
            consumed_at=timezone.now()
        )

    return {
        'device_id': device.device_id,
        'platform': device.platform,
        'registration_id': device.registration_id,
        'identity_key': device.identity_key,
        'signed_prekey_id': device.signed_prekey_id,
        'signed_prekey': device.signed_prekey,
        'signed_prekey_signature': device.signed_prekey_signature,
        'one_time_prekey': (
            {'key_id': prekey.key_id, 'public_key': prekey.public_key} if prekey else None
        ),
    }


def get_user_key_bundles(user):
    """Key bundles for every active E2EE-capable device belonging to a user."""
    devices = UserDevice.objects.filter(user=user, is_active=True).exclude(identity_key='')
    bundles = [take_device_key_bundle(device) for device in devices]
    return [bundle for bundle in bundles if bundle]
