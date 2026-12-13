"""setup_trace configuration invariants."""

import io
import logging

from scanner.shared.trace import _RedactSecretsFilter, redact_secrets, setup_trace


def test_setup_trace_silences_yfinance_logger():
    setup_trace()
    assert logging.getLogger("yfinance").getEffectiveLevel() == logging.CRITICAL


def test_setup_trace_redacts_key_urls_from_handlers():
    setup_trace()
    root = logging.getLogger()
    assert any(
        isinstance(f, _RedactSecretsFilter) for h in root.handlers for f in h.filters
    )


def test_redact_secrets_masks_provider_key_params():
    text = (
        "404 Client Error for url: "
        "https://finnhub.io/api/v1/stock/metric?symbol=X.NS&token=secret123"
    )
    redacted = redact_secrets(text)
    assert "secret123" not in redacted
    assert "token=***" in redacted
    # Non-secret params stay readable for debugging.
    assert "symbol=X.NS" in redacted


def test_redact_filter_masks_record_before_write():
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.addFilter(_RedactSecretsFilter())
    log = logging.getLogger("test.redact")
    log.setLevel(logging.INFO)
    log.addHandler(handler)
    try:
        log.info("fetch failed: %s", RuntimeError("bad url?apikey=abc123"))
    finally:
        log.removeHandler(handler)
    assert "abc123" not in stream.getvalue()
    assert "apikey=***" in stream.getvalue()
