"""Remove firewall rules left by retired LaneDeck public services."""

import os
import re
import shlex
import shutil
import subprocess


def run(*args: str, check: bool = True) -> tuple[int, str]:
    result = subprocess.run(args, capture_output=True, text=True, timeout=60, check=False,
                            env={**os.environ, "LC_ALL": "C"})
    if check and result.returncode:
        raise ValueError("Не удалось удалить старые правила firewall LaneDeck.")
    return result.returncode, result.stdout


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


if __name__ == "__main__":
    if os.geteuid() != 0:
        raise SystemExit("Очистка требует root.")
    cleanup_firewall()
