# Stand-in for `python -m apps.omni -c <cfg> trade` in process-manager tests.
# Emits engine-formatted log lines and mimics the engine's SIGINT cleanup path.
# Mode comes from FAKE_WORKER_MODE: run | crash | exit0 | hang | leak
import os
import signal
import sys
import time
import tomllib


def log(icon: str, msg: str, ctx: str = "") -> None:
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    pre = f"{ctx} › " if ctx else ""
    print(f"{ts} | {icon} | {pre}{msg}", flush=True)


def main() -> None:
    cfg_path = sys.argv[-1]
    with open(cfg_path, "rb") as fp:
        cfg = tomllib.load(fp)
    names = [a["name"] for a in cfg.get("accounts", [])]
    mode = os.environ.get("FAKE_WORKER_MODE", "run")
    marker = os.environ.get("FAKE_WORKER_MARKER")
    if marker:
        with open(marker, "a") as fp:
            fp.write(f"start {os.getpid()} {','.join(names)}\n")

    log("i", f"Starting group with accounts: {', '.join(names)}")
    if mode == "leak":
        log("x", "API error: 0x" + "ab" * 32 + " http://user:secretpw@1.2.3.4:8080", names[0])
    if mode == "crash":
        print("Traceback (most recent call last):", flush=True)
        print("RuntimeError: boom from fake worker", flush=True)
        sys.exit(3)
    if mode == "exit0":
        log("x", "Too many consecutive failures, stopping")
        sys.exit(0)
    if mode == "hang":
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        if hasattr(signal, "SIGTERM"):
            signal.signal(signal.SIGTERM, signal.SIG_IGN)

    # "update after the cycle": SIGUSR1 = finish the trade (FAKE_DRAIN_SEC) and exit, SIGUSR2 = cancel
    drain = {"at": None}
    drain_sec = float(os.environ.get("FAKE_DRAIN_SEC", "0.3"))
    if hasattr(signal, "SIGUSR1"):

        def on_usr1(*_):
            log("i", "Update requested: finishing the current trade, no new trades")
            drain["at"] = time.time() + drain_sec

        def on_usr2(*_):
            log("i", "Update cancelled: trading continues")
            drain["at"] = None

        signal.signal(getattr(signal, "SIGUSR1"), on_usr1)
        signal.signal(getattr(signal, "SIGUSR2"), on_usr2)

    try:
        log("i", "Market bid 0.01 XAUS filled", names[0] if names else "")
        while True:
            time.sleep(0.1)
            if drain["at"] is not None and time.time() >= drain["at"]:
                log("i", "Update: no open trades, exiting to restart with the update")
                if marker:
                    with open(marker, "a") as fp:
                        fp.write(f"drained {os.getpid()}\n")
                sys.exit(0)
    except KeyboardInterrupt:
        log("i", "Stop requested, closing all positions; press Ctrl-C again only to force exit")
        time.sleep(0.3)
        log("i", "Shutdown cleanup complete")
        if marker:
            with open(marker, "a") as fp:
                fp.write(f"cleanup {os.getpid()}\n")
        sys.exit(0)


if __name__ == "__main__":
    main()
