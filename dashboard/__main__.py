# python -m dashboard serve | create-user <name> | hash-password
import argparse
import getpass
import os
import sys

from .settings import ENGINE_ROOT, Settings


def _read_password() -> str:
    if not sys.stdin.isatty():
        return sys.stdin.readline().rstrip("\n")
    pwd = getpass.getpass("Password: ")
    if getpass.getpass("Repeat: ") != pwd:
        raise SystemExit("Passwords do not match")
    return pwd


def main() -> None:
    parser = argparse.ArgumentParser(prog="dashboard")
    sub = parser.add_subparsers(dest="cmd", required=True)
    serve = sub.add_parser("serve", help="Run the dashboard server")
    serve.add_argument("--host", default=os.getenv("DASH_HOST", "127.0.0.1"))
    serve.add_argument("--port", type=int, default=int(os.getenv("DASH_PORT", "8000")))
    user = sub.add_parser("create-user", help="Create a user or reset its password")
    user.add_argument("username")
    sub.add_parser("hash-password", help="Print an argon2 hash for DASH_ADMIN_PASSWORD_HASH")
    args = parser.parse_args()

    os.chdir(ENGINE_ROOT)  # engine uses relative paths (.cache/, configs/)

    if args.cmd == "hash-password":
        from .auth import hash_password

        print(hash_password(_read_password()))
        return

    if args.cmd == "create-user":
        from .auth import Auth
        from .db import Database

        settings = Settings()
        settings.ensure_dirs()
        db = Database(settings.db_path)
        Auth(db, session_ttl=1, max_attempts=1, window_sec=1).create_user(
            args.username, _read_password()
        )
        print(f"User '{args.username}' saved")
        return

    import uvicorn

    from .app import create_app

    app = create_app(Settings())
    uvicorn.run(
        app,
        host=args.host,
        port=args.port,
        proxy_headers=True,
        forwarded_allow_ips=os.getenv("DASH_FORWARDED_ALLOW_IPS", "127.0.0.1"),
        server_header=False,
        log_level="warning",
        # Drop open HTTP/SSE connections quickly; lifespan shutdown then stops workers gracefully.
        timeout_graceful_shutdown=5,
    )
    # "update after the cycle" exits non-zero so systemd (Restart=on-failure) starts the new code
    sys.exit(app.state.svc.pm.exit_code)


if __name__ == "__main__":
    main()
