"""Start the streaming TCP server in a Conda workplace."""

import os
import sys
from pathlib import Path

if __package__:
    from ..tcp_server import activate_conda, parse_args, serve
else:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from tcp_server import activate_conda, parse_args, serve


def main(argv=None):
    args = parse_args(argv)
    serve(
        args.port,
        os.path.join("/", args.workplace),
        prepare_command=lambda command: activate_conda(args.conda_path, command),
    )


if __name__ == "__main__":
    main()
