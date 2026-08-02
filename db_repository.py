import sqlite3


class SQLiteRepository:
    """Concrete DatabaseRepository backed by a real SQLite file on disk."""

    def __init__(self, db_path: str):
        self.db_path = db_path
        self._init_schema()

    def _get_connection(self):
        # check_same_thread=False allows use across the short-lived connections
        # we open per-call; each call opens and closes its own connection.
        return sqlite3.connect(self.db_path, timeout=5)

    def _init_schema(self):
        conn = self._get_connection()
        try:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS transactions (
                    tx_id TEXT PRIMARY KEY,
                    amount REAL NOT NULL,
                    recipient TEXT NOT NULL,
                    status TEXT NOT NULL,
                    gateway TEXT NOT NULL
                )
                """
            )
            conn.commit()
        finally:
            conn.close()

    def get_transaction(self, tx_id: str) -> dict:
        conn = self._get_connection()
        try:
            cursor = conn.execute(
                "SELECT tx_id, amount, recipient, status, gateway FROM transactions WHERE tx_id = ?",
                (tx_id,),
            )
            row = cursor.fetchone()
            if row is None:
                return None
            return {
                "tx_id": row[0],
                "amount": row[1],
                "recipient": row[2],
                "status": row[3],
                "gateway": row[4],
            }
        finally:
            conn.close()

    def record_transaction(self, tx_id: str, amount: float, recipient: str, status: str, gateway: str):
        conn = self._get_connection()
        try:
            # INSERT OR REPLACE: idempotent upsert on the primary key (tx_id),
            # so a retried/duplicate call updates the same row instead of erroring.
            conn.execute(
                """
                INSERT INTO transactions (tx_id, amount, recipient, status, gateway)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(tx_id) DO UPDATE SET
                    amount = excluded.amount,
                    recipient = excluded.recipient,
                    status = excluded.status,
                    gateway = excluded.gateway
                """,
                (tx_id, amount, recipient, status, gateway),
            )
            conn.commit()
        finally:
            conn.close()
