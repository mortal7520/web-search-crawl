"""Backward-compatible CLI entrypoint shim (`wsc.surfaces.cli`)."""

from wsc.surfaces.cli import main

__all__ = ["main"]

if __name__ == "__main__":
    raise SystemExit(main())
