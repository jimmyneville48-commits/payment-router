import os
import time
import pytest
from unittest.mock import MagicMock, patch, call

from payment_router import PaymentRouter, DatabaseRepository, PaymentGatewayClient


VALID_TX = "tx-001"
VALID_AMOUNT = 100.0
VALID_RECIPIENT = "+15551234567"


def make_router(repo=None, primary=None, backup=None):
    """Helper to build a PaymentRouter with mocked collaborators."""
    repo = repo or MagicMock(spec=DatabaseRepository)
    primary = primary or MagicMock(spec=PaymentGatewayClient)
    backup = backup or MagicMock(spec=PaymentGatewayClient)
    return PaymentRouter(repo, primary, backup), repo, primary, backup


# ---------------------------------------------------------------------------
# 1. Security & Environment Mocking
# ---------------------------------------------------------------------------
class TestSecurityGuardrail:

    @patch.dict(os.environ, {}, clear=True)
    def test_missing_api_key_raises_permission_error(self):
        router, repo, primary, backup = make_router()

        with pytest.raises(PermissionError, match="Unauthorized"):
            router.execute_transaction(VALID_TX, VALID_AMOUNT, VALID_RECIPIENT)

        # No gateway or DB call should ever happen if the key check fails first.
        primary.process_payment.assert_not_called()
        backup.process_payment.assert_not_called()
        repo.get_transaction.assert_not_called()

    @patch.dict(os.environ, {"PAYMENT_GATEWAY_API_KEY": "DEBUG_MODE_KEY"}, clear=True)
    def test_debug_mode_key_raises_permission_error(self):
        router, repo, primary, backup = make_router()

        with pytest.raises(PermissionError, match="Unauthorized"):
            router.execute_transaction(VALID_TX, VALID_AMOUNT, VALID_RECIPIENT)

        primary.process_payment.assert_not_called()
        backup.process_payment.assert_not_called()

    @patch.dict(os.environ, {"PAYMENT_GATEWAY_API_KEY": "REAL_PROD_KEY"}, clear=True)
    def test_valid_api_key_passes_security_check(self):
        router, repo, primary, backup = make_router()
        repo.get_transaction.return_value = None
        primary.process_payment.return_value = True

        result = router.execute_transaction(VALID_TX, VALID_AMOUNT, VALID_RECIPIENT)

        assert result == "COMPLETED_PRIMARY"


# ---------------------------------------------------------------------------
# 2. Validation rules (amount / phone format) - boundary coverage
# ---------------------------------------------------------------------------
@patch.dict(os.environ, {"PAYMENT_GATEWAY_API_KEY": "REAL_PROD_KEY"}, clear=True)
class TestValidation:

    def test_zero_amount_rejected(self):
        router, *_ = make_router()
        with pytest.raises(ValueError, match="Invalid transaction amount"):
            router.execute_transaction(VALID_TX, 0, VALID_RECIPIENT)

    def test_negative_amount_rejected(self):
        router, *_ = make_router()
        with pytest.raises(ValueError, match="Invalid transaction amount"):
            router.execute_transaction(VALID_TX, -50, VALID_RECIPIENT)

    def test_invalid_phone_format_rejected(self):
        router, *_ = make_router()
        with pytest.raises(ValueError, match="Invalid E.164 phone number format"):
            router.execute_transaction(VALID_TX, VALID_AMOUNT, "0791234567")


# ---------------------------------------------------------------------------
# 3. Idempotency & State Prevention
# ---------------------------------------------------------------------------
@patch.dict(os.environ, {"PAYMENT_GATEWAY_API_KEY": "REAL_PROD_KEY"}, clear=True)
class TestIdempotency:

    def test_already_successful_transaction_short_circuits(self):
        router, repo, primary, backup = make_router()
        repo.get_transaction.return_value = {"status": "SUCCESS"}

        result = router.execute_transaction(VALID_TX, VALID_AMOUNT, VALID_RECIPIENT)

        assert result == "ALREADY_PROCESSED"
        primary.process_payment.assert_not_called()
        backup.process_payment.assert_not_called()
        repo.record_transaction.assert_not_called()


# ---------------------------------------------------------------------------
# 4. Flaky Gateway Retry Assertions
# ---------------------------------------------------------------------------
@patch.dict(os.environ, {"PAYMENT_GATEWAY_API_KEY": "REAL_PROD_KEY"}, clear=True)
class TestRetryLogic:

    @patch("payment_router.time.sleep")
    def test_primary_gateway_succeeds_on_second_attempt(self, mock_sleep):
        router, repo, primary, backup = make_router()
        repo.get_transaction.return_value = None
        primary.process_payment.side_effect = [ConnectionError("timeout"), True]

        result = router.execute_transaction(VALID_TX, VALID_AMOUNT, VALID_RECIPIENT)

        assert result == "COMPLETED_PRIMARY"
        assert primary.process_payment.call_count == 2
        mock_sleep.assert_called_once_with(0.1)
        repo.record_transaction.assert_called_once_with(
            VALID_TX, VALID_AMOUNT, VALID_RECIPIENT, "SUCCESS", "PRIMARY"
        )
        backup.process_payment.assert_not_called()

    @patch("payment_router.time.sleep")
    def test_primary_fails_twice_then_backup_succeeds(self, mock_sleep):
        router, repo, primary, backup = make_router()
        repo.get_transaction.return_value = None
        primary.process_payment.side_effect = ConnectionError("timeout")
        backup.process_payment.return_value = True

        result = router.execute_transaction(VALID_TX, VALID_AMOUNT, VALID_RECIPIENT)

        assert result == "COMPLETED_BACKUP"
        assert primary.process_payment.call_count == 2
        repo.record_transaction.assert_called_once_with(
            VALID_TX, VALID_AMOUNT, VALID_RECIPIENT, "SUCCESS", "BACKUP"
        )


# ---------------------------------------------------------------------------
# 5. Complete System Circuit Break
# ---------------------------------------------------------------------------
@patch.dict(os.environ, {"PAYMENT_GATEWAY_API_KEY": "REAL_PROD_KEY"}, clear=True)
class TestCompleteFailure:

    @patch("payment_router.time.sleep")
    def test_both_gateways_fail_raises_runtime_error(self, mock_sleep):
        router, repo, primary, backup = make_router()
        repo.get_transaction.return_value = None
        primary.process_payment.side_effect = Exception("HTTP 500")
        backup.process_payment.side_effect = Exception("HTTP 500")

        with pytest.raises(RuntimeError, match="Payment routing failed across all gateways"):
            router.execute_transaction(VALID_TX, VALID_AMOUNT, VALID_RECIPIENT)

        repo.record_transaction.assert_called_once_with(
            VALID_TX, VALID_AMOUNT, VALID_RECIPIENT, "FAILED", "NONE"
        )
        assert primary.process_payment.call_count == 2
        assert backup.process_payment.call_count == 1
