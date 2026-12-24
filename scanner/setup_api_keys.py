"""
API Key Setup Script for HMAxEMA Scanner
Helps you configure Finnhub and Alpha Vantage API keys for enhanced data.
"""

import json
import logging
import os
import sys
from pathlib import Path

logger = logging.getLogger(__name__)

# Config file location
CONFIG_FILE = Path(__file__).parent / "api_config.json"


def print_header():
    logger.info("=" * 60)
    logger.info("  HMAxEMA Scanner — API Key Setup")
    logger.info("=" * 60)
    logger.info("")


def print_section(title):
    logger.info("\n%s", "─" * 60)
    logger.info("  %s", title)
    logger.info("%s\n", "─" * 60)


def load_config():
    """Load existing config."""
    if CONFIG_FILE.exists():
        try:
            with open(CONFIG_FILE) as f:
                return json.load(f)
        except Exception as e:
            logger.info("Failed to load API config: %s", e)
    return {}


def save_config(config):
    """Save config to file with owner-only permissions (contains secrets)."""
    try:
        with open(CONFIG_FILE, "w") as f:
            json.dump(config, f, indent=2)
        try:
            os.chmod(CONFIG_FILE, 0o600)
        except OSError as e:
            logger.debug("Could not restrict api_config.json permissions: %s", e)
        logger.info("  [OK] Config saved to %s", CONFIG_FILE)
    except Exception as e:
        logger.error("  [ERROR] Could not save config: %s", e)


def set_env_variable(key, value):
    """Set environment variable for current session."""
    os.environ[key] = value


def get_current_status():
    """Check current API key status (env vars take precedence over config file)."""
    config = load_config()

    keys = (
        "FINNHUB_API_KEY",
        "ALPHA_VANTAGE_API_KEY",
        "TWELVE_DATA_API_KEY",
        "EODHD_API_KEY",
        "SEC_EDGAR_EMAIL",
    )
    return {k: (os.environ.get(k, "") or config.get(k, "")) for k in keys}


def setup_finnhub():
    """Setup Finnhub API key."""
    print_section("FINNHUB SETUP")
    logger.info("  Finnhub provides institutional-grade fundamental data.")
    logger.info("  Free tier: 60 API calls per minute")
    logger.info("")
    logger.info("  Steps to get your API key:")
    logger.info("  1. Go to: https://finnhub.io/register")
    logger.info("  2. Sign up with your email")
    logger.info("  3. Verify your email")
    logger.info("  4. Go to Dashboard → API Keys")
    logger.info("  5. Copy your API key")
    logger.info("")

    key = input("  Paste your Finnhub API key (or press Enter to skip): ").strip()

    if key:
        set_env_variable("FINNHUB_API_KEY", key)
        logger.info("  [OK] FINNHUB_API_KEY set for this session")
        return key
    logger.info("  [SKIP] Finnhub setup skipped")
    return None


def _prompt_optional_key(
    title: str,
    description: str,
    url: str,
    env_var: str,
) -> str | None:
    """Interactive prompt for a free-tier optional API key."""
    print_section(title)
    logger.info("  %s", description)
    logger.info("  Sign up / key page: %s", url)
    logger.info("")
    key = input(f"  Paste your {env_var} (or press Enter to skip): ").strip()
    if key:
        set_env_variable(env_var, key)
        logger.info("  [OK] %s set for this session", env_var)
        return key
    logger.info("  [SKIP] %s setup skipped", env_var)
    return None


def setup_alpha_vantage():
    """Setup Alpha Vantage API key."""
    return _prompt_optional_key(
        "ALPHA VANTAGE SETUP",
        "Alpha Vantage provides fundamentals and daily OHLCV fallback (free tier: 25 req/day).",
        "https://www.alphavantage.co/support/#api-key",
        "ALPHA_VANTAGE_API_KEY",
    )


def setup_twelvedata():
    """Setup Twelve Data API key (optional OHLCV fallback for NSE/BSE)."""
    return _prompt_optional_key(
        "TWELVE DATA SETUP",
        "Twelve Data provides IN/US daily OHLCV fallback (free tier: 800 req/day).",
        "https://twelvedata.com/pricing",
        "TWELVE_DATA_API_KEY",
    )


def setup_eodhd():
    """Setup EODHD API key (optional OHLCV fallback for NSE/BSE)."""
    return _prompt_optional_key(
        "EODHD SETUP",
        "EODHD provides NSE/BSE EOD OHLCV fallback (free tier: 20 req/day).",
        "https://eodhd.com/register",
        "EODHD_API_KEY",
    )


def setup_sec_edgar():
    """Setup SEC EDGAR contact email (free, keyless; required by SEC)."""
    print_section("SEC EDGAR SETUP (Recommended, US, free)")
    logger.info("  SEC EDGAR provides US fundamentals without an API key.")
    logger.info("  SEC requires a contact email in the User-Agent header.")
    logger.info("")
    email = input("  Paste your contact email (or press Enter to skip): ").strip()
    if email:
        set_env_variable("SEC_EDGAR_EMAIL", email)
        logger.info("  [OK] SEC_EDGAR_EMAIL set for this session")
        return email
    logger.info("  [SKIP] SEC EDGAR setup skipped")
    return None


def test_providers():
    """Test if the providers work with current keys."""
    print_section("TESTING PROVIDERS")

    try:
        from scanner.api.data_providers import DataProvider

        provider = DataProvider()
        from scanner.shared.market import is_us

        test_ticker = "AAPL" if is_us() else "RELIANCE"

        logger.info("  Testing fundamentals for %s...", test_ticker)
        fund = provider.fetch_fundamentals(test_ticker)

        if fund:
            logger.info("  [OK] Provider: %s", provider.last_provider)
            logger.info("       P/E Ratio: %s", fund.get("pe_ratio", "N/A"))
            logger.info("       EPS Growth: %s", fund.get("eps_growth", "N/A"))
            logger.info("       Revenue Growth: %s", fund.get("rev_growth", "N/A"))
            return True
        logger.warning("  [WARN] No data fetched (using fallback)")
        return False

    except Exception as e:
        logger.error("  [ERROR] Test failed: %s", e)
        return False


def print_permanent_instructions():
    """Print instructions for permanent setup."""
    keys = (
        "FINNHUB_API_KEY",
        "ALPHA_VANTAGE_API_KEY",
        "TWELVE_DATA_API_KEY",
        "EODHD_API_KEY",
        "SEC_EDGAR_EMAIL",
    )
    print_section("PERMANENT SETUP (Optional)")
    logger.info("  To make keys permanent, add them to your system:")
    logger.info("")
    logger.info("  Windows (PowerShell):")
    for key in keys:
        logger.info('    $env:%s="your_key"', key)
    logger.info("")
    logger.info("  Windows (System Environment Variables):")
    logger.info("    1. Search 'Environment Variables' in Start Menu")
    logger.info("    2. Click 'Environment Variables'")
    logger.info("    3. Add new User variables")
    logger.info("")
    logger.info("  macOS/Linux:")
    for key in keys:
        logger.info('    export %s="your_key"', key)
    logger.info("    # Add to ~/.bashrc or ~/.zshrc for persistence")


def main():
    """Main setup function."""
    print_header()

    # Show current status
    status = get_current_status()
    logger.info("  Current API Key Status:")
    for key_name, key_val in status.items():
        logger.info("    %-22s %s", f"{key_name}:", "SET" if key_val else "NOT SET")

    # Setup keys
    config = load_config()

    for key_name, prompt_fn in (
        ("FINNHUB_API_KEY", setup_finnhub),
        ("ALPHA_VANTAGE_API_KEY", setup_alpha_vantage),
        ("TWELVE_DATA_API_KEY", setup_twelvedata),
        ("EODHD_API_KEY", setup_eodhd),
        ("SEC_EDGAR_EMAIL", setup_sec_edgar),
    ):
        val = prompt_fn()
        if val:
            config[key_name] = val

    # Save config
    if config:
        save_config(config)

    # Test providers
    test_providers()

    # Print permanent setup instructions
    print_permanent_instructions()

    print_section("SETUP COMPLETE")
    logger.info("  API keys are configured for this session.")
    logger.info("  Restart the scanner to use the new providers.")
    logger.info("")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        logger.info("\n\n  [CANCELLED] Setup cancelled.")
        sys.exit(0)
