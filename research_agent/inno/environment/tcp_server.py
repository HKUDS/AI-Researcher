"""Start the streaming TCP server in a Conda workplace."""

import argparse
import os
import sys
from pathlib import Path

if __package__:
    from ..tcp_server import activate_conda, serve
else:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from tcp_server import activate_conda, serve


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--workplace", required=True)
    parser.add_argument("--conda_path", required=True)
    parser.add_argument("--port", type=int, required=True)
    args = parser.parse_args()
    serve(
        args.port,
        os.path.join("/", args.workplace),
        prepare_command=lambda command: activate_conda(args.conda_path, command),
    )


if __name__ == "__main__":
    main()
