import os
import pty
import select
import signal
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(os.name == "posix", "systemd installer helper")
class UninstallTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.root = self.directory / "root"
        self.units = self.root / "etc/systemd/system"
        self.tools = self.directory / "tools"
        self.commands = self.directory / "commands"
        for path in (
            self.units,
            self.root / "usr/lib/systemd/system",
            self.root / "run/systemd/system",
            self.root / "usr/local/bin",
            self.tools,
        ):
            path.mkdir(parents=True)
        stub = self.tools / "systemctl"
        stub.write_text(
            '#!/bin/sh\nprintf "%s\\n" "$*" >> "$UNINSTALL_COMMANDS"\n'
        )
        stub.chmod(0o755)
        self.environment = {
            **os.environ,
            "PATH": f"{self.tools}:{os.environ['PATH']}",
            "LANEDECK_UNINSTALL_ROOT": str(self.root),
            "UNINSTALL_COMMANDS": str(self.commands),
        }

    def installed(self):
        for unit, body in (
            ("lanedeck.service", "ExecStart=/opt/lanedeck/venv/bin/python -m lanedeck"),
            ("olcrtc-bondmux.service", "ExecStart=/usr/local/bin/olcrtc -bondmux-server %d/bondmux.yaml"),
            ("olcrtc-xray.service", "ExecStart=/usr/local/bin/xray run -config %d/xray.json"),
            ("olcrtc-room-vkcalls-ab.service", "ExecStart=/usr/local/bin/olcrtc /etc/olcrtc/rooms/vkcalls-ab.yaml"),
        ):
            (self.units / unit).write_text(f"[Service]\n{body}\n")
        for directory in ("opt/lanedeck", "etc/lanedeck", "var/lib/lanedeck", "etc/olcrtc/rooms"):
            (self.root / directory).mkdir(parents=True)
        (self.root / "etc/olcrtc/bondmux.yaml").write_text("listen: 127.0.0.1:10000\n")
        (self.root / "etc/olcrtc/xray.json").write_text("{}\n")
        for name in ("olcrtc", "xray"):
            (self.root / "usr/local/bin" / name).write_text(f"#!/bin/sh\necho {name}\n")

    def run_uninstall(self, *args, timeout=20):
        result = subprocess.run(
            ["bash", str(PROJECT / "uninstall.sh"), *args],
            env=self.environment, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def test_removes_only_lanedeck_and_keeps_foreign_binary(self):
        self.installed()
        foreign = self.units / "olcrtc-vkcalls.service"
        foreign.write_text("ExecStart=/usr/local/bin/olcrtc /etc/olcrtc/vkcalls.yaml\n")
        (self.root / "etc/olcrtc/vkcalls.yaml").write_text("room: foreign\n")
        self.run_uninstall("--yes")
        for unit in ("lanedeck.service", "olcrtc-bondmux.service", "olcrtc-xray.service", "olcrtc-room-vkcalls-ab.service"):
            self.assertFalse((self.units / unit).exists())
        self.assertTrue(foreign.is_file())
        self.assertTrue((self.root / "etc/olcrtc/vkcalls.yaml").is_file())
        self.assertTrue((self.root / "usr/local/bin/olcrtc").is_file())
        self.assertFalse((self.root / "etc/olcrtc/bondmux.yaml").exists())
        self.assertFalse((self.root / "etc/olcrtc/xray.json").exists())
        self.assertFalse((self.root / "usr/local/bin/xray").is_file())
        self.assertTrue((self.root / "etc/olcrtc").is_dir())
        for directory in ("opt/lanedeck", "etc/lanedeck", "var/lib/lanedeck", "etc/olcrtc/rooms"):
            self.assertFalse((self.root / directory).exists())
        commands = self.commands.read_text().splitlines()
        self.assertEqual(
            [line for line in commands if line.startswith("disable")],
            ["disable lanedeck.service", "disable olcrtc-bondmux.service",
             "disable olcrtc-xray.service", "disable olcrtc-room-vkcalls-ab.service"],
        )
        self.assertIn("daemon-reload", commands)

    def test_removes_bonding_config_and_empty_engine_dir(self):
        self.installed()
        self.run_uninstall("--yes")
        self.assertFalse((self.root / "usr/local/bin/olcrtc").exists())
        self.assertFalse((self.root / "usr/local/bin/xray").exists())
        self.assertFalse((self.root / "etc/olcrtc").exists())

    def test_missing_install_exits_cleanly(self):
        result = self.run_uninstall("--yes")
        self.assertIn("не установлен", result.stdout)
        self.assertFalse(self.commands.exists())

    def test_public_services_and_certificate_timer_are_removed(self):
        self.installed()
        names = ("lanedeck-vless.service", "lanedeck-hysteria2.service",
                 "lanedeck-cert-renew.timer", "lanedeck-cert-renew.service")
        for name in names:
            (self.units / name).write_text("[Service]\nExecStart=/opt/lanedeck/engines/xray\n")
        (self.units / "foreign-cert-renew.service").write_text("[Service]\nExecStart=/usr/bin/certbot renew\n")
        (self.root / "etc/foreign-cert").mkdir()
        (self.root / "etc/foreign-cert/key").write_text("foreign")
        self.run_uninstall("--yes")
        for name in names:
            self.assertFalse((self.units / name).exists())
        self.assertTrue((self.units / "foreign-cert-renew.service").exists())
        self.assertTrue((self.root / "etc/foreign-cert/key").exists())

    def test_stuck_service_is_stopped_with_a_deadline_and_progress(self):
        self.installed()
        released = self.directory / "released"
        self.environment["UNINSTALL_RELEASED"] = str(released)
        self.environment["LANEDECK_UNINSTALL_STOP_TIMEOUT"] = "1"
        (self.tools / "systemctl").write_text(
            '#!/bin/sh\n'
            'printf "%s\\n" "$*" >> "$UNINSTALL_COMMANDS"\n'
            'if [ "$1" = kill ]; then touch "$UNINSTALL_RELEASED"; fi\n'
            'if [ "$1" = stop ] || { [ "$1" = disable ] && [ "$2" = --now ]; }; then\n'
            '  if [ ! -f "$UNINSTALL_RELEASED" ]; then sleep 30; fi\n'
            'fi\n'
        )
        try:
            result = self.run_uninstall("--yes", timeout=5)
        except subprocess.TimeoutExpired:
            self.fail("Удаление зависло при остановке службы без ограничения ожидания.")
        self.assertIn("Останавливаю lanedeck.service", result.stdout)
        self.assertIn("принудительно", result.stdout)
        self.assertTrue(released.exists())
        self.assertFalse((self.root / "opt/lanedeck").exists())

    def test_failed_service_stop_keeps_configuration_and_reports_error(self):
        self.installed()
        (self.tools / "systemctl").write_text(
            '#!/bin/sh\n'
            'case "$1" in stop|kill) exit 1 ;; esac\n'
        )
        result = subprocess.run(
            ["bash", str(PROJECT / "uninstall.sh"), "--yes"], env=self.environment,
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5, check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("не удалось остановить", result.stderr.lower())
        self.assertTrue((self.root / "etc/lanedeck").exists())
        self.assertTrue((self.units / "lanedeck.service").exists())

    def test_foreign_binary_is_kept_with_many_matching_units(self):
        self.installed()
        (self.units / "foreign-olcrtc.service").write_text(
            "ExecStart=/usr/local/bin/olcrtc /etc/foreign/config.yaml\n" * 20_000
        )
        self.run_uninstall("--yes")
        self.assertTrue((self.root / "usr/local/bin/olcrtc").is_file())

    def test_piped_script_continues_after_interactive_confirmation(self):
        self.installed()
        child, terminal = pty.fork()
        if child == 0:
            os.execvpe("bash", ["bash", "-c", 'cat "$1" | bash', "uninstall-test", str(PROJECT / "uninstall.sh")], self.environment)
        output = bytearray()
        status = None
        confirmed = False
        try:
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                ready, _, _ = select.select([terminal], [], [], 0.05)
                if ready:
                    try:
                        output.extend(os.read(terminal, 65536))
                    except OSError:
                        pass
                if not confirmed and "Продолжить?".encode() in output:
                    os.write(terminal, b"y\n")
                    confirmed = True
                finished, state = os.waitpid(child, os.WNOHANG)
                if finished:
                    status = state
                    break
        finally:
            if status is None:
                os.kill(child, signal.SIGKILL)
                os.waitpid(child, 0)
            os.close(terminal)
        self.assertTrue(confirmed, output.decode(errors="replace"))
        self.assertIsNotNone(status, "После подтверждения выполнение скрипта остановилось.")
        self.assertEqual(os.waitstatus_to_exitcode(status), 0, output.decode(errors="replace"))
        self.assertFalse((self.root / "opt/lanedeck").exists())
