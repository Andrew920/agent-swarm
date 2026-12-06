"""OpenAI Responses endpoint for kagent's Codex harness, served from a copied ChatGPT login.

Codex inside the actors calls https://<llm host>/v1/responses with the shared swarm key.
This proxy swaps that key for the ChatGPT access token in auth.json and forwards to the
Codex backend. It never refreshes the token: recopy auth.json when it expires.
"""
import base64
import http.client
import json
import os
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

API_KEY = os.environ["API_KEY"]
AUTH_PATH = os.environ.get("AUTH_PATH", "/codex/auth.json")
UPSTREAM_HOST = "chatgpt.com"
UPSTREAM_PREFIX = "/backend-api/codex"
FORWARDED = {"content-type", "accept", "session_id", "conversation_id", "originator", "openai-beta",
             "user-agent", "version", "x-codex-turn-metadata", "content-encoding"}


def credentials():
    with open(AUTH_PATH) as f:
        tokens = json.load(f)["tokens"]
    return tokens["access_token"], tokens["account_id"]


def token_hours_left(token):
    payload = token.split(".")[1]
    payload += "=" * (-len(payload) % 4)
    return (json.loads(base64.urlsafe_b64decode(payload))["exp"] - time.time()) / 3600


class Proxy(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        if self.path == "/healthz":
            token, _ = credentials()
            hours = token_hours_left(token)
            body = json.dumps({"ok": hours > 0, "token_hours_left": round(hours, 1)}).encode()
            self.send_response(200 if hours > 0 else 503)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.forward()

    def do_POST(self):
        self.forward()

    def fail(self, status, message):
        body = json.dumps({"error": {"message": message}}).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def forward(self):
        if self.headers.get("Authorization", "") != f"Bearer {API_KEY}":
            return self.fail(401, "invalid swarm key")
        path = self.path[3:] if self.path.startswith("/v1/") else self.path
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else None
        token, account = credentials()
        headers = {k: v for k, v in self.headers.items() if k.lower() in FORWARDED}
        headers.setdefault("originator", "codex_cli_rs")
        headers.update({"Authorization": f"Bearer {token}", "chatgpt-account-id": account,
                        "Accept-Encoding": "identity", "Host": UPSTREAM_HOST})
        upstream = http.client.HTTPSConnection(UPSTREAM_HOST, timeout=600)
        try:
            upstream.request(self.command, UPSTREAM_PREFIX + path, body=body, headers=headers)
            response = upstream.getresponse()
            if response.status >= 400:
                detail = response.read()
                print(f"{self.command} {path} -> {response.status}: {detail[:500]!r}", flush=True)
                self.send_response(response.status)
                self.send_header("Content-Type", response.getheader("Content-Type", "application/json"))
                self.send_header("Content-Length", str(len(detail)))
                self.end_headers()
                self.wfile.write(detail)
                return
            self.send_response(response.status)
            for key in ("Content-Type", "x-request-id", "openai-model"):
                if response.getheader(key):
                    self.send_header(key, response.getheader(key))
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            while chunk := response.read1(65536):
                self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
                self.wfile.flush()
            self.wfile.write(b"0\r\n\r\n")
            print(f"{self.command} {path} -> {response.status}", flush=True)
        finally:
            upstream.close()

    def log_message(self, *args):
        pass


ThreadingHTTPServer(("0.0.0.0", 8080), Proxy).serve_forever()
