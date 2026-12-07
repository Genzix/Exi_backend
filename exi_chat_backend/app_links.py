"""
Opening exi links in the app instead of the browser.

Android (App Links) and iOS (Universal Links) only hand an https link to an
app after checking a file the *link's domain* serves:

* https://<domain>/.well-known/assetlinks.json            (Android)
* https://<domain>/.well-known/apple-app-site-association  (iOS)

Profile links are https://exi.app/<exi-id>, so whatever serves exi.app must
answer these two URLs (proxy them here, or copy the JSON these views print).

Configured through the environment:

    ANDROID_PACKAGE_NAME              com.example.exi
    ANDROID_SHA256_CERT_FINGERPRINTS  AA:BB:...,CC:DD:...   (release + Play signing)
    APPLE_TEAM_ID                     ABCDE12345
    IOS_BUNDLE_ID                     com.example.exi
    PLAY_STORE_URL / APP_STORE_URL    where the fallback page sends people
                                      without the app

The fallback page (/<exi-id>, /invite/<exi-id>, /u/<id>) is what someone
without the app sees: it tries the app first (exi://user/<id>) and offers
the store.
"""

import html
import json
import os

from django.http import HttpResponse, JsonResponse
from django.views.decorators.cache import cache_control
from django.views.decorators.http import require_GET


def _env_list(name):
    return [v.strip() for v in os.getenv(name, "").split(",") if v.strip()]


ANDROID_PACKAGE = os.getenv("ANDROID_PACKAGE_NAME", "com.example.exi")
IOS_BUNDLE_ID = os.getenv("IOS_BUNDLE_ID", "com.example.exi")
APPLE_TEAM_ID = os.getenv("APPLE_TEAM_ID", "")
PLAY_STORE_URL = os.getenv(
    "PLAY_STORE_URL",
    f"https://play.google.com/store/apps/details?id={ANDROID_PACKAGE}",
)
APP_STORE_URL = os.getenv("APP_STORE_URL", "https://apps.apple.com/")


@require_GET
@cache_control(max_age=3600, public=True)
def assetlinks(request):
    fingerprints = _env_list("ANDROID_SHA256_CERT_FINGERPRINTS")
    body = [
        {
            "relation": [
                "delegate_permission/common.handle_all_urls",
            ],
            "target": {
                "namespace": "android_app",
                "package_name": ANDROID_PACKAGE,
                "sha256_cert_fingerprints": fingerprints,
            },
        }
    ]
    return JsonResponse(body, safe=False)


@require_GET
@cache_control(max_age=3600, public=True)
def apple_app_site_association(request):
    app_id = f"{APPLE_TEAM_ID}.{IOS_BUNDLE_ID}" if APPLE_TEAM_ID else IOS_BUNDLE_ID
    body = {
        "applinks": {
            "details": [
                {
                    "appIDs": [app_id],
                    "components": [
                        {"/": "/api/*", "exclude": True},
                        {"/": "/admin/*", "exclude": True},
                        {"/": "/.well-known/*", "exclude": True},
                        {"/": "/exi-*"},
                        {"/": "/EXI-*"},
                        {"/": "/invite/*"},
                        {"/": "/u/*"},
                        {"/": "/b/*"},
                        {"/": "/biz/*"},
                    ],
                }
            ]
        },
        "webcredentials": {"apps": [app_id]},
    }
    # Must be served as JSON with no redirect and no .json extension.
    return HttpResponse(json.dumps(body), content_type="application/json")


@require_GET
def profile_landing(request, exi_id):
    """The page a profile link shows in a browser (no app installed, or a
    desktop). Shows only what the owner made findable by ID."""
    from django.contrib.auth import get_user_model

    from accounts.user_preferences import get_section_preferences

    exi_id = exi_id.strip().upper()
    User = get_user_model()
    user = User.objects.filter(exi_id__iexact=exi_id, is_active=True).first()

    name = "Someone"
    photo = ""
    if user is not None:
        prefs = get_section_preferences(user.id, "privacy") or {}
        rule = prefs.get("find_by_exi_id", prefs.get("find_by_id", "everyone"))
        if str(rule).lower() == "everyone":
            name = user.display_name or user.full_name or user.username or name
            name = name.replace("_", " ")
            if user.profile_photo:
                try:
                    photo = request.build_absolute_uri(user.profile_photo.url)
                except Exception:
                    photo = ""

    app_url = f"exi://user/{exi_id}"
    intent_url = (
        f"intent://user/{exi_id}#Intent;scheme=exi;package={ANDROID_PACKAGE};"
        f"S.browser_fallback_url={PLAY_STORE_URL};end"
    )
    e = html.escape
    initials = "".join(w[0] for w in name.split()[:2]).upper() or "E"
    avatar = (
        f'<img src="{e(photo)}" alt="">' if photo else f"<span>{e(initials)}</span>"
    )
    page = f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{e(name)} on exi</title>
<meta property="og:title" content="Chat with {e(name)} on exi">
<meta property="og:description" content="@{e(exi_id)} · Tap to open in exi">
{f'<meta property="og:image" content="{e(photo)}">' if photo else ''}
<style>
body{{margin:0;font-family:-apple-system,system-ui,Inter,sans-serif;background:#FAFAF7;color:#131416;
display:flex;min-height:100vh;align-items:center;justify-content:center}}
.card{{width:min(360px,90vw);text-align:center;padding:36px 24px;background:#fff;border-radius:28px;
box-shadow:0 10px 40px rgba(0,0,0,.06)}}
.av{{width:96px;height:96px;margin:0 auto 16px;border-radius:50%;background:#EEF8D9;display:flex;
align-items:center;justify-content:center;font-size:34px;font-weight:600;overflow:hidden}}
.av img{{width:100%;height:100%;object-fit:cover}}
h1{{font-size:22px;margin:0 0 4px}} p{{color:#6b7280;margin:0 0 24px}}
a.btn{{display:block;padding:15px;border-radius:999px;text-decoration:none;font-weight:600;margin-top:10px}}
.primary{{background:#131416;color:#fff}} .ghost{{border:1px solid #e5e7eb;color:#131416}}
</style></head><body><div class="card">
<div class="av">{avatar}</div>
<h1>{e(name)}</h1><p>@{e(exi_id)}</p>
<a class="btn primary" id="open" href="{e(app_url)}">Open in exi</a>
<a class="btn ghost" id="store" href="{e(PLAY_STORE_URL)}">Get exi</a>
</div>
<script>
(function(){{
  var ua = navigator.userAgent || "";
  var android = /Android/i.test(ua), ios = /iPhone|iPad|iPod/i.test(ua);
  var open = document.getElementById("open"), store = document.getElementById("store");
  if (android) open.href = {json.dumps(intent_url)};
  if (ios) store.href = {json.dumps(APP_STORE_URL)};
  if (android || ios) {{
    var t = Date.now();
    window.location.href = open.href;
    if (ios) setTimeout(function(){{
      if (!document.hidden && Date.now() - t < 2500) window.location.href = store.href;
    }}, 1600);
  }}
}})();
</script></body></html>"""
    return HttpResponse(page)
