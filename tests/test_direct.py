import asyncio
import base64
import json
import os
import shutil
import subprocess
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from lanedeck.models import DirectAccess


def metadata(tmp_path):
    return {"host": "203.0.113.10", "port": 443, "api_port": 10085,
            "target": "www.example.com", "private_key": base64.urlsafe_b64encode(b"\x01" * 32).decode().rstrip("="),
            "public_key": "public-key", "short_id": "0123456789abcdef",
            "certificate": str(tmp_path / "cert.pem"), "certificate_key": str(tmp_path / "key.pem")}


def test_vless_and_hysteria_export_personal_credentials(tmp_path):
    from lanedeck.direct import connection_uri
    vless = urlsplit(connection_uri(DirectAccess(1, "vless", "11111111-1111-4111-8111-111111111111"), metadata(tmp_path), "Илья"))
    assert vless.hostname == "203.0.113.10"
    assert vless.username == "11111111-1111-4111-8111-111111111111"
    query = parse_qs(vless.query)
    assert query["security"] == ["reality"]
    assert query["pbk"] == ["public-key"]
    assert query["flow"] == ["xtls-rprx-vision"]
    hy2 = urlsplit(connection_uri(DirectAccess(1, "hysteria2", "per-user-password"), metadata(tmp_path), "Илья"))
    assert hy2.scheme == "hysteria2" and hy2.username == "per-user-password"
    assert "insecure" not in parse_qs(hy2.query)


def test_empty_user_list_cannot_be_rendered_as_an_open_proxy(tmp_path):
    from lanedeck.direct import server_config
    for protocol in ("vless", "hysteria2"):
        with pytest.raises(ValueError):
            server_config(protocol, [], metadata(tmp_path))


@pytest.mark.parametrize("protocol,inline", [("vless", False), ("hysteria2", False), ("hysteria2", True)])
def test_generated_configs_are_accepted_by_real_xray(tmp_path, protocol, inline):
    from lanedeck.direct import server_config
    configured = os.environ.get("LANEDECK_XRAY_BIN") or shutil.which("xray")
    if not configured:
        pytest.skip("Xray binary is not available")
    binary = Path(configured)
    assert binary.is_file(), "LANEDECK_XRAY_BIN must point to an Xray executable"
    cert = tmp_path / "cert.pem"
    key = tmp_path / "key.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
                    "-keyout", str(key), "-out", str(cert), "-days", "1", "-nodes",
                    "-subj", "/CN=203.0.113.10", "-addext", "subjectAltName=IP:203.0.113.10"],
                   check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    info = metadata(tmp_path)
    if inline:
        info.update(certificate_data=cert.read_text().splitlines(), certificate_key_data=key.read_text().splitlines())
    config = server_config(protocol, [DirectAccess(1, protocol, "11111111-1111-4111-8111-111111111111")], info)
    # Public access is authenticated; management is bound only to loopback.
    assert config["api"]["listen"] == "127.0.0.1:10085"
    source = tmp_path / "config.json"
    source.write_text(json.dumps(config))
    result = subprocess.run([str(binary), "run", "-test", "-config", str(source)], capture_output=True, text=True, timeout=15, check=False)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("host", ["127.0.0.1", "192.168.1.1", "bad/path", "a\n#update: 2", "user@host", "-flag"])
def test_invalid_public_address_is_rejected(host):
    from lanedeck.direct import normalize_host
    with pytest.raises(ValueError):
        normalize_host(host)


def test_subscription_mixes_direct_and_room_connections(tmp_path):
    from lanedeck.subscriptions import render
    text = render("Тест", "00" * 32, [], None, direct_links=["vless://id@203.0.113.10:443#VLESS",
                                                              "hysteria2://pass@203.0.113.10:443#Hy2"]).decode()
    assert "vless://id@203.0.113.10:443#VLESS\n" in text
    assert "hysteria2://pass@203.0.113.10:443#Hy2\n" in text


def test_last_revoke_wipes_credentials_from_restartable_configuration(tmp_path, monkeypatch):
    import lanedeck.direct as direct_module
    from lanedeck.direct import DirectManager
    from lanedeck.models import Settings
    source = tmp_path / "direct/vless.json"
    source.parent.mkdir()
    source.write_text('{"inbounds":[{"settings":{"clients":[{"id":"revoked-secret"}]}}]}')
    async def system_command(*args, **kwargs):
        return (3, "inactive") if "is-active" in args else (0, "")
    monkeypatch.setattr(direct_module, "command", system_command)
    manager = DirectManager(Settings("token", 1, bonding=False, direct_dir=source.parent), lock_path=tmp_path / "lock")
    asyncio.run(manager.apply("vless", [], "8.8.8.8", False))
    assert "revoked-secret" not in source.read_text()
    assert json.loads(source.read_text())["inbounds"] == []


@pytest.mark.parametrize("failed_step", ["daemon-reload", "enable", "restart", "is-active"])
def test_failed_service_start_identifies_step_and_exit_status_without_exposing_output(tmp_path, monkeypatch, failed_step):
    from lanedeck import direct
    from lanedeck.models import Settings
    from lanedeck.relay import RelayError

    directory, units = tmp_path / "direct", tmp_path / "units"
    directory.mkdir()
    units.mkdir()
    (directory / "vless.meta.json").write_text(json.dumps(metadata(tmp_path)))
    async def external(*args, **kwargs):
        if args[:2] == ("systemctl", failed_step):
            return 1, "untrusted output with private-secret"
        if args[:2] == ("systemctl", "show"):
            return 0, "Result=exit-code\nExecMainStatus=203\nIgnored=private-secret\n"
        return 0, ""
    monkeypatch.setattr(direct, "command", external)
    settings = Settings("token", 1, bonding=False, direct_dir=directory,
                        direct_bin=tmp_path / "xray", unit_dir=units)
    manager = direct.DirectManager(settings, lock_path=tmp_path / "lock")
    with pytest.raises(RelayError) as error:
        asyncio.run(manager._start_prepared("vless", [DirectAccess(1, "vless", "test-credential")],
                                            manager.unit("vless")))
    assert f"systemctl {failed_step}" in str(error.value)
    assert "ExecMainStatus=203" in str(error.value)
    assert "journalctl -u lanedeck-vless.service" in str(error.value)
    assert "private-secret" not in str(error.value)
    assert "test-credential" not in str(error.value)


def test_changing_users_of_a_prepared_server_does_not_depend_on_download_or_ca_availability(tmp_path, monkeypatch):
    import time

    from lanedeck import direct as direct_module
    from lanedeck.direct import DirectManager
    from lanedeck.models import Settings

    directory, units = tmp_path / "direct", tmp_path / "units"
    directory.mkdir()
    units.mkdir()
    engine = tmp_path / "engines"
    engine.mkdir(mode=0o700)
    binary = engine / "xray"
    binary.touch()
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    cert.write_text("certificate")
    key.write_text("private key")
    info = {"host": "8.8.8.8", "port": 443, "requested_port": 443, "api_port": 10086,
            "engine_version": "26.11.9", "certificate": str(cert), "certificate_key": str(key),
            "certificate_expiry": time.time() + 3600}
    (directory / "hysteria2.meta.json").write_text(json.dumps(info))
    (units / "lanedeck-cert-renew.timer").touch()
    (directory / "hysteria2.json").write_text('{"old-user":"revoked-secret"}')
    async def external(*args, **kwargs):
        if "lanedeck.provision" in args:
            raise RuntimeError("network / CA unavailable")
        return 0, ""
    monkeypatch.setattr(direct_module, "command", external)
    settings = Settings("token", 1, bonding=False, direct_dir=directory, direct_bin=binary, unit_dir=units)
    manager = DirectManager(settings, lock_path=tmp_path / "lock")
    asyncio.run(manager.apply("hysteria2", [DirectAccess(2, "hysteria2", "second-password")], "8.8.8.8", True))
    assert engine.stat().st_mode & 0o001, "cached provisioning must repair olcrtc's access to Xray"
    config = (directory / "hysteria2.json").read_text()
    assert "revoked-secret" not in config and "second-password" in config
