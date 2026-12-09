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
from storages.utils import clean_name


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

    # Object parameters that become request headers on a pre-signed PUT.
    # Each one is signed, so the phone must send it exactly as given.
    _PUT_HEADERS = {
        'ContentType': 'Content-Type',
        'CacheControl': 'Cache-Control',
        'ContentDisposition': 'Content-Disposition',
        'ContentEncoding': 'Content-Encoding',
        'ACL': 'x-amz-acl',
    }

    def presigned_put(self, name, content_type, expire):
        """A URL the phone PUTs the raw bytes of ``name`` to, straight into
        the bucket, and the headers it must send with them.

        The bytes never pass through nginx or Django, so the size of a body
        those would take stops mattering. The object gets the same
        parameters (ACL, Cache-Control) as one saved through Django.
        """
        key = self._normalize_name(clean_name(name))
        params = {
            k: v for k, v in self._get_write_parameters(key).items()
            if k in self._PUT_HEADERS
        }
        params['ContentType'] = content_type or params.get('ContentType') or self.default_content_type
        url = self.connection.meta.client.generate_presigned_url(
            'put_object',
            Params={'Bucket': self.bucket_name, 'Key': key, **params},
            ExpiresIn=int(expire),
            HttpMethod='PUT',
        )
        headers = {self._PUT_HEADERS[k]: str(v) for k, v in params.items()}
        return url, headers

    def delete(self, name):
        super().delete(name)
        # Forget cached URLs for a removed file (default lifetime only; others expire on their own).
        expire = int(self.querystring_expire)
        digest = hashlib.sha1(f"{self.bucket_name}|{self.location}|{name}|{expire}".encode()).hexdigest()
        cache.delete(f"exi_media_url:{digest}")
