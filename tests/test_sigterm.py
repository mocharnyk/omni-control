import os
import signal
import subprocess
import sys
import textwrap
import time

import pytest

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals only")

SCRIPT = textwrap.dedent(
    """
    import asyncio, sys
    from lib.cli import run_app

    async def main():
        print("ready", flush=True)
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            await asyncio.sleep(0.2)  # cleanup must be able to await
            print("cleanup", flush=True)
            return

    run_app(main())
    print("exited", flush=True)
    """
)


def _spawn() -> subprocess.Popen:
    env = {**os.environ, "DF_TELEMETRY": "0"}
    proc = subprocess.Popen(
        [sys.executable, "-c", SCRIPT],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
        cwd=os.path.dirname(os.path.dirname(__file__)),
    )
    assert proc.stdout is not None
    assert proc.stdout.readline().strip() == "ready"
    return proc


def test_sigterm_runs_cleanup_like_sigint():
    proc = _spawn()
    proc.send_signal(signal.SIGTERM)
    out, _ = proc.communicate(timeout=10)
    assert "cleanup" in out
    assert "exited" in out
    assert proc.returncode == 0


def test_second_sigterm_terminates_immediately():
    SLOW = SCRIPT.replace("await asyncio.sleep(0.2)", "await asyncio.sleep(30)")
    env = {**os.environ, "DF_TELEMETRY": "0"}
    proc = subprocess.Popen(
        [sys.executable, "-c", SLOW],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
        cwd=os.path.dirname(os.path.dirname(__file__)),
    )
    assert proc.stdout is not None
    assert proc.stdout.readline().strip() == "ready"
    proc.send_signal(signal.SIGTERM)
    time.sleep(0.5)
    proc.send_signal(signal.SIGTERM)
    proc.communicate(timeout=10)
    assert proc.returncode == -signal.SIGTERM
