"""A stand-in Ollama server for testing the step 2 LLM panel without a real model.

Usage: python tests/fake_ollama.py [port]    (default 11500)
Then start the wizard with OLLAMA_HOST=http://localhost:11500
It lists two models and answers every review with one proposed change.
"""
import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

GB = 1024 ** 3
TAGS = {"models": [
    {"name": "qwen3:14b", "size": int(9.3 * GB),
     "details": {"family": "qwen3", "parameter_size": "14.8B", "quantization_level": "Q4_K_M"}},
    {"name": "llama3.2:3b", "size": int(2.0 * GB),
     "details": {"family": "llama", "parameter_size": "3.2B", "quantization_level": "Q4_K_M"}}]}
REVIEW = {"changes": [{"table": "Invoices", "kind": "fact",
                       "reason": "Fake runtime: one row per invoice event."},
                      {"table": "Tags", "kind": "dimension", "reason": "Fake runtime: descriptive."},
                      {"table": "Customers", "kind": "fact", "reason": "Fake runtime: a bad idea."}],
          "grain": [{"line": "invoices_line", "choice": "both",
                     "reason": "Fake runtime: keep an invoice-level fact too."}],
          "questions": ["Fake runtime: is Loads one row per trip or per stop?"]}


class Handler(BaseHTTPRequestHandler):
    def _send(self, payload, status=200):
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/api/tags":
            return self._send(TAGS)
        if self.path == "/api/ps":
            return self._send({"models": []})
        self._send({"error": "not found"}, 404)

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if self.path == "/api/chat":
            return self._send({"message": {"role": "assistant", "content": json.dumps(REVIEW)}})
        self._send({"error": "not found"}, 404)

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 11500
    print(f"fake Ollama on http://localhost:{port}")
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
