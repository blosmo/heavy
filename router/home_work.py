"""The agent home's caller-side copy scope."""
import os
from pathlib import Path
import subprocess
import sys
import time

AGENT_SLICE = "user-1001.slice"


def caller_in_agent_slice():
    try:
        groups = Path("/proc/self/cgroup").read_text().splitlines()
    except OSError:
        return False
    return any(AGENT_SLICE in group.split(":", 2)[-1].split("/") for group in groups)


def copy_scope_argv(argv):
    """Preserve the command's credentials, cwd, stdio and environment."""
    return [sys.executable, str(Path(__file__).resolve()), *argv]


ROOT_HELPER = "/usr/local/libexec/heavy/root-helper"


def exec_in_copy_scope(argv):
    """Try to enter the CI scope, then run the copy even if scope setup fails."""
    pid = os.getpid()
    unit = "cr-copyin-%d.scope" % pid
    try:
        subprocess.run(["sudo", "-n", ROOT_HELPER, "copy-scope", str(pid)],
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=7, check=True)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            group = Path("/proc/self/cgroup").read_text().strip()
            if group.endswith(".slice/" + unit):
                break
            time.sleep(0.05)
    except (OSError, subprocess.SubprocessError):
        pass
    os.execvp(argv[0], argv)


if __name__ == "__main__":
    raise SystemExit(exec_in_copy_scope(sys.argv[1:]))
