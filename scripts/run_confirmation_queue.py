"""Process one durable confirmation send. Invoked by the systemd timer."""

import logging
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv

load_dotenv(ROOT / ".env")

from db import DB_PATH
from services.confirmation_queue import run_once


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    if os.getenv("CONFIRMATION_QUEUE_ENABLED") != "1":
        return 0
    try:
        outcome = run_once(DB_PATH)
        if outcome in {"failed", "uncertain", "disabled"}:
            logging.error("Confirmation queue needs attention: %s", outcome)
            return 1
        return 0
    except Exception as exc:
        # Provider errors may contain credentials or recipient data.
        logging.error("Confirmation worker stopped: %s", type(exc).__name__)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
