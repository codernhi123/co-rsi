"""Shared game interface inspection and own-policy practice entry."""

from pathlib import Path

from corsi.adapters.target.games.client import main

if __name__ == "__main__":
    main(Path(__file__).resolve().parents[1])
