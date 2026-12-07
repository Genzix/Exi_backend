"""DigitalOcean Spaces storage for Exi media.

Signed URLs contain a timestamp, so signing on every request gives a new URL
for the same file each time; the app's image cache is keyed by URL and would
re-download every avatar on every refresh. This storage reuses a signed URL
for half its lifetime, so the URL stays stable while it is still valid for at
least the other half.
"""

import hashlib

from django.core.cache import cache
from storages.backends.s3 import S3Storage


class ExiSpacesStorage(S3Storage):
    def url(self, name, parameters=None, expire=None, http_method=None):
        if parameters or http_method or not self.querystring_auth:
            return super().url(name, parameters=parameters, expire=expire, http_method=http_method)

        expire = int(expire or self.querystring_expire)
        digest = hashlib.sha1(f"{self.bucket_name}|{self.location}|{name}|{expire}".encode()).hexdigest()
        key = f"exi_media_url:{digest}"
        url = cache.get(key)
        if url:
            return url
        url = super().url(name, expire=expire)
        cache.set(key, url, timeout=max(expire // 2, 1))
        return url

    def delete(self, name):
        super().delete(name)
        # Forget cached URLs for a removed file (default lifetime only; others expire on their own).
        expire = int(self.querystring_expire)
        digest = hashlib.sha1(f"{self.bucket_name}|{self.location}|{name}|{expire}".encode()).hexdigest()
        cache.delete(f"exi_media_url:{digest}")
