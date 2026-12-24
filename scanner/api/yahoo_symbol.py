"""Yahoo Finance symbol variants for Indian and US tickers."""

from ..shared.market import is_us


def to_yahoo_symbol(ticker: str) -> str:
    """Format a ticker for Yahoo Finance (US share classes use dashes)."""
    t = str(ticker or "").strip().upper()
    if not t or t.startswith("^"):
        return t
    if is_us() and ("." in t or "/" in t):
        t = t.replace(".", "-").replace("/", "-")
    return t


def yf_quote_variants(ticker: str, bse_code: str | None = None) -> list[str]:
    """Yahoo symbol variants: .NS first, then <id>.BO, then optional <code>.BO.

    BSE-only listings never resolve on .NS (HTTP 404); bare tickers get
    .BO retries after .NS fails (including 6-digit BSE scrip code when known).
    Already-suffixed symbols pass through unchanged.
    """
    if is_us():
        symbol = to_yahoo_symbol(ticker)
        return [symbol] if symbol else []
    if ticker.endswith((".NS", ".BO")):
        return [ticker]
    variants = [f"{ticker}.NS", f"{ticker}.BO"]
    code = str(bse_code or "").strip()
    if code and code != ticker and f"{code}.BO" not in variants:
        variants.append(f"{code}.BO")
    return variants
