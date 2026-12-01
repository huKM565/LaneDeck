"""Bounded, root-owned provisioning for public Xray connections."""

import argparse
import fcntl
import ipaddress
import json
import os
import platform
import re
import secrets
import shlex
import shutil
import signal
import socket
import sqlite3
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile
from hashlib import sha256
from pathlib import Path

from .direct import XRAY_VERSION, normalize_host, parse_counters
from .relay import _atomic_write, _unit_argument
from .store import Store

CERTBOT_VERSION = "5.6.0"
RELEASE = f"https://github.com/XTLS/Xray-core/releases/download/v{XRAY_VERSION}"


def run(*args: str, timeout: float = 60, check: bool = True) -> tuple[int, str]:
    # Inherit the helper's process group so bot cancellation also kills pip/certbot children.
    process = subprocess.Popen(list(map(str, args)), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               env={**os.environ, "LC_ALL": "C"})
    try:
        output, _ = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        kill_tree(process.pid)
        process.communicate()
        raise ValueError("Системная команда не завершилась вовремя.") from None
    if check and process.returncode:
        # Never include captured output: commands can print private key material.
        raise ValueError("Не удалось выполнить системную команду подготовки.")
    return process.returncode, output.decode("utf-8", errors="replace")


def kill_tree(pid: int) -> None:
    try:
        children = Path(f"/proc/{pid}/task/{pid}/children").read_text().split()
    except OSError:
        children = []
    for child in children:
        kill_tree(int(child))
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def install_archive(archive: Path, expected: str, destination: Path) -> None:
    if not re.fullmatch(r"[a-fA-F0-9]{64}", expected) or sha256(archive.read_bytes()).hexdigest().lower() != expected.lower():
        raise ValueError("SHA-256 Xray не совпал. Установка остановлена.")
    with zipfile.ZipFile(archive) as bundle:
        info = bundle.getinfo("xray")
        if info.file_size > 160 * 1024 * 1024:
            raise ValueError("Бинарник Xray слишком большой.")
        content = bundle.read(info)
    machine = {"x86_64": 62, "aarch64": 183, "arm64": 183}.get(platform.machine())
    if (len(content) < 64 or content[:7] != b"\x7fELF\x02\x01\x01"
            or machine is None or int.from_bytes(content[18:20], "little") != machine):
        raise ValueError("Архив содержит неподходящий ELF-бинарник Xray.")
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
    destination.parent.chmod(0o755)
    descriptor, name = tempfile.mkstemp(dir=destination.parent, prefix=".xray-")
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(content)
            os.fchmod(stream.fileno(), 0o755)
        os.replace(name, destination)
    finally:
        Path(name).unlink(missing_ok=True)


def download(url: str, destination: Path, limit: int) -> None:
    # Both URL and redirects must stay HTTPS; no credentials/URL from Telegram.
    with urllib.request.urlopen(url, timeout=30) as response:
        if not response.url.startswith("https://"):
            raise ValueError("Загрузка перенаправлена на незащищённый адрес.")
        total = 0
        with destination.open("wb") as output:
            while block := response.read(128 * 1024):
                total += len(block)
                if total > limit:
                    raise ValueError("Файл загрузки слишком большой.")
                output.write(block)


def ensure_xray(binary: Path) -> None:
    if binary.is_file():
        code, version = run(str(binary), "version", check=False)
        if code == 0 and version.startswith(f"Xray {XRAY_VERSION} "):
            return
    asset = {"x86_64": "Xray-linux-64.zip", "aarch64": "Xray-linux-arm64-v8a.zip",
             "arm64": "Xray-linux-arm64-v8a.zip"}.get(platform.machine())
    if not asset:
        raise ValueError("Для прямых протоколов поддерживаются amd64 и arm64.")
    with tempfile.TemporaryDirectory(prefix="lanedeck-engine-") as directory:
        archive, digest = Path(directory) / "xray.zip", Path(directory) / "digest"
        download(f"{RELEASE}/{asset}", archive, 100 * 1024 * 1024)
        download(f"{RELEASE}/{asset}.dgst", digest, 16 * 1024)
        match = re.search(r"(?im)^SHA2?-256\s*=\s*([a-f0-9]{64})\s*$", digest.read_text())
        if not match:
            raise ValueError("Официальный SHA-256 Xray не найден.")
        install_archive(archive, match[1], binary)
    _, version = run(str(binary), "version")
    if not version.startswith(f"Xray {XRAY_VERSION} "):
        raise ValueError("Проверьте версию установленного Xray.")


def certificate_command(request: dict, *, renew: bool = False) -> list[str]:
    root = Path(request["acme_state"])
    args = [str(Path(request["venv"]) / "bin/certbot"), "renew" if renew else "certonly",
            "--config-dir", str(root / "config"), "--work-dir", str(root / "work"),
            "--logs-dir", str(root / "logs"), "--non-interactive"]
    if renew:
        return args + ["--no-random-sleep-on-renew"]
    args += ["--standalone", "--preferred-profile", "shortlived", "--agree-tos",
             "--register-unsafely-without-email", "--cert-name", "lanedeck", "--keep-until-expiring"]
    try:
        ipaddress.ip_address(request["host"])
    except ValueError:
        args += ["-d", request["host"]]
    else:
        args += ["--ip-address", request["host"]]
    return args


def firewall_rule(port: int, protocol: str) -> None:
    if not shutil.which("ufw"):
        return
    _, status = run("ufw", "status", check=False)
    if "Status: active" in status:
        # UFW updates a pre-existing rule's comment; never take ownership of a foreign rule.
        if any(re.match(rf"^{port}(?:/{protocol})?\s+(?:\(v6\)\s+)?ALLOW(?: IN)?\s+Anywhere", line)
               for line in status.splitlines()):
            return
        run("ufw", "allow", f"{port}/{protocol}", "comment", f"lanedeck-direct-{port}-{protocol}")


def cleanup_firewall() -> None:
    if not shutil.which("ufw"):
        return
    _, added = run("ufw", "show", "added")
    for line in added.splitlines():
        args = shlex.split(line)
        if len(args) != 5 or args[:2] != ["ufw", "allow"] or args[3] != "comment":
            continue
        match = re.fullmatch(r"(\d{1,5})/(tcp|udp)", args[2])
        if match and args[4] == f"lanedeck-direct-{match[1]}-{match[2]}":
            run("ufw", "--force", "delete", *args[1:])


def ensure_certbot(request: dict) -> None:
    executable = Path(request["venv"]) / "bin/certbot"
    if executable.is_file():
        return
    run(sys.executable, "-m", "venv", request["venv"], timeout=120)
    run(str(Path(request["venv"]) / "bin/python"), "-m", "pip", "--disable-pip-version-check",
        "--timeout", "30", "--retries", "2", "install", f"certbot=={CERTBOT_VERSION}", timeout=600)


def certificate_paths(request: dict) -> tuple[Path, Path]:
    directory = Path(request["acme_state"]) / "config/live/lanedeck"
    return directory / "fullchain.pem", directory / "privkey.pem"


def certificate_expiry(path: Path) -> float:
    _, value = run("openssl", "x509", "-in", str(path), "-noout", "-enddate")
    return ssl.cert_time_to_seconds(value.strip().removeprefix("notAfter="))


def ensure_certificate(request: dict, previous: dict) -> tuple[Path, Path]:
    if not request.get("acme_accepted"):
        raise ValueError("Сначала подтвердите условия выпуска сертификата Hysteria2.")
    if not shutil.which("openssl"):
        if not shutil.which("apt-get"):
            raise ValueError("Для Hysteria2 требуется openssl и apt-get.")
        run("apt-get", "-o", "DPkg::Lock::Timeout=60", "update", timeout=180)
        run("apt-get", "-o", "DPkg::Lock::Timeout=60", "install", "-y", "openssl", timeout=180)
    cert, key = certificate_paths(request)
    if (cert.is_file() and key.is_file() and previous.get("host") == request["host"]
            and certificate_expiry(cert) > time.time() + 24 * 3600):
        return cert, key
    ensure_certbot(request)
    Path(request["acme_state"]).mkdir(parents=True, exist_ok=True, mode=0o700)
    firewall_rule(80, "tcp")
    args = certificate_command(request)
    if previous.get("host") and previous["host"] != request["host"]:
        args.append("--force-renewal")
    code, _ = run(*args, timeout=300, check=False)
    if code or not cert.is_file() or not key.is_file():
        raise ValueError("Не удалось выпустить сертификат Hysteria2. Проверьте публичный адрес, DNS и доступность 80/TCP.")
    if certificate_expiry(cert) < time.time() + 12 * 3600:
        raise ValueError("Полученный сертификат истекает слишком скоро.")
    return cert, key


def free_port(preferred: int, *, udp: bool = False, loopback: bool = False, ipv6: bool = False) -> int:
    candidates = list(dict.fromkeys((preferred, 8443, 18443))) if not loopback else [preferred, preferred + 10, preferred + 20]
    family = socket.AF_INET6 if ipv6 else socket.AF_INET
    host = "::1" if ipv6 and loopback else "::" if ipv6 else "127.0.0.1" if loopback else "0.0.0.0"
    for port in candidates:
        try:
            with socket.socket(family, socket.SOCK_DGRAM if udp else socket.SOCK_STREAM) as sock:
                sock.bind((host, port))
            return port
        except OSError:
            continue
    raise ValueError("Порты подключения заняты. Задайте свободный порт в конфигурации LaneDeck.")


def reality_parameters(binary: Path, target: str, previous: dict | None = None) -> dict:
    normalize_host(target)
    context = ssl.create_default_context()
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    context.set_alpn_protocols(["h2"])
    try:
        with (socket.create_connection((target, 443), timeout=10) as sock,
              context.wrap_socket(sock, server_hostname=target) as secured):
            if secured.selected_alpn_protocol() != "h2":
                raise ValueError("Сайт прикрытия REALITY должен поддерживать TLS 1.3 и HTTP/2.")
    except OSError:
        raise ValueError("Сайт прикрытия REALITY недоступен. Проверьте reality_target в конфигурации.") from None
    key_fields = ("private_key", "public_key", "short_id")
    if previous and all(previous.get(field) for field in key_fields):
        return {"target": target, **{field: previous[field] for field in key_fields}}
    _, output = run(str(binary), "x25519")
    fields = dict(line.split(": ", 1) for line in output.splitlines() if ": " in line)
    private = fields.get("PrivateKey")
    public = fields.get("Password (PublicKey)") or fields.get("Password") or fields.get("PublicKey")
    if not private or not public:
        raise ValueError("Xray не вернул ключи REALITY.")
    return {"target": target, "private_key": private, "public_key": public, "short_id": secrets.token_hex(8)}


def install_renewal(request_path: Path, request: dict) -> None:
    units = Path(request["unit_dir"])
    service = ("[Unit]\nDescription=LaneDeck Hysteria2 certificate renewal\nAfter=network-online.target\n"
               "[Service]\nType=oneshot\nUser=root\nWorkingDirectory=/opt/lanedeck/app\n"
               f"ExecStart={_unit_argument(Path(request['python']))} -m lanedeck.provision --renew "
               f"--request {_unit_argument(request_path)}\nTimeoutStartSec=600\nUMask=0077\n")
    timer = ("[Unit]\nDescription=LaneDeck Hysteria2 certificate renewal\n[Timer]\nOnActiveSec=10min\n"
             "OnUnitActiveSec=6h\nRandomizedDelaySec=10min\nPersistent=true\n[Install]\nWantedBy=timers.target\n")
    _atomic_write(units / "lanedeck-cert-renew.service", service, 0o644)
    _atomic_write(units / "lanedeck-cert-renew.timer", timer, 0o644)
    run("systemctl", "daemon-reload")
    run("systemctl", "enable", "--now", "lanedeck-cert-renew.timer")


def prepare(request_path: Path, request: dict) -> None:
    protocol = request["protocol"]
    request["host"] = normalize_host(request["host"])
    directory = Path(request["direct_dir"])
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    meta_path = directory / f"{protocol}.meta.json"
    previous = json.loads(meta_path.read_text()) if meta_path.is_file() else {}
    binary = Path(request["binary"])
    ensure_xray(binary)
    ipv6 = ":" in request["host"]
    meta = {**previous, "host": request["host"], "listen": "::" if ipv6 else "0.0.0.0", "engine_version": XRAY_VERSION}
    meta["port"] = (previous.get("port") if previous.get("requested_port") == request["port"] else None) or free_port(
        request["port"], udp=protocol == "hysteria2", ipv6=ipv6)
    meta["requested_port"] = request["port"]
    meta["api_port"] = previous.get("api_port") or free_port(10085 if protocol == "vless" else 10086, loopback=True)
    if protocol == "vless":
        if not previous.get("private_key") or previous.get("target") != request["target"]:
            meta.update(reality_parameters(binary, request["target"], previous))
    elif protocol == "hysteria2":
        cert, key = ensure_certificate(request, previous)
        meta.update(certificate=str(cert), certificate_key=str(key), certificate_source=str(cert),
                    certificate_key_source=str(key), certificate_expiry=certificate_expiry(cert))
        install_renewal(request_path, request)
    else:
        raise ValueError("Неизвестный протокол.")
    firewall_rule(meta["port"], "tcp" if protocol == "vless" else "udp")
    _atomic_write(meta_path, json.dumps(meta), 0o600)


def renew(request: dict) -> None:
    cert, _ = certificate_paths(request)
    code, _ = run(*certificate_command(request, renew=True), timeout=300, check=False)
    if code:
        raise ValueError("Не удалось продлить сертификат Hysteria2; проверьте 80/TCP и журнал lanedeck-cert-renew.")
    config_path = Path(request["direct_dir"]) / "hysteria2.json"
    meta_path = Path(request["direct_dir"]) / "hysteria2.meta.json"
    if cert.is_file() and config_path.is_file() and meta_path.is_file():
        meta = json.loads(meta_path.read_text())
        meta["certificate_expiry"] = certificate_expiry(cert)
        config = json.loads(config_path.read_text())
        if not config.get("inbounds"):
            _atomic_write(meta_path, json.dumps(meta), 0o600)
            return
        _, key = certificate_paths(request)
        certificates = [{"certificate": cert.read_text().splitlines(), "key": key.read_text().splitlines()}]
        tls = config["inbounds"][0]["streamSettings"]["tlsSettings"]
        fingerprint = sha256(cert.read_bytes()).hexdigest()
        changed = tls.get("certificates") != certificates
        if changed:
            tls["certificates"] = certificates
            candidate = config_path.with_suffix(".renew.json")
            _atomic_write(candidate, json.dumps(config), 0o600)
            run(request["binary"], "run", "-test", "-config", str(candidate))
            os.replace(candidate, config_path)
        if changed or meta.get("applied_certificate_sha256") != fingerprint:
            code, _ = run("systemctl", "is-enabled", "--quiet", "lanedeck-hysteria2.service", check=False)
            if code == 0:
                record_before_restart(request, meta)
                run("systemctl", "restart", "lanedeck-hysteria2.service")
                run("systemctl", "is-active", "--quiet", "lanedeck-hysteria2.service")
            meta["applied_certificate_sha256"] = fingerprint
        _atomic_write(meta_path, json.dumps(meta), 0o600)


def record_before_restart(request: dict, meta: dict) -> None:
    if not request.get("db_path"):
        return
    try:
        _, instance = run("systemctl", "show", "lanedeck-hysteria2.service", "--property=InvocationID", "--value")
        _, output = run(request["binary"], "api", "statsquery", f"--server=127.0.0.1:{meta['api_port']}",
                        "-pattern", "user>>>", timeout=10)
        _, after = run("systemctl", "show", "lanedeck-hysteria2.service", "--property=InvocationID", "--value")
        if instance != after or not re.fullmatch(r"[a-f0-9]{32}", instance.strip()):
            return
        store = Store(Path(request["db_path"]))
        try:
            store.record_direct_stats("hysteria2", instance.strip(), parse_counters(output))
        finally:
            store.close()
    except (OSError, ValueError, KeyError, sqlite3.Error):
        # Certificate renewal must continue if the last statistics poll is unavailable.
        pass


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--request", type=Path)
    parser.add_argument("--renew", action="store_true")
    parser.add_argument("--cleanup-firewall", action="store_true")
    args = parser.parse_args()
    try:
        if os.geteuid() != 0:
            raise ValueError("Подготовка сервера требует root.")
        if args.cleanup_firewall:
            cleanup_firewall()
            return
        if args.request is None:
            raise ValueError("Не указан файл настроек подготовки.")
        request = json.loads(args.request.read_text())
        if request["protocol"] not in ("vless", "hysteria2"):
            raise ValueError("Неизвестный протокол.")
        Path("/run/lanedeck").mkdir(exist_ok=True, mode=0o700)
        # Shared with install/uninstall; never race an upgrade or credential rotation.
        with Path("/run/lanedeck/install.lock").open("w") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError("Идёт установка, удаление или продление. Подготовка будет повторена.") from None
            if args.renew:
                renew(request)
                (args.request.parent / "certificate.error").unlink(missing_ok=True)
            else:
                prepare(args.request.resolve(), request)
    except ValueError as error:
        if args.renew and args.request:
            _atomic_write(args.request.parent / "certificate.error", str(error), 0o600)
        sys.exit(f"LaneDeck: {error}")
    except (OSError, KeyError, zipfile.BadZipFile, subprocess.SubprocessError):
        if args.renew and args.request and args.request.parent.is_dir():
            try:
                _atomic_write(args.request.parent / "certificate.error", "Ошибка автоматического продления Hysteria2.", 0o600)
            except OSError:
                pass
        sys.exit("LaneDeck: Ошибка подготовки. Проверьте сеть, свободное место и доступность системных команд.")


if __name__ == "__main__":
    main()
