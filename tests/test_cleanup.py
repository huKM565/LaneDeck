import json
import os
import sys

from lanedeck.cleanup import cleanup_firewall


def test_retired_firewall_cleanup_preserves_foreign_rules_and_is_repeatable(tmp_path, monkeypatch):
    state = tmp_path / "rules.json"
    state.write_text(json.dumps({"443/tcp": "Foreign web server", "8443/tcp": "lanedeck-direct-8443-tcp",
                                 "443/udp": "lanedeck-direct-443-udp", "80/tcp": "lanedeck-direct-80-tcp"}))
    fake = tmp_path / "ufw"
    fake.write_text(f"#!{sys.executable}\n" + '''import json, os, shlex, sys
from pathlib import Path
path = Path(os.environ["TEST_UFW_STATE"])
rules = json.loads(path.read_text())
args = sys.argv[1:]
if args == ["show", "added"]:
    for port, label in rules.items(): print(shlex.join(["ufw", "allow", port, "comment", label]))
elif args[:3] == ["--force", "delete", "allow"]:
    rules.pop(args[3], None)
else:
    sys.exit(1)
path.write_text(json.dumps(rules))
''')
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    monkeypatch.setenv("TEST_UFW_STATE", str(state))
    cleanup_firewall()
    cleanup_firewall()
    assert json.loads(state.read_text()) == {"443/tcp": "Foreign web server"}
