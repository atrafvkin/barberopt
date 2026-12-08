"""Start a new loopback-only development cluster with native PostgreSQL binaries."""

import argparse
import os
import shlex
import socket
import subprocess
from pathlib import Path
from secrets import token_urlsafe
from tempfile import NamedTemporaryFile

from psycopg import connect, sql


def available_port() -> int:
    with socket.socket() as test_socket:
        test_socket.bind(("127.0.0.1", 0))
        return test_socket.getsockname()[1]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin-dir", required=True, type=Path)
    parser.add_argument("--state-dir", required=True, type=Path)
    parser.add_argument("--port", type=int)
    args = parser.parse_args()
    binaries = args.bin_dir.resolve()
    state = args.state_dir.resolve()
    for executable in ("initdb", "pg_ctl", "postgres"):
        if not os.access(binaries / executable, os.X_OK):
            parser.exit(2, f"PostgreSQL executable missing: {executable}\n")
    if args.port is not None and not 1024 <= args.port <= 65535:
        parser.exit(2, "use a local port between 1024 and 65535\n")
    try:
        state.mkdir(mode=0o700, parents=True, exist_ok=False)
    except FileExistsError:
        parser.exit(2, "choose a new state directory\n")

    socket_dir = state / "socket"
    socket_dir.mkdir(mode=0o700)
    port = args.port or available_port()
    password = token_urlsafe(27)
    data = state / "data"
    with NamedTemporaryFile(mode="w", dir=state) as password_file:
        password_file.write(password + "\n")
        password_file.flush()
        subprocess.run(
            [
                str(binaries / "initdb"),
                "-D",
                str(data),
                "--username=barberopt",
                "--auth-local=scram-sha-256",
                "--auth-host=scram-sha-256",
                "--encoding=UTF8",
                "--locale=C",
                "--pwfile=" + password_file.name,
            ],
            check=True,
        )

    stop_command = [str(binaries / "pg_ctl"), "-D", str(data), "-w", "stop"]
    subprocess.run(
        [
            str(binaries / "pg_ctl"),
            "-D",
            str(data),
            "-l",
            str(state / "postgres.log"),
            "-o",
            shlex.join(["-h", "127.0.0.1", "-p", str(port), "-k", str(socket_dir)]),
            "-w",
            "start",
        ],
        check=True,
    )
    try:
        with connect(
            host="127.0.0.1",
            port=port,
            user="barberopt",
            dbname="postgres",
            password=password,
            autocommit=True,
        ) as db:
            for name in ("barberopt", "barberopt_test"):
                db.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))

        env_file = state / "env.sh"
        prefix = f"postgresql+psycopg://barberopt:{password}@127.0.0.1:{port}/"
        descriptor = os.open(env_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(descriptor, "w") as out:
            out.write("export BARBEROPT_ENVIRONMENT=local\n")
            out.write(f"export BARBEROPT_DATABASE_URL={prefix}barberopt\n")
            out.write(f"export BARBEROPT_TEST_DATABASE_URL={prefix}barberopt_test\n")
    except Exception:
        subprocess.run(stop_command, check=False)
        raise
    print(f"source {shlex.quote(str(env_file))}")
    print(shlex.join(stop_command))


if __name__ == "__main__":
    main()
