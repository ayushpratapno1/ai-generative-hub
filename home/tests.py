import threading
from unittest.mock import MagicMock, patch

from django.core.cache import cache
from django.test import Client, RequestFactory, TestCase
from django.urls import reverse

from home import views


class _DummySession(dict):
    """Thread-safe in-memory session stand-in for concurrent RequestFactory unit tests."""

    def __init__(self, session_key=None, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.session_key = session_key


class ChatAPIProtectionTests(TestCase):
    """Verify concurrency locking, validation, and rate limits on chat endpoints."""

    def setUp(self):
        cache.clear()
        self.client = Client()

    def tearDown(self):
        cache.clear()

    def test_chat_view_initializes_session(self):
        response = self.client.get(reverse("chat"))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(self.client.session.session_key)

    def test_empty_and_oversized_prompts_rejected(self):
        self.client.get(reverse("chat"))

        empty_resp = self.client.post(reverse("chatAPI"), {"prompt": "   "})
        self.assertEqual(empty_resp.status_code, 400)

        long_resp = self.client.post(
            reverse("chatAPI"),
            {"prompt": "a" * (views.MAX_PROMPT_LENGTH + 1)},
        )
        self.assertEqual(long_resp.status_code, 400)

    def test_concurrent_requests_from_same_session_are_blocked(self):
        factory = RequestFactory()
        started = threading.Event()
        release = threading.Event()

        def slow_send_message(_prompt):
            started.set()
            release.wait(timeout=5)
            resp = MagicMock()
            resp.text = "Hello from AI"
            return resp

        fake_chat = MagicMock()
        fake_chat.send_message.side_effect = slow_send_message
        fake_chat.get_history.return_value = []
        fake_client = MagicMock()
        fake_client.chats.create.return_value = fake_chat

        req1 = factory.post("/api", {"prompt": "msg first"}, HTTP_X_FORWARDED_FOR="10.0.0.1")
        req1.session = _DummySession(session_key="shared-session-xyz")
        req1.COOKIES["csrftoken"] = "csrf-abc"

        # Second request shares session & csrf even if forwarded IP differs
        req2 = factory.post("/api", {"prompt": "msg second"}, HTTP_X_FORWARDED_FOR="10.0.0.2")
        req2.session = _DummySession(session_key="shared-session-xyz")
        req2.COOKIES["csrftoken"] = "csrf-abc"

        results = {}

        with self.settings(DEBUG=False):
            with patch("home.views.genai.Client", return_value=fake_client):
                t1 = threading.Thread(target=lambda: results.__setitem__("first", views.chatAPI(req1)))
                t1.start()
                self.assertTrue(started.wait(timeout=3))

                t2 = threading.Thread(target=lambda: results.__setitem__("second", views.chatAPI(req2)))
                t2.start()
                t2.join(timeout=3)

                release.set()
                t1.join(timeout=3)

        self.assertEqual(results["first"].status_code, 200)
        self.assertEqual(results["second"].status_code, 429)
        self.assertEqual(fake_chat.send_message.call_count, 1)

        # After first finishes, lock is released and a new sequential message succeeds immediately
        with patch("home.views.genai.Client", return_value=fake_client):
            self.client.get(reverse("chat"))
            follow_up = self.client.post(reverse("chatAPI"), {"prompt": "after completion"})
        self.assertEqual(follow_up.status_code, 200)

    def test_concurrent_script_spoofing_header_on_localhost_is_blocked(self):
        factory = RequestFactory()
        started = threading.Event()
        release = threading.Event()

        def slow_send(_prompt):
            started.set()
            release.wait(timeout=5)
            resp = MagicMock()
            resp.text = "ok"
            return resp

        fake_chat = MagicMock()
        fake_chat.send_message.side_effect = slow_send
        fake_chat.get_history.return_value = []
        fake_client = MagicMock()
        fake_client.chats.create.return_value = fake_chat

        req1 = factory.post("/api", {"prompt": "script 1"}, HTTP_X_FORWARDED_FOR="1.1.1.1")
        req1.session = _DummySession(session_key="sess-1")
        req2 = factory.post("/api", {"prompt": "script 2"}, HTTP_X_FORWARDED_FOR="2.2.2.2")
        req2.session = _DummySession(session_key="sess-2")

        results = {}
        with self.settings(DEBUG=True):
            with patch("home.views.genai.Client", return_value=fake_client):
                t1 = threading.Thread(target=lambda: results.__setitem__("r1", views.chatAPI(req1)))
                t1.start()
                self.assertTrue(started.wait(timeout=3))

                t2 = threading.Thread(target=lambda: results.__setitem__("r2", views.chatAPI(req2)))
                t2.start()
                t2.join(timeout=3)

                release.set()
                t1.join(timeout=3)

        self.assertEqual(results["r1"].status_code, 200)
        self.assertEqual(results["r2"].status_code, 429)
        self.assertEqual(fake_chat.send_message.call_count, 1)

    def test_lock_released_when_model_call_fails(self):
        self.client.get(reverse("chat"))

        fake_client = MagicMock()
        fake_client.chats.create.side_effect = RuntimeError("API failure")

        with patch("home.views.genai.Client", return_value=fake_client):
            err_resp = self.client.post(reverse("chatAPI"), {"prompt": "trigger failure"})
        self.assertEqual(err_resp.status_code, 500)

        # Next request must NOT stay locked after an exception
        fake_chat = MagicMock()
        ok_reply = MagicMock()
        ok_reply.text = "Recovered"
        fake_chat.send_message.return_value = ok_reply
        fake_chat.get_history.return_value = []
        fake_ok_client = MagicMock()
        fake_ok_client.chats.create.return_value = fake_chat

        with patch("home.views.genai.Client", return_value=fake_ok_client):
            ok_resp = self.client.post(reverse("chatAPI"), {"prompt": "retry now"})
        self.assertEqual(ok_resp.status_code, 200)

    def test_sequential_script_flood_hits_rate_limit(self):
        self.client.get(reverse("chat"))

        fake_chat = MagicMock()
        reply = MagicMock()
        reply.text = "ok"
        fake_chat.send_message.return_value = reply
        fake_chat.get_history.return_value = []
        fake_client = MagicMock()
        fake_client.chats.create.return_value = fake_chat

        with patch("home.views.genai.Client", return_value=fake_client):
            for i in range(views.RATE_LIMIT_MAX_REQUESTS):
                resp = self.client.post(reverse("chatAPI"), {"prompt": f"hello {i}"})
                self.assertEqual(resp.status_code, 200)

            blocked = self.client.post(reverse("chatAPI"), {"prompt": "spam"})
            self.assertEqual(blocked.status_code, 429)

    def test_distinct_forwarded_ips_work_concurrently_in_production(self):
        factory = RequestFactory()
        started = threading.Event()
        release = threading.Event()

        def slow_send(_prompt):
            started.set()
            release.wait(timeout=5)
            resp = MagicMock()
            resp.text = "ok"
            return resp

        fake_chat = MagicMock()
        fake_chat.send_message.side_effect = slow_send
        fake_chat.get_history.return_value = []
        fake_client = MagicMock()
        fake_client.chats.create.return_value = fake_chat

        req1 = factory.post("/api", {"prompt": "user 1"}, HTTP_X_FORWARDED_FOR="203.0.113.10")
        req1.session = _DummySession(session_key="prod-sess-1")
        req2 = factory.post("/api", {"prompt": "user 2"}, HTTP_X_FORWARDED_FOR="198.51.100.20")
        req2.session = _DummySession(session_key="prod-sess-2")

        results = {}
        with self.settings(DEBUG=False):
            with patch("home.views.genai.Client", return_value=fake_client):
                t1 = threading.Thread(target=lambda: results.__setitem__("r1", views.chatAPI(req1)))
                t1.start()
                self.assertTrue(started.wait(timeout=3))

                t2 = threading.Thread(target=lambda: results.__setitem__("r2", views.chatAPI(req2)))
                t2.start()
                release.set()
                t2.join(timeout=3)
                t1.join(timeout=3)

        self.assertEqual(results["r1"].status_code, 200)
        self.assertEqual(results["r2"].status_code, 200)
