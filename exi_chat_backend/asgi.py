import os
import django

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'exi_chat_backend.settings')
django.setup()

# Import the Redis client and backends now, on the main thread, before any
# request arrives. Otherwise the first HTTP request (cache, in a worker thread)
# and the first WebSocket (channel layer, on the event loop) import `redis` at
# the same moment and crash with a circular-import / _DeadlockError.
from django.conf import settings
if 'channels_redis' in settings.CHANNEL_LAYERS['default']['BACKEND']:
    import redis  # noqa: F401
    import redis.asyncio  # noqa: F401
    import channels_redis.core  # noqa: F401
    import django_redis.client  # noqa: F401
    import django_redis.pool  # noqa: F401

from django.core.asgi import get_asgi_application
from channels.routing import ProtocolTypeRouter, URLRouter
from chats.middleware import JWTAuthMiddleware
import chats.routing

application = ProtocolTypeRouter({
    "http": get_asgi_application(),
    "websocket": JWTAuthMiddleware(
        URLRouter(
            chats.routing.websocket_urlpatterns
        )
    ),
})
