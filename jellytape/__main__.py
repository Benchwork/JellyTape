"""Run the JellyTape daemon: ``python -m jellytape``."""

from __future__ import annotations

import argparse
import os

import uvicorn

from jellytape.app import create_app, setup_logging
from jellytape.config import load_config


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="jellytape", description="Jellyfin LTO tape HSM daemon")
    parser.add_argument("--config", default=os.environ.get("JELLYTAPE_CONFIG", "config.yaml"))
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    args = parser.parse_args(argv)
    config = load_config(args.config)
    if args.host:
        config.server.host = args.host
    if args.port:
        config.server.port = args.port
    setup_logging(config.data_dir)
    application = create_app(config)
    uvicorn.run(application, host=config.server.host, port=config.server.port)


if __name__ == "__main__":
    main()
