"""Minimal HTTP entrypoint so Railway can run perfectclone as a web service."""
import os
from http.server import BaseHTTPRequestHandler, HTTPServer

BODY = b"perfectclone site-cloner is running. Source: https://github.com/eshaangulati123/rea-website (MIT)\n"


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(BODY)))
        self.end_headers()
        self.wfile.write(BODY)


if __name__ == "__main__":
    HTTPServer(("0.0.0.0", int(os.environ.get("PORT", "8080"))), Handler).serve_forever()
