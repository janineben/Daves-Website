"""Run an isolated Studio on this computer. Hosted instances use studio.server:from_env."""

import argparse
from pathlib import Path
from socketserver import ThreadingMixIn
import tempfile
from wsgiref.simple_server import make_server, WSGIRequestHandler, WSGIServer

from .server import SITE, Studio


class LocalServer(ThreadingMixIn, WSGIServer):
    daemon_threads = True


class LocalHandler(WSGIRequestHandler):
    def log_request(self, code="-", size="-"):
        pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--demo", action="store_true", required=True,
                        help="Use loopback-only sign-in and local publication.")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--data-dir", type=Path,
                        help="Optional private folder to resume a local Studio on restart.")
    args = parser.parse_args()
    directory = (args.data_dir or Path(tempfile.mkdtemp(prefix="dave-studio-"))).resolve()
    if directory.is_relative_to(SITE):
        parser.error("Keep the Studio data directory outside the website repository.")
    origin = f"http://127.0.0.1:{args.port}"
    app = Studio({"origin": origin, "directory": directory, "demo": True, "mode": "local"})
    with make_server("127.0.0.1", args.port, app, LocalServer, LocalHandler) as server:
        print(f"Studio ready at {origin}/studio/ (local publication only)", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
