from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.http import JsonResponse
from django.urls import include, path, re_path
from accounts.views import PublicBusinessProfileView
from exi_chat_backend import app_links


def api_root(request):
    return JsonResponse(
        {
            "name": "EXI Chat API",
            "status": "ok",
            "api": "/api/",
            "admin": "/admin/",
        }
    )


urlpatterns = [
    path("", api_root),
    path("admin/", admin.site.urls),
    path("biz/<str:business_identifier>/", PublicBusinessProfileView.as_view()),
    path("api/integrations/", include("integrations.urls")),
    path("api/assist/", include("assist.urls")),
    path("api/", include("adminpanel.urls")),
    path("api/", include("accounts.urls")),
    path("api/", include("chats.urls")),
    # App Links / Universal Links: lets https://<host>/<exi-id> open the app.
    path(".well-known/assetlinks.json", app_links.assetlinks),
    path(".well-known/apple-app-site-association", app_links.apple_app_site_association),
    path("apple-app-site-association", app_links.apple_app_site_association),
    # What a profile link shows in a browser: try the app, else the store.
    re_path(r"^(?:invite/|u/)?(?P<exi_id>(?i:exi-[a-z0-9]{4,}))/?$", app_links.profile_landing),
]

if settings.DEBUG and not getattr(settings, "USE_S3_MEDIA", False):
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
