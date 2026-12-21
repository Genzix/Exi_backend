"""Test runner that keeps tests out of the real ``data/`` folder.

accounts.user_preferences keeps preferences, statuses, vault items and more
as files under ``BASE_DIR/data``. Tests create users with small ids (1, 2…),
so without this every run overwrote the real files for those ids. Here every
such folder is pointed at a temporary copy for the run and removed after.
"""
import os
import shutil
import tempfile

from django.conf import settings
from django.test.runner import DiscoverRunner


class IsolatedDataRunner(DiscoverRunner):
    def setup_test_environment(self, **kwargs):
        super().setup_test_environment(**kwargs)
        # New-message alerts normally go out on a worker thread after commit
        # (chats.utils); in tests they run in place so they can be asserted.
        settings.CHAT_NOTIFY_INLINE = True
        from accounts import user_preferences

        real_root = os.path.join(str(settings.BASE_DIR), "data")
        self._data_root = tempfile.mkdtemp(prefix="exi-test-data-")
        self._restore = {}
        for name in dir(user_preferences):
            if not name.endswith("_DIR"):
                continue
            path = getattr(user_preferences, name)
            if not isinstance(path, str) or not path.startswith(real_root + os.sep):
                continue
            moved = os.path.join(self._data_root, os.path.relpath(path, real_root))
            os.makedirs(moved, exist_ok=True)
            self._restore[name] = path
            setattr(user_preferences, name, moved)

    def teardown_test_environment(self, **kwargs):
        from accounts import user_preferences

        for name, path in self._restore.items():
            setattr(user_preferences, name, path)
        shutil.rmtree(self._data_root, ignore_errors=True)
        super().teardown_test_environment(**kwargs)
