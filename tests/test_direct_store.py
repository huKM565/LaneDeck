from uuid import UUID

import pytest

from lanedeck.store import Store


def test_personal_protocol_credentials_survive_restart_and_revoke(tmp_path):
    path = tmp_path / "bot.db"
    store = Store(path)
    first = store.create_key("Первый", set(), protocols={"vless", "hysteria2"})
    second = store.create_key("Второй", set(), protocols={"vless", "hysteria2"})
    first_access = store.direct_access(first.id)
    assert {item.protocol for item in first_access} == {"vless", "hysteria2"}
    vless = next(item for item in first_access if item.protocol == "vless")
    UUID(vless.credential)
    assert not {item.credential for item in first_access}.intersection(
        item.credential for item in store.direct_access(second.id)
    )
    store.close()
    store = Store(path)
    assert store.direct_access(first.id) == first_access
    store.revoke_key(first.id)
    assert not any(item.key_id == first.id for item in store.protocol_users("vless"))
    assert any(item.key_id == second.id for item in store.protocol_users("vless"))
    assert {item["protocol"] for item in store.direct_jobs()} == {"vless", "hysteria2"}
    store.close()


def test_application_cannot_acknowledge_a_newer_change(tmp_path):
    store = Store(tmp_path / "bot.db")
    key = store.create_key("Первый", set(), protocols={"vless"})
    revision = store.direct_jobs()[0]["revision"]
    store.revoke_key(key.id)
    store.settle_direct("vless", revision)
    assert store.direct_pending(key.id)
    latest = store.direct_jobs()[0]["revision"]
    store.settle_direct("vless", latest)
    assert not store.direct_pending(key.id)
    store.close()


def test_disabled_credentials_are_retained_but_not_authorized(tmp_path):
    store = Store(tmp_path / "bot.db")
    key = store.create_key("Первый", set(), protocols={"vless"})
    credential = store.direct_access(key.id)[0].credential
    store.replace_direct(key.id, {"hysteria2"})
    assert store.protocol_users("vless") == []
    store.replace_direct(key.id, {"vless"})
    assert store.direct_access(key.id)[0].credential == credential
    store.revoke_key(key.id)
    with pytest.raises(ValueError):
        store.replace_direct(key.id, {"vless"})
    store.close()


def test_later_users_do_not_put_a_fully_revoked_key_back_into_revoking_state(tmp_path):
    store = Store(tmp_path / "bot.db")
    key = store.create_key("Первый", set(), protocols={"vless"})
    store.revoke_key(key.id)
    job = store.direct_jobs()[0]
    store.settle_direct("vless", job["revision"])
    store.create_key("Второй", set(), protocols={"vless"})
    assert store.direct_pending(key.id) == []
    store.close()


def test_a_removed_protocol_does_not_block_an_unrelated_future_subscription(tmp_path):
    store = Store(tmp_path / "bot.db")
    key = store.create_key("Первый", set(), protocols={"vless", "hysteria2"})
    store.replace_direct(key.id, {"hysteria2"})
    for job in store.direct_jobs():
        store.settle_direct(job["protocol"], job["revision"])
    store.create_key("Второй", set(), protocols={"vless"})
    assert store.direct_pending(key.id) == []
    store.close()
