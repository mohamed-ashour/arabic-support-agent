import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from agent.chatwoot import ChatwootAPI, ChatwootError

PUBLIC = "https://support.example.com"


class FakeRails(BaseHTTPRequestHandler):
    seen: list = []

    def log_message(self, *args):
        pass

    def do_GET(self):
        FakeRails.seen.append((self.path, self.headers.get("X-Forwarded-Proto")))
        if self.path.startswith("/rails/active_storage/blobs/redirect/"):
            # Rails builds the disk URL from the request, so it can name any host: only the path counts.
            self.send_response(302)
            self.send_header("Location", PUBLIC + "/rails/active_storage/disk/key/shot.png?sig=1")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif self.path.startswith("/rails/active_storage/disk/"):
            body = b"x" * (50 if "big" not in self.path else 5000)
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()


class FetchAttachmentTest(unittest.TestCase):
    def setUp(self):
        FakeRails.seen = []
        server = ThreadingHTTPServer(("127.0.0.1", 0), FakeRails)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.api = ChatwootAPI(f"http://127.0.0.1:{server.server_address[1]}", 4, "bot", "reader")

    def test_the_public_blob_url_is_fetched_from_rails_on_the_internal_address(self):
        data = self.api.fetch_attachment(PUBLIC + "/rails/active_storage/blobs/redirect/abc/shot.png", max_bytes=100)
        self.assertEqual(data, b"x" * 50)
        self.assertEqual(FakeRails.seen, [("/rails/active_storage/blobs/redirect/abc/shot.png", "https"),
                                          ("/rails/active_storage/disk/key/shot.png?sig=1", "https")])

    def test_a_url_outside_active_storage_is_refused_without_a_request(self):
        for url in ("http://169.254.169.254/computeMetadata/v1/", PUBLIC + "/api/v1/accounts/4/contacts",
                    "file:///etc/passwd", ""):
            with self.assertRaises(ChatwootError):
                self.api.fetch_attachment(url, max_bytes=100)
        self.assertEqual(FakeRails.seen, [])

    def test_a_body_over_the_limit_is_refused(self):
        with self.assertRaises(ChatwootError):
            self.api.fetch_attachment(PUBLIC + "/rails/active_storage/disk/big/shot.png", max_bytes=100)


if __name__ == "__main__":
    unittest.main()
