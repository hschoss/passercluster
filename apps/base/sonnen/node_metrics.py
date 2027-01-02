"""Expose only aggregate host CPU counters for a node-local monitor pod."""
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


def read_cpu(path: Path) -> list[int]:
    with path.open(encoding='ascii') as f:
        fields = f.readline().split()
    if len(fields) < 9 or fields[0] != 'cpu':
        raise ValueError('invalid aggregate CPU counters')
    counters = [int(x) for x in fields[1:9]]
    if any(x < 0 for x in counters):
        raise ValueError('negative CPU counter')
    return counters


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != '/cpu':
            self.send_error(404)
            return
        try:
            data = {'node': os.environ['NODE_NAME'], 'cpu': read_cpu(Path('/proc/stat'))}
            payload = json.dumps(data).encode()
        except (OSError, ValueError, KeyError):
            self.send_error(503)
            return
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, fmt, *args):
        pass


def main():
    ThreadingHTTPServer(('0.0.0.0', 9827), Handler).serve_forever()


if __name__ == '__main__':
    main()
