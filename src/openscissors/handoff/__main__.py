"""Allow `python -m openscissors.handoff` execution."""

from ._cli import main

if __name__ == "__main__":
    raise SystemExit(main())
