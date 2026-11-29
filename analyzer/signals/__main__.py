"""Ejecuta las señales sobre una exportación local de A."""

import argparse
import json
from pathlib import Path
from .runner import document, run


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("directory", type=Path)
    cli.add_argument("--model", type=Path)
    cli.add_argument("--parameters", type=Path)
    args = cli.parse_args()
    parameters = document(args.parameters) if args.parameters else None
    print(json.dumps(run(args.directory, args.model, parameters), indent=2, allow_nan=False))
