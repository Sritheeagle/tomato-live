"""Single-instance evaluation process supervisor for Render."""

import os
import signal
import subprocess
import time


def main():
    subprocess.run(["alembic", "upgrade", "head"], check=True)
    celery = ["celery", "-A", "app.worker:celery"]
    commands = [
        celery + ["worker", "-P", "threads", "-c", "4", "-l", "WARNING"],
        celery + ["beat", "-s", "/tmp/tomato-beat"],
        [
            "uvicorn",
            "app.main:app",
            "--host",
            "0.0.0.0",
            "--port",
            os.getenv("PORT", "10000"),
            "--no-access-log",
        ],
    ]
    children = []

    def stop(*_):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, stop)
    try:
        for cmd in commands:
            children.append(subprocess.Popen(cmd))
        while all(child.poll() is None for child in children):
            time.sleep(1)
        raise SystemExit(1)
    finally:
        for child in reversed(children):
            if child.poll() is None:
                child.terminate()
        for child in children:
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()


if __name__ == "__main__":
    main()
