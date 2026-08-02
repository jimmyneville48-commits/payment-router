import os
import sqlite3
import tempfile
import threading

import pytest

from payment_router import PaymentRouter, DatabaseRepository, PaymentGatewayClient
from db_repository import SQLiteRepository


# ---------------------------------------------------------------------------
# Fixture: real, on-disk, temporary SQLite database — created fresh and
# torn down after every single test function (scope='function').
# ---------------------------------------------------------------------------
@pytest.fixture(scope="function")
def sqlite_repo():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)  # SQLiteRepository opens its own connections; we just need the path

    repo = SQLiteRepository(path)  # __init__ creates the `transactions` table

    yield repo

    # Teardown: drop the physical database file so tests never leak state.
    if os.path.exists(path):
        os.remove(path)


class StubGateway(PaymentGatewayClient):
    """A minimal real gateway stub (not a Mock) with a tiny artificial delay,
    used to widen the race window in the concurrency test below."""

    def __init__(self, should_succeed=True, delay=0.05):
        self.should_succeed = should_succeed
        self.delay = delay
        self.calls = 0
        self._lock = threading.Lock()

    def process_payment(self, tx_id, amount, recipient) -> bool:
        with self._lock:
            self.calls += 1
        import time
        time.sleep(self.delay)
        return self.should_succeed


# ---------------------------------------------------------------------------
# 1. Concurrency & Race Conditions
# ---------------------------------------------------------------------------
class TestConcurrency:

    def test_simultaneous_calls_same_tx_id_only_one_success_row(self, sqlite_repo, monkeypatch):
        monkeypatch.setenv("PAYMENT_GATEWAY_API_KEY", "REAL_KEY")

        primary = StubGateway(should_succeed=True, delay=0.05)
        backup = StubGateway(should_succeed=True, delay=0.05)
        router = PaymentRouter(sqlite_repo, primary, backup)

        tx_id = "race-tx-1"
        results = []
        barrier = threading.Barrier(2)

        def worker():
            barrier.wait()  # force both threads to hit execute_transaction at (almost) the same instant
            results.append(router.execute_transaction(tx_id, 50.0, "+15551234567"))

        t1 = threading.Thread(target=worker)
        t2 = threading.Thread(target=worker)
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        # Regardless of interleaving, the `transactions` table has tx_id as a
        # PRIMARY KEY, so the database itself guarantees exactly one row survives.
        row = sqlite_repo.get_transaction(tx_id)
        assert row is not None
        assert row["status"] == "SUCCESS"

        conn = sqlite3.connect(sqlite_repo.db_path)
        count = conn.execute(
            "SELECT COUNT(*) FROM transactions WHERE tx_id = ?", (tx_id,)
        ).fetchone()[0]
        conn.close()
        assert count == 1, "Primary key constraint must prevent duplicate rows for the same tx_id"

        # Both threads got a definitive outcome (either completed or found it already processed).
        assert set(results) <= {"COMPLETED_PRIMARY", "ALREADY_PROCESSED"}

    def test_back_to_back_calls_second_call_is_idempotent(self, sqlite_repo, monkeypatch):
        monkeypatch.setenv("PAYMENT_GATEWAY_API_KEY", "REAL_KEY")

        primary = StubGateway(should_succeed=True, delay=0.0)
        backup = StubGateway(should_succeed=True, delay=0.0)
        router = PaymentRouter(sqlite_repo, primary, backup)

        tx_id = "back-to-back-1"
        first = router.execute_transaction(tx_id, 25.0, "+15551234567")
        second = router.execute_transaction(tx_id, 25.0, "+15551234567")

        assert first == "COMPLETED_PRIMARY"
        assert second == "ALREADY_PROCESSED"
        assert primary.calls == 1, "Gateway must not be called again for an already-successful tx_id"


# ---------------------------------------------------------------------------
# 2. The "Mock Lie" — written proof + code challenge
# ---------------------------------------------------------------------------
class BrokenSQLiteRepository(SQLiteRepository):
    """
    Deliberately broken repository: writes to a table that does not exist
    ('tx_history' instead of 'transactions'). This class exists ONLY to prove
    a point about the limits of mock-based unit testing — see the docstring
    on test_broken_sql_is_only_caught_by_integration_test below.
    """

    def record_transaction(self, tx_id, amount, recipient, status, gateway):
        conn = self._get_connection()
        try:
            conn.execute(
                "INSERT INTO tx_history (tx_id, amount, recipient, status, gateway) VALUES (?, ?, ?, ?, ?)",
                (tx_id, amount, recipient, status, gateway),
            )
            conn.commit()
        finally:
            conn.close()


class TestMockLie:
    """
    THE "MOCK LIE" — WRITTEN PROOF
    ===============================
    In tests/test_unit.py, `repo` is a `MagicMock(spec=DatabaseRepository)`.
    A Mock has NO knowledge of SQL, table names, or schemas — it only knows
    that `record_transaction(...)` was CALLED with certain arguments. It will
    happily report success even if the real implementation behind it would
    write to a table that doesn't exist ('tx_history' vs 'transactions').

    So if `BrokenSQLiteRepository` (which writes to the wrong table) were
    swapped in behind a Mock-based unit test, 100% of unit tests would STILL
    PASS, because the unit tests never touch a real database — they only
    assert on mock call signatures. The mock "lies" about correctness: it
    verifies the CONTRACT (method called, right arguments) but not the
    IMPLEMENTATION (whether that SQL actually works against a real schema).

    Only an integration test, using a real on-disk SQLite database created
    with the ACTUAL schema (table `transactions`), will attempt to execute
    `INSERT INTO tx_history ...` against a database that has no such table,
    and SQLite will raise `sqlite3.OperationalError: no such table: tx_history`.

    This is exactly why Task 1.2 requires real integration tests in addition
    to Task 1.1's mocked unit tests: mocks verify behavior in isolation,
    integration tests verify the SQL actually works against a real schema.
    """

    def test_broken_sql_is_only_caught_by_integration_test(self, sqlite_repo, monkeypatch):
        monkeypatch.setenv("PAYMENT_GATEWAY_API_KEY", "REAL_KEY")

        # Swap in the broken repository (same on-disk file/schema, but the
        # write path is bugged to target a non-existent table).
        broken_repo = BrokenSQLiteRepository.__new__(BrokenSQLiteRepository)
        broken_repo.db_path = sqlite_repo.db_path

        primary = StubGateway(should_succeed=True, delay=0.0)
        backup = StubGateway(should_succeed=True, delay=0.0)
        router = PaymentRouter(broken_repo, primary, backup)

        # A real integration test catches this immediately — a mocked unit
        # test never could, because a Mock doesn't execute real SQL.
        with pytest.raises(sqlite3.OperationalError, match="no such table"):
            router.execute_transaction("broken-tx-1", 10.0, "+15551234567")
