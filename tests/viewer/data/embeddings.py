"""An invented vector service on loopback, shared by the API and browser checks."""

import json
from collections.abc import Generator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread

MODEL = "text-embedding-3-large"


class Gateway(list[str]):
    fail = False


@contextmanager
def gateway(
    folder: Path, *, model: str = MODEL, dimensions: int = 1024, price: str = "0.13"
) -> Generator[Gateway]:
    """Accept only the agreed request shape, with no credentials or item metadata."""
    received = Gateway()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            texts = body["input"]
            assert self.path == "/v1/embeddings" and "Authorization" not in self.headers
            assert body == {"model": model, "dimensions": dimensions, "input": texts}
            received.extend(texts)
            self.send_response(503 if received.fail else 200)
            self.end_headers()
            data = []
            for i, text in enumerate(texts):
                vehicle = "vehicle" in text or "car" in text
                vector = [1, 0] if vehicle else [0, 1]
                data.append({"index": i, "embedding": vector + [0] * (dimensions - 2)})
            self.wfile.write(json.dumps({"data": data[::-1]}).encode())

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        settings = folder / "embedding.json"
        settings.write_text(
            json.dumps(
                {
                    "address": f"http://127.0.0.1:{server.server_port}/v1",
                    "model": model,
                    "dimensions": dimensions,
                    "price_per_million": price,
                    "tokens_per_day": 1000000,
                    "viewer": True,
                }
            )
        )
        settings.chmod(0o600)
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
        worker.start()
        try:
            yield received
        finally:
            server.shutdown()
            worker.join(timeout=5)


def allow(pg):
    """The edit role may insert vectors, reserve costs and change the policy."""
    pg.execute("""GRANT INSERT ON radio.embedding_model,radio.embedding,radio.embedding_send TO example_edit;
        GRANT INSERT,UPDATE(tokens,dollars) ON radio.budget TO example_edit;
        GRANT UPDATE ON radio.embedding_control TO example_edit""")
