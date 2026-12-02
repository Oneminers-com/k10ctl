"""Allow `python3 -m k10ctl`."""

from k10ctl.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
