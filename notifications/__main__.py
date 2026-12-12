import argparse
import logging
import signal
import threading
from socketserver import ThreadingMixIn
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

from .bootstrap import build
from .config import NotificationConfig
from .scheduler import NotificationScheduler
from .web import create_app


class QuietHandler(WSGIRequestHandler):
    def log_message(self, format, *args):
        # Request URLs carry bearer tokens; never write them to access logs.
        pass


class ThreadedServer(ThreadingMixIn, WSGIServer):
    daemon_threads = True


def main():
    parser = argparse.ArgumentParser(
        description="Independent AI Job Finder notification service"
    )
    parser.add_argument(
        "--migrate",
        action="store_true",
        help="Apply additive migrations and exit without sending",
    )
    parser.add_argument(
        "--health", action="store_true", help="Check service health and exit"
    )
    args = parser.parse_args()
    config = NotificationConfig.from_env()
    if args.health:
        from urllib.request import urlopen

        with urlopen(f"http://127.0.0.1:{config.port}/health", timeout=5) as response:
            print(response.read().decode())
        return
    digest = build(config)
    if args.migrate:
        print("Notification migrations applied. Existing data retained.")
        return
    config.validate_service()
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s"
    )
    # Bind before starting the scheduler, so duplicate service starts fail without dispatching.
    server = make_server(
        config.host,
        config.port,
        create_app(digest),
        server_class=ThreadedServer,
        handler_class=QuietHandler,
    )
    scheduler = NotificationScheduler(digest)
    stopped = threading.Event()
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, lambda *_: stopped.set())
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    scheduler.start()
    logging.info("Notification service started; schedules use subscriber local time")
    try:
        while not stopped.wait(1):
            if digest.repo.state("stop_requested") == "1":
                digest.repo.state("stop_requested", "0")
                break
    finally:
        scheduler.stop()
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()
