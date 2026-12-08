import threading

from dashboard.db import Database


def test_shared_connection_is_thread_safe(tmp_path):
    db = Database(tmp_path / "t.db")
    for i in range(50):
        db.set_setting(f"k{i}", {"v": i})
    errors: list[BaseException] = []

    def worker(n: int) -> None:
        try:
            for i in range(300):
                row = db.one(
                    "SELECT key, value, updated_at FROM settings WHERE key = ?",
                    (f"k{(i + n) % 50}",),
                )
                assert row and row["updated_at"] is not None
                db.set_setting(f"w{n}", i)
                with db.tx() as c:
                    c.execute(
                        "UPDATE settings SET updated_at = updated_at WHERE key = ?", (f"k{i % 50}",)
                    )
        except BaseException as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors, errors[:3]
