"""Find out why push notifications (messages, calls) don't reach a phone.

    python manage.py push_doctor                 # config + every device
    python manage.py push_doctor 8297048755      # ...and send that user 2 test pushes

Checks, in order: the Firebase key file loads, Google gives an access token,
which devices have a push token, then sends the user's devices two real
pushes and prints Firebase's exact answer for each:

  1. "plain": a normal notification Android draws itself (no app code runs).
  2. "app-drawn": data-only, high priority, like calls and rich message
     pushes; the app's ExiMessagingService must wake up and draw it.

If 1 shows on the phone and 2 doesn't, the server and Firebase are fine and
the app (or the phone's battery settings) is not waking up while closed.
"""
import json
import time
import urllib.error
import urllib.request

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand

from accounts.models import UserDevice
from chats import utils


class Command(BaseCommand):
    help = 'Diagnose push notifications: Firebase config, device tokens, test sends.'

    def add_arguments(self, parser):
        parser.add_argument('username', nargs='?', help='Send test pushes to this user (phone/email/username).')

    def handle(self, *args, username=None, **opts):
        ok, bad, info = self.style.SUCCESS, self.style.ERROR, self.style.WARNING

        sa = utils._load_firebase_service_account()
        if not sa:
            self.stdout.write(bad('FAIL  Firebase key not loaded: check FIREBASE_SERVICE_ACCOUNT_FILE in .env (see warnings above).'))
            return
        project = sa['project_id']
        self.stdout.write(ok(f'OK    Firebase key loaded, project_id = {project}'))
        self.stdout.write('      The app\'s google-services.json must use this same project_id.')

        try:
            access = utils._get_fcm_v1_access_token(sa)
        except Exception as exc:  # noqa: BLE001 - report anything
            access, err = None, exc
        else:
            err = None
        if not access:
            self.stdout.write(bad(f'FAIL  Google refused an access token: {err}. Key revoked, or server clock wrong (check `timedatectl`).'))
            return
        self.stdout.write(ok('OK    Google access token obtained'))

        self.stdout.write('\nActive devices:')
        for d in UserDevice.objects.filter(is_active=True).select_related('user').order_by('user__username'):
            tok = 'token YES' if d.push_token else 'token NO '
            self.stdout.write(
                f'  {d.user.username:<16} {d.platform:<8} app {d.app_version or "?":<7} {tok} '
                f'rich_push={d.rich_push!s:<5} last active {d.last_active:%d %b %H:%M}'
            )

        if not username:
            self.stdout.write(info('\nGive a username to send test pushes: python manage.py push_doctor <username>'))
            return

        user = get_user_model().objects.filter(username=username).first()
        if user is None:
            self.stdout.write(bad(f'\nNo user with username {username!r}. Copy one from the list above.'))
            return
        devices = list(UserDevice.objects.filter(user=user, is_active=True).exclude(push_token=''))
        if not devices:
            self.stdout.write(bad(
                f'\nFAIL  {username} has no device with a push token. On that phone: allow notifications '
                'for exi, swipe the app away and open it again (it re-registers on every start), then rerun.'
            ))
            return

        endpoint = f'https://fcm.googleapis.com/v1/projects/{project}/messages:send'
        stamp = time.strftime('%H:%M:%S')
        tests = [
            ('plain', {
                'notification': {'title': 'Exi test (plain)', 'body': f'Server push works · {stamp}'},
                'data': {'type': 'push_test'},
                'android': {'priority': 'HIGH'},
            }),
            ('app-drawn', {
                'data': {
                    'type': 'push_test', 'category': 'general',
                    'title': 'Exi test (app-drawn)', 'body': f'App woke up while closed · {stamp}',
                    'sent_at': str(int(time.time() * 1000)),
                },
                'android': {'priority': 'HIGH'},
            }),
        ]
        self.stdout.write(f'\nSending to {username} ({len(devices)} device(s)) at {stamp}:')
        for d in devices:
            self.stdout.write(f'  device {d.device_name or d.device_id} ({d.platform}), token …{d.push_token[-12:]}')
            for name, msg in tests:
                body = json.dumps({'message': {'token': d.push_token, **msg}}).encode()
                req = urllib.request.Request(endpoint, data=body, method='POST', headers={
                    'Authorization': f'Bearer {access}', 'Content-Type': 'application/json',
                })
                try:
                    with urllib.request.urlopen(req, timeout=10):
                        self.stdout.write(ok(f'    {name:<10} accepted by Firebase'))
                except urllib.error.HTTPError as exc:
                    detail = exc.read().decode('utf-8', 'ignore')
                    self.stdout.write(bad(f'    {name:<10} REJECTED {exc.code}: {detail[:400]}'))
                    if 'SENDER_ID_MISMATCH' in detail or exc.code == 403:
                        self.stdout.write(bad('               -> key file and app are from different Firebase projects.'))
                    elif 'UNREGISTERED' in detail:
                        self.stdout.write(bad('               -> token is dead (app reinstalled/data cleared). Open the app to re-register.'))
                except (urllib.error.URLError, TimeoutError) as exc:
                    self.stdout.write(bad(f'    {name:<10} network error: {exc}'))

        self.stdout.write(
            '\nNow look at the phone:\n'
            '  both appear           -> push works; retest a real message/call.\n'
            '  only "plain" appears  -> app is not woken while closed: battery optimisation /\n'
            '                           autostart off for exi, or the build lacks ExiMessagingService.\n'
            '  neither appears       -> notifications blocked for exi in phone settings, or\n'
            '                           the token belongs to another install of the app.'
        )
