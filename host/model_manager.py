"""Host Model Manager entry point."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from v4_runtime.manager import main

if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, KeyError) as exc:
        print("Model Manager:", exc, file=sys.stderr)
        raise SystemExit(1)
