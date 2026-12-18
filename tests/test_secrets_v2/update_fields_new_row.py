"""#7740: an explicitly empty update_fields writes nothing on a secrets model, new row or not."""
import uuid
from testit import helpers as th

K1 = "7" * 40
PREFIX = "ufnr_"


def _keys(obj):
    # Per-instance seam: no settings, no module patch.
    obj._secrets_key_list = lambda: [K1]
    return obj


def _credential(opts, name):
    from mojo.apps.dnsman.models import DnsCredential
    # Inert if a red run leaves it behind: inactive and unverified.
    return _keys(DnsCredential(group=opts.ufnr_group, name=PREFIX + name,
                               is_active=False, verified=False))


def _count(name):
    from mojo.apps.dnsman.models import DnsCredential
    return DnsCredential.objects.filter(name=PREFIX + name).count()


@th.django_unit_setup()
def setup_update_fields_new_row(opts):
    from mojo.apps.account.models import Group
    from mojo.apps.dnsman.models import DnsCredential, AcmeAccount
    DnsCredential.objects.filter(name__startswith=PREFIX).delete()
    AcmeAccount.objects.filter(directory_url__startswith="https://" + PREFIX).delete()
    Group.objects.filter(name__startswith=PREFIX).delete()
    opts.ufnr_group = Group.objects.create(name=PREFIX + "group", kind="organization")


@th.django_unit_test()
def test_new_mojo_secrets_row_empty_update_fields_writes_nothing(opts):
    forms = [
        ("list", lambda c: c.save(update_fields=[])),
        ("tuple", lambda c: c.save(update_fields=())),
        ("set", lambda c: c.save(update_fields=set())),
        ("generator", lambda c: c.save(update_fields=(f for f in []))),
        ("positional", lambda c: c.save(False, False, None, [])),
    ]
    for label, save in forms:
        name = "empty_" + label
        cred = _credential(opts, name)
        save(cred)
        assert cred.pk is None, f"{label}: an empty update_fields must leave the new row unsaved"
        assert _count(name) == 0, f"{label}: an empty update_fields must not insert the row"


@th.django_unit_test()
def test_new_ksm_secrets_row_empty_update_fields_writes_nothing(opts):
    from mojo.apps.dnsman.models import AcmeAccount
    url = f"https://{PREFIX}{uuid.uuid4().hex}.example.test/directory"
    account = AcmeAccount(directory_url=url)
    account.save(update_fields=[])
    assert account.pk is None, "An empty update_fields must leave the new KMS row unsaved"
    assert not AcmeAccount.objects.filter(directory_url=url).exists(), \
        "An empty update_fields must not insert the KMS row"


@th.django_unit_test()
def test_new_row_named_update_fields_still_raises(opts):
    cred = _credential(opts, "named")
    try:
        cred.save(update_fields=["name"])
    except ValueError:
        pass
    else:
        assert False, "Django's ValueError for a non-empty update_fields on a new row must be kept"
    assert _count("named") == 0, "The refused save must not insert the row"


@th.django_unit_test()
def test_new_row_plain_save_still_inserts_with_secret(opts):
    from mojo.apps.dnsman.models import DnsCredential
    cred = _credential(opts, "plain")
    cred.set_secret("api_key", "ufnr-plain-secret")
    cred.save()
    assert cred.pk is not None and _count("plain") == 1, "A plain save must insert the row"
    again = _keys(DnsCredential.objects.get(pk=cred.pk))
    assert again.get_secret("api_key") == "ufnr-plain-secret", "The secret must be readable after a re-read"


@th.django_unit_test()
def test_existing_row_pending_secret_kept_for_next_save(opts):
    from mojo.apps.dnsman.models import DnsCredential
    cred = _credential(opts, "existing")
    cred.save()
    before = DnsCredential.objects.filter(pk=cred.pk).values("mojo_secrets", "modified").first()
    cred.set_secret("api_key", "ufnr-existing-secret")
    cred.save(update_fields=[])
    after = DnsCredential.objects.filter(pk=cred.pk).values("mojo_secrets", "modified").first()
    assert after == before, "An empty update_fields must leave the stored row unchanged"
    cred.save()
    again = _keys(DnsCredential.objects.get(pk=cred.pk))
    assert again.get_secret("api_key") == "ufnr-existing-secret", "The next full save must store the pending secret"


@th.django_unit_test()
def test_cleanup(opts):
    # Last in the file, so it runs even after an earlier failure.
    from mojo.apps.account.models import Group
    from mojo.apps.dnsman.models import DnsCredential, AcmeAccount
    DnsCredential.objects.filter(name__startswith=PREFIX).delete()
    AcmeAccount.objects.filter(directory_url__startswith="https://" + PREFIX).delete()
    Group.objects.filter(name__startswith=PREFIX).delete()
    assert not DnsCredential.objects.filter(name__startswith=PREFIX).exists(), "Test rows must be removed"
