"""Run the V3 HTTP application with the V4 scheduler enabled."""
import logging
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ["AUTOSLICE_V4_SERVICE"] = "1"
import service
import config
from v4_runtime.service_api import install
from v4_runtime.gui_api import install_gui

install(service)
install_gui(service)


def main():
    import uvicorn
    if not service._keys() and os.environ.get("SMARTSLICE_ALLOW_NO_AUTH") != "1":
        raise SystemExit("Configure Auto-Slice API keys before starting the service")
    if not service._keys() and config._cfg["host"] not in ("127.0.0.1", "localhost", "::1"):
        raise SystemExit("Unauthenticated service must listen on loopback")
    log_dir = Path(config._cfg["log_dir"])
    log_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(filename=log_dir / "service.log", level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    uvicorn.run(service.app, host=config._cfg["host"], port=int(config._cfg["port"]))


if __name__ == "__main__":
    main()
