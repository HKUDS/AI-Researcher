"""Standalone TCP server for the legacy Conda workplace."""

import argparse
import codecs
import json
import math
import os
import select
import shlex
import signal
import socket
import subprocess
import time

DEFAULT_TIMEOUT = 600
TIMEOUT_EXIT_CODE = 124
REQUEST_PREFIX = b"# ai-researcher-command "
BUFFER_SIZE = 4096


def command_timeout(value):
    seconds = float(value)
    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError("Command timeout must be a positive number of seconds.")
    return seconds


def receive_command(conn):
    data = conn.recv(BUFFER_SIZE)
    # The header doubles as a shell comment for older servers.
    while data and len(data) < len(REQUEST_PREFIX) and REQUEST_PREFIX.startswith(data):
        part = conn.recv(BUFFER_SIZE)
        if not part:
            break
        data += part

    if data.startswith(REQUEST_PREFIX):
        while b"\n" not in data:
            part = conn.recv(BUFFER_SIZE)
            if not part:
                raise ValueError("Incomplete command header.")
            data += part
        header, body = data.split(b"\n", 1)
        timeout, length = header[len(REQUEST_PREFIX):].split()
        length = int(length)
        chunks = [body]
        remaining = length - len(body)
        while remaining > 0:
            part = conn.recv(min(remaining, BUFFER_SIZE))
            if not part:
                raise ValueError("Incomplete command request.")
            chunks.append(part)
            remaining -= len(part)
        return b"".join(chunks).decode(), command_timeout(timeout)

    # Older clients send plain commands with no length header.
    chunks = [data]
    while len(data) == BUFFER_SIZE:
        data = conn.recv(BUFFER_SIZE)
        chunks.append(data)
    return b"".join(chunks).decode(), None


def execute_command(command, cwd, timeout, on_output):
    deadline = time.monotonic() + timeout
    output = []
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    process = subprocess.Popen(
        ["/bin/bash", "-c", command],
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )

    def capture(data):
        chunk = decoder.decode(data)
        if chunk:
            output.append(chunk)
        return chunk

    def kill_group():
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    with process.stdout as stdout:
        try:
            while (remaining := deadline - time.monotonic()) > 0:
                readable, _, _ = select.select([stdout], [], [], remaining)
                if not readable:
                    break
                data = os.read(stdout.fileno(), BUFFER_SIZE)
                if not data:
                    status = process.wait(timeout=max(0, deadline - time.monotonic()))
                    tail = decoder.decode(b"", final=True)
                    return status, "".join(output) + tail
                chunk = capture(data)
                if chunk:
                    on_output(chunk, max(0.001, deadline - time.monotonic()))
        except (subprocess.TimeoutExpired, TimeoutError):
            pass
        except BaseException:
            kill_group()
            process.wait()
            raise

        kill_group()
        process.wait()
        # Drain bytes already written without waiting for another writer to close.
        os.set_blocking(stdout.fileno(), False)
        drain_deadline = time.monotonic() + 0.25
        try:
            while time.monotonic() < drain_deadline:
                data = os.read(stdout.fileno(), BUFFER_SIZE)
                if not data:
                    break
                capture(data)
        except BlockingIOError:
            pass
        output.append(decoder.decode(b"", final=True))

    output.append(f"\nCommand timed out after {timeout:g} seconds.")
    return TIMEOUT_EXIT_CODE, "".join(output)


def serve(port, workplace, *, prepare_command=None, stream=True):
    default_timeout = command_timeout(os.environ.get("COMMAND_TIMEOUT", DEFAULT_TIMEOUT))
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind(("0.0.0.0", port))
        server.listen(1)
        print(f"[INFO] Listening on port {port}...", flush=True)
        while True:
            conn, _ = server.accept()
            with conn:
                try:
                    handle_connection(conn, workplace, default_timeout, prepare_command, stream)
                except OSError:
                    # A client that times out or disconnects must not stop the server.
                    continue


def handle_connection(conn, workplace, default_timeout, prepare_command=None, stream=True):
    def send_output(chunk, remaining):
        if stream:
            conn.settimeout(remaining)
            conn.sendall(json.dumps({"type": "chunk", "data": chunk}).encode() + b"\n")
        else:
            print(chunk, end="", flush=True)

    while True:
        conn.settimeout(default_timeout + 5)
        try:
            command, timeout = receive_command(conn)
        except TimeoutError:
            return
        except ValueError as error:
            response = {"status": -1, "result": f"Invalid command request: {error}"}
            if stream:
                response["type"] = "final"
            conn.sendall(json.dumps(response).encode() + (b"\n" if stream else b""))
            return

        try:
            if not command:
                return
            if prepare_command:
                command = prepare_command(command)
            status, output = execute_command(command, workplace, timeout or default_timeout, send_output)
        except (OSError, ValueError) as error:
            status, output = -1, f"Error running command: {error}"
        response = {"status": status, "result": output}
        conn.settimeout(5)
        if stream:
            response["type"] = "final"
        conn.sendall(json.dumps(response).encode() + (b"\n" if stream else b""))


def activate_conda(conda_path, command):
    profile = shlex.quote(os.path.join(conda_path, "etc", "profile.d", "conda.sh"))
    return f"source {profile} && conda activate autogpt || exit $?\n{command}"


def parse_args(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--workplace", default="/workplace")
    parser.add_argument("--conda_path", default="/home/user/micromamba")
    parser.add_argument("--port", type=int, default=12345)
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    serve(
        args.port,
        os.path.join("/", args.workplace),
        prepare_command=lambda command: activate_conda(args.conda_path, command),
        stream=False,
    )


if __name__ == "__main__":
    main()
