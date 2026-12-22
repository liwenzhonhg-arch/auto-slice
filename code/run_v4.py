"""V4 command line entry point."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from v4_runtime.scheduler import main
from v4_runtime.client import ManagerClientError

if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, RuntimeError, KeyError) as exc:
        print("V4 scheduler:", exc, file=sys.stderr)
        raise SystemExit(1)
