"""Yahoo Finance symbol variants for mixed NSE/BSE universes."""


def yf_quote_variants(ticker: str, bse_code: str | None = None) -> list[str]:
    """Yahoo symbol variants: .NS first, then <id>.BO, then optional <code>.BO.

    BSE-only listings never resolve on .NS (HTTP 404); bare tickers get
    .BO retries after .NS fails (including 6-digit BSE scrip code when known).
    Already-suffixed symbols pass through unchanged.
    """
    if ticker.endswith((".NS", ".BO")):
        return [ticker]
    variants = [f"{ticker}.NS", f"{ticker}.BO"]
    code = str(bse_code or "").strip()
    if code and code != ticker and f"{code}.BO" not in variants:
        variants.append(f"{code}.BO")
    return variants
