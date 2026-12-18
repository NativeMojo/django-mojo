"""#8540: an FCM UNREGISTERED answer retires only the exact registration sent to."""
import json
import uuid
from concurrent.futures import ThreadPoolExecutor
from testit import helpers as th

TESTIT_TIER = "bug"

PREFIX = 'pun_'
PASSWORD = 'PushUnreg##2026'


class Provider:
    """Fake FCM client handed in through device.send(client_factory=...)."""

    def __init__(self, result, before_reply=None, raise_on_send=False):
        self.result = result
        self.before_reply = before_reply
        self.raise_on_send = raise_on_send
        self.tokens = []

    def factory(self, account):
        return self

    def send(self, token=None, **kwargs):
        self.tokens.append(token)
        if self.before_reply:
            self.before_reply()
        if self.raise_on_send:
            raise RuntimeError('synthetic transport failure')
        return self.result


def unregistered():
    return {'success': False, 'outcome': 'rejected', 'error_code': 'UNREGISTERED', 'status_code': 404}


def row(user, **kwargs):
    from mojo.apps.account.models import RegisteredDevice
    return RegisteredDevice.objects.create(user=user, device_token=PREFIX + 'tok-' + uuid.uuid4().hex,
        device_id=PREFIX + uuid.uuid4().hex, platform='android', **kwargs)


def live(opts, live_mode):
    opts.pun_config.test_mode = not live_mode
    opts.pun_config.save()


@th.django_unit_setup()
def setup_unregistered(opts):
    from mojo.apps.account.models import User, Group, PushConfig
    User.objects.filter(username__startswith=PREFIX).delete()
    Group.objects.filter(name__startswith=PREFIX).delete()
    PushConfig.objects.filter(name__startswith=PREFIX).delete()
    group = Group.objects.create(name=PREFIX + uuid.uuid4().hex, kind='organization')
    opts.pun_user = User.objects.create(username=PREFIX + uuid.uuid4().hex, org=group, is_active=True)
    opts.pun_user.save_password(PASSWORD)
    opts.pun_user.save()
    opts.pun_config = PushConfig.objects.create(name=PREFIX + 'config', group=group, test_mode=True)
    opts.pun_config.set_fcm_service_account({'project_id': 'pun', 'client_email': 'pun@example.test',
                                             'private_key': 'pun-secret-canary'})
    opts.pun_config.save()
    opts.pun_old = row(opts.pun_user)
    opts.pun_new = row(opts.pun_user)


@th.django_unit_test()
def test_unregistered_retires_only_that_device(opts):
    from mojo.apps.account.models import RegisteredDevice
    old, new = opts.pun_old, opts.pun_new
    live(opts, True)
    try:
        provider = Provider(unregistered())
        delivery = old.send(title='T', body='B', config=opts.pun_config, client_factory=provider.factory)
    finally:
        live(opts, False)
    opts.pun_retired_delivery = delivery.pk
    assert provider.tokens == [old.device_token], 'The send must use the device token'
    delivery.refresh_from_db()
    assert delivery.status == 'failed', 'The delivery must still end failed'
    assert delivery.platform_data.get('device_retired') is True, 'The delivery must record the retirement'
    old_row = RegisteredDevice.objects.get(pk=old.pk)
    assert old_row.is_active is False, 'UNREGISTERED must retire the device sent to'
    assert old_row.push_enabled is True, "The owner's push setting must stay as it is"
    assert RegisteredDevice.objects.get(pk=new.pk).is_active is True, 'Other devices must stay active'


@th.django_unit_test()
def test_later_fanouts_skip_retired_device(opts):
    from mojo.apps.account.models import NotificationDelivery
    old, new = opts.pun_old, opts.pun_new
    before_old = NotificationDelivery.objects.filter(device=old).count()
    before_new = NotificationDelivery.objects.filter(device=new).count()
    for _ in range(2):
        deliveries = opts.pun_user.push_notification(title='Later', body='Fan-out')
        assert [d.device_id for d in deliveries] == [new.pk], 'Fan-out must reach only the healthy device'
    assert NotificationDelivery.objects.filter(device=old).count() == before_old, 'No new sends to the retired device'
    assert NotificationDelivery.objects.filter(device=new).count() == before_new + 2, 'Healthy device gets every send'
    assert NotificationDelivery.objects.filter(pk=opts.pun_retired_delivery).exists(), 'History must be kept'


@th.django_unit_test()
def test_reregistration_restores_device(opts):
    from mojo.decorators.limits import clear_rate_limits
    from mojo.apps.account.models import RegisteredDevice
    old = opts.pun_old
    clear_rate_limits(ip='127.0.0.1', key='login')
    assert opts.client.login(opts.pun_user.username, PASSWORD), 'Test account must authenticate'
    token = PREFIX + 'tok-' + uuid.uuid4().hex
    result = opts.client.post('/api/account/devices/push/register', json={
        'device_token': token, 'device_id': old.device_id, 'platform': 'android'})
    assert result.status_code == 200, f'Registration must succeed, got {result.status_code}'
    restored = RegisteredDevice.objects.get(device_id=old.device_id, user=opts.pun_user)
    assert restored.pk == old.pk, 'Registering again must reuse the same row'
    assert restored.is_active is True and restored.device_token == token, 'Registering again must restore the row'
    deliveries = opts.pun_user.push_notification(title='Back', body='Again')
    assert sorted(d.device_id for d in deliveries) == sorted([old.pk, opts.pun_new.pk]), \
        'A re-registered device must be in the next fan-out'


@th.django_unit_test()
def test_other_results_never_retire(opts):
    from mojo.apps.account.models import RegisteredDevice
    results = [{'success': False, 'outcome': 'rejected', 'error_code': code} for code in (
        'INVALID_ARGUMENT', 'SENDER_ID_MISMATCH', 'QUOTA_EXCEEDED', 'UNAVAILABLE', 'INTERNAL',
        'THIRD_PARTY_AUTH_ERROR', 'PERMISSION_DENIED', 'UNAUTHENTICATED', 'NOT_FOUND', 'provider_rejected')]
    results += [
        {'success': False, 'outcome': 'unknown', 'error_code': 'acceptance_unknown'},
        {'success': False, 'outcome': 'unknown', 'error_code': 'UNREGISTERED'},
        {'success': False, 'outcome': 'blocked', 'error_code': 'authentication_failed'},
        {'success': False, 'outcome': 'blocked', 'error_code': 'UNREGISTERED'},
        {'success': False, 'error_code': 'UNREGISTERED'},
        None,
    ]
    device = row(opts.pun_user)
    live(opts, True)
    try:
        cases = [Provider(r).factory for r in results]
        cases.append(Provider(unregistered(), raise_on_send=True).factory)

        def broken_factory(account):
            raise ValueError('synthetic bad service account')
        cases.append(broken_factory)
        for factory in cases:
            delivery = device.send(title='T', body='B', config=opts.pun_config, client_factory=factory)
            delivery.refresh_from_db()
            assert RegisteredDevice.objects.get(pk=device.pk).is_active is True, \
                f'{delivery.platform_data} must not retire the device'
            assert 'device_retired' not in delivery.platform_data, 'Only UNREGISTERED records a retirement'
    finally:
        live(opts, False)
        device.delete()


@th.django_unit_test()
def test_racing_token_refresh_is_not_retired(opts):
    from django.db import connections
    from mojo.apps.account.services.push import register_push_device
    from mojo.apps.account.models import RegisteredDevice
    device = row(opts.pun_user)
    fresh = PREFIX + 'tok-' + uuid.uuid4().hex

    def refresh_elsewhere():
        def work():
            try:
                register_push_device(opts.pun_user, device_id=device.device_id,
                    device_token=fresh, platform='android', fields={})
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(work).result(timeout=10)

    live(opts, True)
    try:
        provider = Provider(unregistered(), before_reply=refresh_elsewhere)
        delivery = device.send(title='T', body='B', config=opts.pun_config, client_factory=provider.factory)
        delivery.refresh_from_db()
        current = RegisteredDevice.objects.get(pk=device.pk)
        assert current.device_token == fresh, 'The refresh must have landed during the send'
        assert current.is_active is True, 'An answer for the old token must not retire the refreshed row'
        assert delivery.platform_data.get('device_retired') is False, 'The delivery must record no retirement'
    finally:
        live(opts, False)
        device.delete()


@th.django_unit_test()
def test_tokens_stay_private(opts):
    from mojo.apps.account.models import NotificationDelivery, RegisteredDevice
    device = RegisteredDevice.objects.get(pk=opts.pun_old.pk)
    delivery = NotificationDelivery.objects.get(pk=opts.pun_retired_delivery)
    for text in (json.dumps(delivery.platform_data), json.dumps(delivery.to_dict('default'), default=str),
                 json.dumps(device.to_dict('default'), default=str)):
        assert opts.pun_old.device_token not in text, 'The sent token must never appear in evidence'
        assert device.device_token not in text, 'The current token must never appear in evidence'
        assert 'pun-secret-canary' not in text, 'Credentials must never appear in evidence'


@th.django_unit_test()
def test_owned_push_config_is_removed(opts):
    # Last in the file, so it runs even after an earlier failure: the config
    # is installation-wide state other suites count.
    from mojo.apps.account.models import PushConfig
    PushConfig.objects.filter(pk=opts.pun_config.pk).delete()
    assert not PushConfig.objects.filter(pk=opts.pun_config.pk).exists(), \
        'The push config this file created must be removed'
