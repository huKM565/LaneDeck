import os
import subprocess
import tempfile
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

    def run_uninstall(self, *args):
        result = subprocess.run(
            ["bash", str(PROJECT / "uninstall.sh"), *args],
            env=self.environment, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20,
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
            ["disable --now lanedeck.service", "disable --now olcrtc-bondmux.service",
             "disable --now olcrtc-xray.service", "disable --now olcrtc-room-vkcalls-ab.service"],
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
