"""Check the configured external manager without starting or stopping it."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from v4_runtime.client import ManagerClient


def main():
    try:
        ManagerClient(os.environ.get("AUTOSLICE_MANAGER_URL", "http://127.0.0.1:8799")).request(
            "/v1/status", timeout=5)
    except (OSError, ValueError, RuntimeError) as exc:
        raise SystemExit("Cannot connect to the configured host Model Manager: " + str(exc)) from None


if __name__ == "__main__":
    main()
