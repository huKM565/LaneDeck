"""Local, real-engine authentication tests; no public server or CA is contacted."""

import json
import os
import shutil
import socket
import ssl
import subprocess
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from lanedeck.direct import server_config
from lanedeck.models import DirectAccess
from lanedeck.provision import run


def free_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


@contextmanager
def engine(binary, config, path, ready_port):
    path.write_text(json.dumps(config))
    with path.with_suffix(".log").open("w+") as logs:
        args = [str(binary), "run", "-config" if binary.name == "xray" else "-c", str(path)]
        process = subprocess.Popen(args, stdout=logs, stderr=logs)
        try:
            for _ in range(100):
                try:
                    with socket.create_connection(("127.0.0.1", ready_port), timeout=0.1):
                        break
                except OSError:
                    if process.poll() is not None:
                        logs.seek(0)
                        pytest.fail(logs.read())
                    time.sleep(0.05)
            else:
                pytest.fail("Engine did not listen on its local port")
            yield
        finally:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)


class Page(BaseHTTPRequestHandler):
    def do_GET(self):
        content = b"lanedeck-through-authenticated-tunnel"
        self.send_response(200)
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def log_message(self, *args):
        pass


@contextmanager
def page_server(cert=None, key=None):
    server = ThreadingHTTPServer(("127.0.0.1", 0), Page)
    if cert:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_3
        context.set_alpn_protocols(["h2"])
        context.load_cert_chain(cert, key)
        server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def receive(sock, count):
    result = b""
    while len(result) < count:
        block = sock.recv(count - len(result))
        if not block:
            raise OSError("Proxy closed the connection")
        result += block
    return result


def fetch(proxy_port):
    with socket.create_connection(("127.0.0.1", proxy_port), timeout=8) as sock:
        sock.sendall(b"\x05\x01\x00")
        assert receive(sock, 2) == b"\x05\x00"
        # The public test destination must go through the outbound, not a direct-loopback exception.
        sock.sendall(b"\x05\x01\x00\x01" + socket.inet_aton("203.0.113.10") + b"\x00\x50")
        reply = receive(sock, 4)
        if reply[1] != 0:
            return b""
        length = 4 if reply[3] == 1 else 16 if reply[3] == 4 else receive(sock, 1)[0]
        receive(sock, length + 2)
        sock.sendall(b"GET / HTTP/1.1\r\nHost: e2e.test\r\nConnection: close\r\n\r\n")
        body = b""
        while block := sock.recv(8192):
            body += block
        return body


@pytest.mark.parametrize("protocol", ["vless", "hysteria2"])
def test_personal_credentials_work_and_revoked_credentials_cannot_reconnect(tmp_path, protocol):
    try:
        free_port()
    except PermissionError:
        pytest.skip("Local network sockets are forbidden by this execution environment")
    xray_path = os.environ.get("LANEDECK_XRAY_BIN") or shutil.which("xray")
    singbox_path = os.environ.get("LANEDECK_SINGBOX_BIN") or shutil.which("sing-box")
    if not xray_path or not singbox_path:
        pytest.skip("Set LANEDECK_XRAY_BIN and LANEDECK_SINGBOX_BIN for real-engine tests")
    xray, singbox = Path(xray_path), Path(singbox_path)
    assert xray.is_file() and singbox.is_file()
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:3072", "-keyout", str(key),
                    "-out", str(cert), "-days", "1", "-nodes", "-subj", "/CN=reality.e2e.test",
                    "-addext", "subjectAltName=IP:127.0.0.1,DNS:reality.e2e.test,DNS:padding-one.e2e.test,DNS:padding-two.e2e.test"],
                   check=True, capture_output=True, timeout=30)
    _, output = run(str(xray), "x25519")
    fields = dict(line.split(": ", 1) for line in output.splitlines() if ": " in line)
    server_port, api_port = free_port(), free_port()
    first = DirectAccess(1, protocol, "11111111-1111-4111-8111-111111111111")
    second = DirectAccess(2, protocol, "22222222-2222-4222-8222-222222222222")
    info = {"host": "127.0.0.1", "listen": "127.0.0.1", "port": server_port, "api_port": api_port,
            "target": "reality.e2e.test", "private_key": fields["PrivateKey"], "short_id": "0123456789abcdef",
            "certificate": str(cert), "certificate_key": str(key)}
    with page_server() as page_port, page_server(cert, key) as target_port:
        config = server_config(protocol, [first, second], info)
        if protocol == "vless":
            config["inbounds"][0]["streamSettings"]["realitySettings"]["target"] = f"127.0.0.1:{target_port}"
        config["outbounds"][0]["settings"] = {"redirect": f"127.0.0.1:{page_port}",
                                              "finalRules": [{"action": "allow", "ip": ["127.0.0.0/8"]}]}
        socks_port = free_port()
        outbound = {"type": protocol, "tag": "out", "server": "127.0.0.1", "server_port": server_port}
        if protocol == "vless":
            outbound.update(uuid=first.credential, flow="xtls-rprx-vision", tls={"enabled": True,
                "server_name": "reality.e2e.test", "utls": {"enabled": True, "fingerprint": "chrome"},
                "reality": {"enabled": True, "public_key": fields.get("Password (PublicKey)") or fields.get("Password") or fields["PublicKey"],
                            "short_id": info["short_id"]}})
        else:
            outbound.update(password=first.credential, tls={"enabled": True, "server_name": "127.0.0.1",
                                                           "certificate": cert.read_text().splitlines()})
        client = {"log": {"level": "warn"}, "inbounds": [{"type": "socks", "listen": "127.0.0.1", "listen_port": socks_port}],
                  "outbounds": [outbound]}
        with (engine(xray, config, tmp_path / "server.json", api_port),
              engine(singbox, client, tmp_path / "client.json", socks_port)):
            assert b"lanedeck-through-authenticated-tunnel" in fetch(socks_port)
        config["inbounds"][0]["settings"] = server_config(protocol, [second], info)["inbounds"][0]["settings"]
        with (engine(xray, config, tmp_path / "server-revoked.json", api_port),
              engine(singbox, client, tmp_path / "client-revoked.json", socks_port)):
            try:
                body = fetch(socks_port)
            except OSError:
                body = b""
            assert b"lanedeck-through-authenticated-tunnel" not in body
