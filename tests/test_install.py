import hashlib
import json
import os
import platform
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
TOKEN = "123456789:example_token"


@unittest.skipUnless(platform.system() == "Linux", "Linux installer")
class InstallerTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.source = self.directory / "source"
        self.root = self.directory / "root"
        self.tools = self.directory / "tools"
        self.commands = self.directory / "commands"
        self.telegram = self.directory / "telegram"
        self.config = self.root / "etc/lanedeck/config.toml"
        self.database = self.root / "var/lib/lanedeck/bot.db"
        self.source.mkdir()
        self.tools.mkdir()
        (self.root / "etc").mkdir(parents=True)
        (self.root / "proc").mkdir()
        (self.root / "opt").mkdir()
        (self.root / "run/systemd/system").mkdir(parents=True)
        (self.root / "etc/ssl/certs").mkdir(parents=True)
        (self.root / "etc/ssl/certs/ca-certificates.crt").write_text("fixture\n")
        (self.root / "etc/os-release").write_text("ID=debian\n")
        (self.root / "proc/meminfo").write_text("MemAvailable: 2097152 kB\n")
        installer = PROJECT / "install.sh"
        self.assertTrue(installer.is_file(), "missing Lanedeck installer")
        script = installer.read_text()
        self.assertIn("root=\n", script)
        shutil.copytree(PROJECT / "deploy", self.source / "deploy")
        (self.source / "install.sh").write_text(script.replace("root=\n", f"root='{self.root}'\n", 1))
        shutil.copyfile(PROJECT / "requirements.txt", self.source / "requirements.txt")
        (self.source / "lanedeck").mkdir()
        (self.source / "lanedeck/__main__.py").write_text("print('release one')\n")
        self.engine = self.directory / "engine"
        shutil.copyfile(shutil.which("echo"), self.engine)
        self.engine.chmod(0o755)
        architecture = {"x86_64": "amd64", "aarch64": "arm64"}.get(platform.machine())
        if architecture is None:
            self.skipTest("Linux fixture is neither amd64 nor arm64")
        self.write_stub("id", 'test "$*" = "-u" && echo 0')
        self.write_stub("getent", 'test "$2" = olcrtc')
        self.write_stub(
            "install",
            f'if [ "$1 $2 $3 $4 $5" = "-d -m 0750 -g olcrtc" ]; then exec "{shutil.which("install")}" -d -m 0750 "$6"; fi\n'
            f'exec "{shutil.which("install")}" "$@"',
        )
        self.write_stub("df", "printf 'Filesystem 1024-blocks Used Available Capacity Mounted on\\n/dev/test 3000000 1000000 2000000 34%% /\\n'")
        self.write_stub("dpkg", f'echo {architecture}')
        self.write_stub("systemctl", 'printf "%s\\n" "$*" >> "$INSTALL_COMMANDS"')
        self.write_stub("curl", 'test "$1" = "--proto" || exit 1\nwhile [ "$1" != --output ]; do shift; done\ncp "$INSTALL_ENGINE" "$2"')
        self.write_stub("apt-get", 'echo "unexpected apt-get invocation" >&2\nexit 1')
        self.write_stub(
            "timeout",
            'if [ "$1" = --kill-after=2s ]; then shift 2; exec "$@"; fi\n'
            'case "${2##*/}" in\n'
            'olcrtc) test "$3" = -version && echo "olcrtc test" ;;\n'
            'xray) case "$3" in version) echo "Xray test" ;; run) test "$4" = -test && test "$5" = -config && test -s "$6" ;; *) exit 1 ;; esac ;;\n'
            '*) exit 1 ;;\nesac',
        )
        self.write_stub(
            "python3",
            'if [ "$1" = -m ] && [ "$2" = venv ]; then\n'
            '    mkdir -p "$3/bin"\n'
            '    printf "#!/bin/sh\\nexit 0\\n" > "$3/bin/python"\n'
            '    chmod 755 "$3/bin/python"\n'
            '    exit 0\n'
            'fi\n'
            f'exec "{sys.executable}" "$@"',
        )
        (self.tools / "sitecustomize.py").write_text(
            "import io, json, os, urllib.request\n"
            "def open_telegram(request, **kwargs):\n"
            "    method = request.full_url.rsplit('/', 1)[-1]\n"
            "    with open(os.environ['INSTALL_TELEGRAM'], 'a') as log:\n"
            "        log.write(method + '\\n')\n"
            "    result = {'username': 'lanedeck_bot'} if method == 'getMe' else {}\n"
            "    return io.BytesIO(json.dumps({'ok': True, 'result': result}).encode())\n"
            "urllib.request.urlopen = open_telegram\n"
        )
        self.environment = {
            **os.environ,
            "PATH": f"{self.tools}:{os.environ['PATH']}",
            "PYTHONPATH": str(self.tools),
            "INSTALL_COMMANDS": str(self.commands),
            "INSTALL_TELEGRAM": str(self.telegram),
            "INSTALL_ENGINE": str(self.engine),
            "LANEDECK_INTERNAL_INSTALLER": "1",
        }

    def write_stub(self, name, content):
        command = self.tools / name
        command.write_text(f"#!/bin/sh\n{content}\n")
        command.chmod(0o755)

    def install(self, *args, success=True):
        result = subprocess.run(
            ["bash", str(self.source / "install.sh"), *args],
            env=self.environment,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        self.assertEqual(result.returncode == 0, success, result.stdout + result.stderr)
        self.assertNotIn(TOKEN, result.stdout + result.stderr)
        return result

    def fresh(self, *args):
        return self.install("--token", TOKEN, "--owner", "12345", "--olcrtc-bin", str(self.engine), *args)

    def test_bonding_uses_one_uuid_and_starts_only_the_bot(self):
        self.fresh("--xray-bin", str(self.engine), "--jitsi", "https://meet.example.com")
        config = tomllib.loads(self.config.read_text())
        self.assertEqual(config["jitsi"], ["https://meet.example.com"])
        self.assertEqual(config["owner_id"], 12345)
        self.assertEqual(self.config.stat().st_mode & 0o777, 0o600)
        bond = (self.root / "etc/olcrtc/bondmux.yaml").read_text()
        self.assertIn("listen: 127.0.0.1:10000\n", bond)
        self.assertIn("fallback: 127.0.0.1:10002\n", bond)
        self.assertIn(config["bond_uuid"], bond)
        xray = json.loads((self.root / "etc/olcrtc/xray.json").read_text())["inbounds"][0]
        self.assertEqual((xray["listen"], xray["port"]), ("127.0.0.1", 10002))
        self.assertEqual(xray["settings"]["clients"][0]["id"], config["bond_uuid"])
        self.assertTrue((self.root / "etc/systemd/system/olcrtc-bondmux.service").is_file())
        self.assertTrue((self.root / "etc/systemd/system/olcrtc-xray.service").is_file())
        self.assertEqual(self.commands.read_text().splitlines(), ["daemon-reload", "enable --now lanedeck.service", "is-active --quiet lanedeck.service"])
        self.assertEqual(self.telegram.read_text().splitlines(), ["getMe", "sendMessage"])

    def test_upgrade_retires_only_old_public_protocol_units(self):
        self.fresh("--no-bonding")
        units = self.root / "etc/systemd/system"
        retired = ("lanedeck-vless.service", "lanedeck-hysteria2.service",
                   "lanedeck-cert-renew.timer", "lanedeck-cert-renew.service")
        for unit in retired:
            (units / unit).write_text("[Service]\n")
        foreign = units / "other-xray.service"
        foreign.write_text("[Service]\n")
        self.commands.write_text("")
        self.install("--upgrade", "--olcrtc-bin", str(self.engine))
        commands = self.commands.read_text().splitlines()
        for unit in retired:
            self.assertIn(f"stop {unit}", commands)
            self.assertIn(f"disable {unit}", commands)
            self.assertFalse((units / unit).exists())
        self.assertTrue(foreign.exists())
        self.assertFalse(any("other-xray" in command or "olcrtc-xray" in command for command in commands))

    def test_failed_public_service_stop_aborts_upgrade_and_keeps_its_configuration(self):
        self.fresh("--no-bonding")
        unit = self.root / "etc/systemd/system/lanedeck-vless.service"
        unit.write_text("[Service]\n")
        config = self.root / "etc/lanedeck/direct/vless.json"
        config.parent.mkdir()
        config.write_text('{"old":"configuration"}')
        self.write_stub("systemctl", 'printf "%s\\n" "$*" >> "$INSTALL_COMMANDS"\n'
                        'test "$*" != "stop lanedeck-vless.service"')
        self.commands.write_text("")
        self.install("--upgrade", "--olcrtc-bin", str(self.engine), success=False)
        self.assertTrue(unit.exists())
        self.assertEqual(config.read_text(), '{"old":"configuration"}')
        self.assertNotIn("restart lanedeck.service", self.commands.read_text())

    def test_existing_bonding_files_reuse_their_uuid(self):
        bond_dir = self.root / "etc/olcrtc"
        bond_dir.mkdir(parents=True)
        uuid = "11111111-2222-3333-4444-555555555555"
        (bond_dir / "bondmux.yaml").write_text(f"uuid: {uuid}\n")
        (bond_dir / "xray.json").write_text(f'{{"client": "{uuid}"}}\n')
        self.assertIn(f"переиспользую UUID бондинга {uuid}", self.fresh("--xray-bin", str(self.engine)).stderr)
        config = tomllib.loads(self.config.read_text())
        self.assertEqual(config["bond_uuid"], uuid)
        self.assertIn(uuid, (bond_dir / "bondmux.yaml").read_text())
        self.assertEqual(json.loads((bond_dir / "xray.json").read_text()), {"client": uuid})

    def test_conflicting_existing_bonding_files_abort_install(self):
        bond_dir = self.root / "etc/olcrtc"
        bond_dir.mkdir(parents=True)
        (bond_dir / "bondmux.yaml").write_text("uuid: 11111111-2222-3333-4444-555555555555\n")
        (bond_dir / "xray.json").write_text('{"client": "22222222-2222-3333-4444-555555555555"}\n')
        result = self.install(
            "--token", TOKEN, "--owner", "12345", "--olcrtc-bin", str(self.engine),
            "--xray-bin", str(self.engine), success=False,
        )
        self.assertIn("разные UUID", result.stderr)

    def test_upgrade_preserves_config_and_sqlite_and_restarts_only_the_bot(self):
        self.fresh("--no-bonding")
        config = self.config.read_bytes()
        with sqlite3.connect(self.database) as db:
            db.execute("CREATE TABLE data (value TEXT)")
            db.execute("INSERT INTO data VALUES ('kept')")
        previous = self.database.read_bytes()
        self.assertFalse((self.root / "etc/olcrtc/xray.json").exists())
        self.assertEqual(tomllib.loads(config.decode())["jitsi"], ["https://meet.mamba.group", "https://meet.ffmuc.net"])
        (self.source / "lanedeck/__main__.py").write_text("print('release two')\n")
        self.commands.unlink()
        self.install("--upgrade")
        self.assertEqual(self.config.read_bytes(), config)
        self.assertEqual(self.database.read_bytes(), previous)
        self.assertEqual((self.root / "opt/lanedeck/app/lanedeck/__main__.py").read_text(), "print('release two')\n")
        self.assertEqual(self.commands.read_text().splitlines(), ["daemon-reload", "enable lanedeck.service", "restart lanedeck.service", "is-active --quiet lanedeck.service"])
        self.assertEqual(self.telegram.read_text().splitlines(), ["getMe", "sendMessage", "getMe"])

    def test_download_rejects_wrong_checksum_before_service_changes(self):
        url = "https://example.com/olcrtc-linux-amd64"
        self.install(
            "--olcrtc-url", url, "--olcrtc-sha256", "0" * 64,
            "--token", TOKEN, "--owner", "12345", "--no-bonding", success=False,
        )
        self.assertFalse(self.config.exists())
        self.assertFalse(self.commands.exists())
        self.assertFalse((self.root / "usr/local/bin/olcrtc").exists())
        self.install(
            "--olcrtc-url", url, "--olcrtc-sha256", hashlib.sha256(self.engine.read_bytes()).hexdigest(),
            "--token", TOKEN, "--owner", "12345", "--no-bonding",
        )
        self.assertEqual((self.root / "usr/local/bin/olcrtc").read_bytes(), self.engine.read_bytes())

    def test_fresh_install_reuses_uuid_of_single_existing_bonding_file(self):
        existing_bonding = self.root / "etc/olcrtc/bondmux.yaml"
        existing_bonding.parent.mkdir()
        contents = 'uuids: ["00000000-0000-4000-8000-000000000000"]\n'
        existing_bonding.write_text(contents)
        self.fresh("--xray-bin", str(self.engine))
        config = tomllib.loads(self.config.read_text())
        self.assertEqual(config["bond_uuid"], "00000000-0000-4000-8000-000000000000")
        self.assertEqual(existing_bonding.read_text(), contents)
        xray = json.loads((self.root / "etc/olcrtc/xray.json").read_text())["inbounds"][0]
        self.assertEqual(xray["settings"]["clients"][0]["id"], config["bond_uuid"])

    def test_fresh_install_keeps_the_existing_bonding_uuid_when_requested(self):
        existing_bonding = self.root / "etc/olcrtc/bondmux.yaml"
        existing_bonding.parent.mkdir()
        bond_uuid = "22222222-2222-4222-8222-222222222222"
        contents = f'listen: 127.0.0.1:10000\nuuids:\n  - "{bond_uuid}"\n'
        existing_bonding.write_text(contents)
        self.install(
            "--token", TOKEN, "--owner", "12345", "--olcrtc-bin", str(self.engine),
            "--xray-bin", str(self.engine), "--bond-uuid", bond_uuid.upper(),
        )
        self.assertEqual(existing_bonding.read_text(), contents)
        config = tomllib.loads(self.config.read_text())
        self.assertEqual(config["bond_uuid"], bond_uuid)
        xray = json.loads((self.root / "etc/olcrtc/xray.json").read_text())["inbounds"][0]
        self.assertEqual(xray["settings"]["clients"][0]["id"], bond_uuid)

    @unittest.skipUnless(shutil.which("unzip"), "unzip")
    def test_download_unpacks_zip_archives_into_binaries(self):
        import zipfile

        archive = self.directory / "artifacts.zip"
        with zipfile.ZipFile(archive, "w") as bundle:
            bundle.write(self.engine, "olcrtc")
            bundle.write(self.engine, "xray")
        self.environment["INSTALL_ENGINE"] = str(archive)
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        self.install(
            "--token", TOKEN, "--owner", "12345",
            "--olcrtc-url", "https://example.com/olcrtc.zip", "--olcrtc-sha256", digest,
            "--xray-url", "https://example.com/xray.zip", "--xray-sha256", digest,
        )
        for name in ("olcrtc", "xray"):
            self.assertEqual((self.root / "usr/local/bin" / name).read_bytes(), self.engine.read_bytes())

    def test_credentials_may_come_from_environment(self):
        self.environment["LANEDECK_INSTALL_TOKEN"] = TOKEN
        self.environment["LANEDECK_INSTALL_OWNER"] = "12345"
        self.install("--olcrtc-bin", str(self.engine), "--no-bonding")
        self.assertEqual(tomllib.loads(self.config.read_text())["owner_id"], 12345)
