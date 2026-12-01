import json
import os
import sys
import zipfile
from hashlib import sha256

import pytest


@pytest.fixture
def reality_request(tmp_path, monkeypatch):
    from contextlib import nullcontext
    from types import SimpleNamespace

    from lanedeck import provision
    from lanedeck.models import Settings

    secured = SimpleNamespace(selected_alpn_protocol=lambda: "h2")
    context = SimpleNamespace(set_alpn_protocols=lambda protocols: None,
                              wrap_socket=lambda *args, **kwargs: nullcontext(secured))
    monkeypatch.setattr(provision.ssl, "create_default_context", lambda: context)
    monkeypatch.setattr(provision.socket, "create_connection", lambda *args, **kwargs: nullcontext(None))
    monkeypatch.setattr(provision, "ensure_xray", lambda binary: None)
    monkeypatch.setattr(provision, "free_port", lambda preferred, **kwargs: preferred)
    monkeypatch.setattr(provision, "firewall_rule", lambda *args: None)
    binary = tmp_path / "xray"
    binary.write_text(f"#!{sys.executable}\nprint('PrivateKey: new-private-key')\n"
                      "print('Password (PublicKey): new-public-key')\nprint('Hash32: hash')\n")
    binary.chmod(0o755)
    return {"protocol": "vless", "host": "8.8.8.8", "port": 443,
            "target": Settings("token", 1).reality_target,
            "direct_dir": str(tmp_path / "direct"), "binary": str(binary)}


def test_default_vless_provisioning_uses_vk_for_target_and_export(reality_request, tmp_path):
    from urllib.parse import parse_qs, urlsplit

    from lanedeck import provision
    from lanedeck.direct import connection_uri, server_config
    from lanedeck.models import DirectAccess

    provision.prepare(tmp_path / "request.json", reality_request)
    meta = json.loads((tmp_path / "direct/vless.meta.json").read_text())
    user = DirectAccess(1, "vless", "test-user")
    config = server_config("vless", [user], meta)
    assert config["inbounds"][0]["streamSettings"]["realitySettings"]["target"] == "www.vk.com:443"
    assert parse_qs(urlsplit(connection_uri(user, meta, "test")).query)["sni"] == ["www.vk.com"]


def test_switching_reality_target_preserves_existing_key_pair(reality_request, tmp_path):
    from lanedeck import provision

    directory = tmp_path / "direct"
    directory.mkdir()
    meta_path = directory / "vless.meta.json"
    meta_path.write_text(json.dumps({"target": "www.microsoft.com", "private_key": "existing-private-key",
                                     "public_key": "existing-public-key", "short_id": "0123456789abcdef",
                                     "port": 443, "requested_port": 443, "api_port": 10085}))
    reality_request["target"] = "www.vk.com"
    provision.prepare(tmp_path / "request.json", reality_request)
    meta = json.loads(meta_path.read_text())
    assert meta["target"] == "www.vk.com"
    assert meta["private_key"] == "existing-private-key"
    assert meta["public_key"] == "existing-public-key"
    assert meta["short_id"] == "0123456789abcdef"


@pytest.mark.parametrize("public_label", ["Password (PublicKey)", "Password", "PublicKey"])
def test_reality_accepts_xray_public_key_labels(tmp_path, monkeypatch, public_label):
    from contextlib import nullcontext
    from types import SimpleNamespace

    from lanedeck import provision

    secured = SimpleNamespace(selected_alpn_protocol=lambda: "h2")
    context = SimpleNamespace(set_alpn_protocols=lambda protocols: None,
                              wrap_socket=lambda *args, **kwargs: nullcontext(secured))
    monkeypatch.setattr(provision.ssl, "create_default_context", lambda: context)
    monkeypatch.setattr(provision.socket, "create_connection", lambda *args, **kwargs: nullcontext(None))
    binary = tmp_path / "xray"
    binary.write_text(f"#!{sys.executable}\nprint('PrivateKey: private-test-key')\n"
                      f"print('{public_label}: public-test-key')\nprint('Hash32: hash-is-not-public-key')\n")
    binary.chmod(0o755)
    result = provision.reality_parameters(binary, "www.example.com")
    assert result["private_key"] == "private-test-key"
    assert result["public_key"] == "public-test-key"


def test_reality_reads_keys_from_native_xray(monkeypatch):
    from contextlib import nullcontext
    from pathlib import Path
    from types import SimpleNamespace

    from lanedeck import provision

    executable = os.environ.get("LANEDECK_XRAY_BIN")
    if not executable:
        pytest.skip("LANEDECK_XRAY_BIN is not set")
    secured = SimpleNamespace(selected_alpn_protocol=lambda: "h2")
    context = SimpleNamespace(set_alpn_protocols=lambda protocols: None,
                              wrap_socket=lambda *args, **kwargs: nullcontext(secured))
    monkeypatch.setattr(provision.ssl, "create_default_context", lambda: context)
    monkeypatch.setattr(provision.socket, "create_connection", lambda *args, **kwargs: nullcontext(None))
    result = provision.reality_parameters(Path(executable), "www.example.com")
    _, derived = provision.run(executable, "x25519", "-i", result["private_key"])
    assert f"Password (PublicKey): {result['public_key']}" in derived


def test_downloaded_binary_is_never_installed_with_wrong_checksum(tmp_path):
    from lanedeck.provision import install_archive
    archive = tmp_path / "xray.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("xray", b"not a verified executable")
    destination = tmp_path / "engines/xray"
    with pytest.raises(ValueError):
        install_archive(archive, "0" * 64, destination)
    assert not destination.exists()


def test_engine_installation_allows_service_user_to_execute_under_private_umask(tmp_path, monkeypatch):
    from lanedeck import provision

    monkeypatch.setattr(provision.platform, "machine", lambda: "x86_64")
    content = bytearray(64)
    content[:7] = b"\x7fELF\x02\x01\x01"
    content[18:20] = (62).to_bytes(2, "little")
    archive = tmp_path / "xray.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("xray", content)
    binary = tmp_path / "engines/xray"
    previous = os.umask(0o077)
    try:
        provision.install_archive(archive, sha256(archive.read_bytes()).hexdigest(), binary)
    finally:
        os.umask(previous)
    assert binary.parent.stat().st_mode & 0o001, "olcrtc cannot traverse the engine directory"
    assert binary.stat().st_mode & 0o005 == 0o005


def test_archive_extraction_does_not_write_other_files(tmp_path):
    from lanedeck.provision import install_archive
    archive = tmp_path / "xray.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("../../escape", b"bad")
        bundle.writestr("xray", b"\x7fELF" + b"\0" * 80)
    with pytest.raises(ValueError):
        install_archive(archive, sha256(archive.read_bytes()).hexdigest(), tmp_path / "engine/xray")
    assert not (tmp_path.parent / "escape").exists()


def test_ip_certificate_request_uses_ip_identifier_and_no_insecure_option(tmp_path):
    from lanedeck.provision import certificate_command
    request = {"host": "8.8.8.8", "venv": str(tmp_path / "venv"), "acme_state": str(tmp_path / "acme")}
    args = certificate_command(request)
    assert args[args.index("--ip-address") + 1] == "8.8.8.8"
    assert args[args.index("--preferred-profile") + 1] == "shortlived"
    assert "--standalone" in args
    assert "--no-verify-ssl" not in args


def test_domain_certificate_request_uses_domain_identifier(tmp_path):
    from lanedeck.provision import certificate_command
    request = {"host": "panel.example.com", "venv": str(tmp_path / "venv"), "acme_state": str(tmp_path / "acme")}
    args = certificate_command(request)
    assert args[args.index("-d") + 1] == "panel.example.com"
    assert "--ip-address" not in args


def test_firewall_keeps_foreign_rule_and_removes_only_owned_rules(tmp_path, monkeypatch):
    from lanedeck.provision import cleanup_firewall, firewall_rule
    state = tmp_path / "rules.json"
    state.write_text(json.dumps({"443/tcp": "Foreign web server"}))
    fake = tmp_path / "ufw"
    fake.write_text(f"#!{sys.executable}\n" + '''import json, os, shlex, sys
from pathlib import Path
path = Path(os.environ["TEST_UFW_STATE"])
rules = json.loads(path.read_text())
args = sys.argv[1:]
if args == ["status"]:
    print("Status: active")
    for port, label in rules.items(): print(f"{port} ALLOW IN Anywhere # {label}")
elif args == ["show", "added"]:
    for port, label in rules.items(): print(shlex.join(["ufw", "allow", port, "comment", label]))
elif args[0] == "allow":
    rules[args[1]] = args[3]
elif args[:3] == ["--force", "delete", "allow"]:
    rules.pop(args[3], None)
else:
    sys.exit(1)
path.write_text(json.dumps(rules))
''')
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    monkeypatch.setenv("TEST_UFW_STATE", str(state))
    firewall_rule(443, "tcp")
    firewall_rule(8443, "udp")
    assert json.loads(state.read_text()) == {"443/tcp": "Foreign web server", "8443/udp": "lanedeck-direct-8443-udp"}
    cleanup_firewall()
    assert json.loads(state.read_text()) == {"443/tcp": "Foreign web server"}


def test_certificate_restart_failure_is_retried_even_when_certificate_bytes_no_longer_change(tmp_path, monkeypatch):
    from hashlib import sha256

    from lanedeck import provision
    root = tmp_path / "direct"
    root.mkdir()
    live = tmp_path / "acme/config/live/lanedeck"
    live.mkdir(parents=True)
    (live / "fullchain.pem").write_text("new certificate")
    (live / "privkey.pem").write_text("private key")
    source = root / "hysteria2.json"
    source.write_text(json.dumps({"inbounds": [{"streamSettings": {"tlsSettings": {
        "certificates": [{"certificate": ["old certificate"], "key": ["private key"]}]}}}]}))
    meta = root / "hysteria2.meta.json"
    meta.write_text('{"applied_certificate_sha256":"old"}')
    fail_restart = [True]
    def external(*args, **kwargs):
        if args[:2] == ("openssl", "x509"):
            return 0, "notAfter=Dec 10 00:00:00 2026 GMT"
        if args[:2] == ("systemctl", "restart") and fail_restart[0]:
            raise ValueError("restart failed")
        return 0, ""
    monkeypatch.setattr(provision, "run", external)
    request = {"direct_dir": str(root), "acme_state": str(tmp_path / "acme"),
               "venv": str(tmp_path / "venv"), "binary": "/unused/xray"}
    with pytest.raises(ValueError):
        provision.renew(request)
    assert json.loads(meta.read_text())["applied_certificate_sha256"] == "old"
    fail_restart[0] = False
    provision.renew(request)
    assert json.loads(meta.read_text())["applied_certificate_sha256"] == sha256(b"new certificate").hexdigest()
