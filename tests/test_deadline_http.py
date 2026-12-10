"""通过本地真实 HTTP 连接验证空行保活、截止时间和断开。"""

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread
from time import monotonic, sleep
from unittest import TestCase

import httpx

from runtime.llm import ModelCallError, OpenAIChatModel
from tests.test_llm_runtime import CONFIG, MESSAGES


class DeadlineHTTPTest(TestCase):
    def serve(self, *, heartbeat_count):
        disconnected = Event()
        requests = []
        completion = json.dumps({
            "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "completed"}}],
        }).encode()

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format, *args):
                pass

            def do_POST(self):
                requests.append(self.path)
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                try:
                    for _ in range(heartbeat_count):
                        self.wfile.write(b"1\r\n\n\r\n")
                        self.wfile.flush()
                        sleep(0.2)
                    self.wfile.write(f"{len(completion):x}\r\n".encode() + completion + b"\r\n0\r\n\r\n")
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    self.close_connection = True
                    disconnected.set()

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        worker.start()

        def stop_server():
            server.shutdown()
            worker.join()
            server.server_close()

        self.addCleanup(stop_server)
        return f"http://127.0.0.1:{server.server_port}", disconnected, requests

    def test_sdk_aborts_keepalive_stream_and_does_not_retry(self):
        url, disconnected, requests = self.serve(heartbeat_count=12)
        model = OpenAIChatModel(config=dict(CONFIG, LLM_BASE_URL=url))
        started = monotonic()
        with self.assertRaises(ModelCallError) as caught:
            model(MESSAGES, deadline=started + 1)
        self.assertLess(monotonic() - started, 1.5)
        self.assertEqual(caught.exception.code, "timeout")
        self.assertEqual(model.last_transport.error_codes, ["timeout"])
        self.assertEqual(model.last_transport.attempt_count, 1)
        self.assertTrue(disconnected.wait(1), "服务端未观察到客户端断开")
        self.assertEqual(requests, ["/chat/completions"])

    def test_ordinary_read_timeout_renews_on_each_heartbeat(self):
        url, disconnected, _ = self.serve(heartbeat_count=10)
        with httpx.Client(timeout=0.65, trust_env=False) as client:
            started = monotonic()
            response = client.post(f"{url}/chat/completions", json={})
            elapsed = monotonic() - started
        self.assertGreaterEqual(elapsed, 1.8)
        self.assertEqual(response.json()["choices"][0]["message"]["content"], "completed")
        self.assertFalse(disconnected.is_set())

    def test_normal_sdk_response_passes_through(self):
        url, _, requests = self.serve(heartbeat_count=0)
        model = OpenAIChatModel(config=dict(CONFIG, LLM_BASE_URL=url))
        self.assertEqual(model(MESSAGES, deadline=monotonic() + 2), "completed")
        self.assertEqual(model.last_transport.error_codes, [None])
        self.assertEqual(requests, ["/chat/completions"])
