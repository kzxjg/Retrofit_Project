import json
import os
import subprocess
import sys
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.core.cache import cache
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings

from ..formspec import FIELD_BY_ID, public_spec, validate
from .tests_submission import PRODUCTION_HOSTS, STRONG_KEY, valid_answers
from ..views import UNKNOWN_CLIENT, _is_allowed_origin, _refusal_log, client_ip

ROOT = Path(settings.BASE_DIR)


def production_env(**env):
    clean = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("DJANGO_", "GUNICORN_"))
    }
    return {
        **clean,
        **PRODUCTION_HOSTS,
        "DJANGO_SETTINGS_MODULE": "config.settings",
        "DJANGO_SECRET_KEY": STRONG_KEY,
        **env,
    }


def run_settings(code, **env):
    return subprocess.run(
        [sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True,
        env=production_env(**env),
    )


class RateLimitConfigurationTests(SimpleTestCase):
    """T-01: a zero-period rate must never start and silently disable the limit."""

    def test_zero_period_rates_stop_startup(self):
        for rate in ("30/0m", "30/00s", "30/0h", "30/0d", "30/000m"):
            with self.subTest(rate=rate):
                result = run_settings("import config.settings", DJANGO_RECOMMEND_RATE_LIMIT=rate)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("DJANGO_RECOMMEND_RATE_LIMIT", result.stderr)

    def test_valid_rates_still_load(self):
        for rate in ("30/m", "1/s", "10/5m", "500/h", "1000/d"):
            with self.subTest(rate=rate):
                result = run_settings(
                    "import json, config.settings as s; print(json.dumps(s.RECOMMEND_RATE_LIMIT))",
                    DJANGO_RECOMMEND_RATE_LIMIT=rate,
                )
                self.assertEqual(result.returncode, 0, result.stderr[-500:])
                self.assertEqual(json.loads(result.stdout), rate)


class IPv6RateLimitTests(TestCase):
    """T-04: rotating addresses inside one IPv6 /64 must not reset the allowance."""

    def setUp(self):
        cache.clear()

    def test_client_ip_masks_ipv6_to_the_64_prefix(self):
        request = RequestFactory().post("/", REMOTE_ADDR="2001:db8:1:2:aaaa:bbbb:cccc:dddd")
        self.assertEqual(client_ip(None, request), "2001:db8:1:2::/64")

    def test_client_ip_keeps_ipv4_whole(self):
        request = RequestFactory().post("/", REMOTE_ADDR="198.51.100.7")
        self.assertEqual(client_ip(None, request), "198.51.100.7")

    def test_ipv4_mapped_ipv6_is_normalised_to_ipv4(self):
        request = RequestFactory().post("/", REMOTE_ADDR="::ffff:198.51.100.7")
        self.assertEqual(client_ip(None, request), "198.51.100.7")

    def test_missing_or_unreadable_addresses_share_a_constant_sentinel(self):
        request = RequestFactory().post("/", REMOTE_ADDR="")
        self.assertEqual(client_ip(None, request), UNKNOWN_CLIENT)

    @override_settings(RATELIMIT_ENABLE=True, RECOMMEND_RATE_LIMIT="2/m")
    def test_rotating_within_one_64_does_not_reset_the_allowance(self):
        body = json.dumps({"answers": valid_answers()})
        post = lambda ip: self.client.post(
            "/api/recommend", data=body, content_type="application/json", REMOTE_ADDR=ip
        ).status_code
        self.assertEqual(post("2001:db8:1:2::1"), 200)
        self.assertEqual(post("2001:db8:1:2::2"), 200)
        self.assertEqual(post("2001:db8:1:2::3"), 429)
        # A different /64 is a different visitor.
        self.assertEqual(post("2001:db8:1:3::1"), 200)


class QuotaBurnTests(TestCase):
    """T-05: cheap rejections must happen before the counter is incremented."""

    def setUp(self):
        cache.clear()

    @override_settings(RATELIMIT_ENABLE=True, RECOMMEND_RATE_LIMIT="2/m")
    def test_non_json_posts_do_not_consume_a_visitors_quota(self):
        for _ in range(10):
            response = self.client.post("/api/recommend", data="{}", content_type="text/plain")
            self.assertEqual(response.status_code, 415)
        for _ in range(2):
            response = self.client.post(
                "/api/recommend", data={"answers": valid_answers()}, content_type="application/json"
            )
            self.assertEqual(response.status_code, 200)
        response = self.client.post(
            "/api/recommend", data={"answers": valid_answers()}, content_type="application/json"
        )
        self.assertEqual(response.status_code, 429)

    @override_settings(RATELIMIT_ENABLE=True, RECOMMEND_RATE_LIMIT="2/m")
    def test_a_forged_forwarded_for_buys_nothing(self):
        # N-02: the header is ignored, so every request is one client.
        codes = [
            self.client.post(
                "/api/recommend", data={"answers": valid_answers()}, content_type="application/json",
                HTTP_X_FORWARDED_FOR=f"10.0.0.{i}, 1.1.1.1",
            ).status_code
            for i in range(4)
        ]
        self.assertEqual(codes, [200, 200, 429, 429])

    @override_settings(RATELIMIT_ENABLE=True, RECOMMEND_RATE_LIMIT="2/m")
    def test_malformed_json_is_counted(self):
        # N-03: a JSON post cannot come from a third-party page, so it is counted before the
        # body is read. Otherwise large or malformed bodies would be unlimited free work.
        for _ in range(2):
            self.assertEqual(
                self.client.post("/api/recommend", data="{bad", content_type="application/json").status_code,
                422,
            )
        for body in ("{bad", '{"answers": [1, 2]}'):
            self.assertEqual(
                self.client.post("/api/recommend", data=body, content_type="application/json").status_code,
                429,
            )
        self.assertEqual(
            self.client.post(
                "/api/recommend", data={"answers": valid_answers()}, content_type="application/json"
            ).status_code,
            429,
        )

    @override_settings(RATELIMIT_ENABLE=True, RECOMMEND_RATE_LIMIT="2/m")
    def test_a_client_over_the_limit_does_not_get_its_body_read(self):
        for _ in range(2):
            self.client.post("/api/recommend", data="{}", content_type="application/json")
        with mock.patch("app.views.json.loads") as loads:
            response = self.client.post("/api/recommend", data="{}", content_type="application/json")
        self.assertEqual(response.status_code, 429)
        loads.assert_not_called()

    @override_settings(RATELIMIT_ENABLE=True, RECOMMEND_RATE_LIMIT="2/m")
    def test_cross_site_origin_and_fetch_metadata_are_refused_before_counting(self):
        body = json.dumps({"answers": valid_answers()})
        for headers in (
            {"HTTP_ORIGIN": "https://evil.example"},
            {"HTTP_SEC_FETCH_SITE": "cross-site"},
        ):
            with self.subTest(headers=headers):
                response = self.client.post(
                    "/api/recommend", data=body, content_type="application/json", **headers
                )
                self.assertEqual(response.status_code, 403)
        for _ in range(2):
            self.assertEqual(
                self.client.post("/api/recommend", data=body, content_type="application/json").status_code,
                200,
            )
        self.assertEqual(
            self.client.post("/api/recommend", data=body, content_type="application/json").status_code,
            429,
        )

    @override_settings(RATELIMIT_ENABLE=False, ALLOWED_HOSTS=["retrofit.example.com"])
    def test_an_invalid_host_with_an_origin_is_refused_not_crashed(self):
        response = self.client.post(
            "/api/recommend", data={"answers": valid_answers()}, content_type="application/json",
            HTTP_HOST="evil.example", HTTP_ORIGIN="http://evil.example",
        )
        self.assertEqual(response.status_code, 400)  # host check, before the view

    @override_settings(ALLOWED_HOSTS=["retrofit.example.com"])
    def test_the_origin_helper_treats_a_disallowed_host_as_cross_site(self):
        request = RequestFactory().post(
            "/api/recommend", HTTP_HOST="evil.example", HTTP_ORIGIN="http://evil.example"
        )
        self.assertFalse(_is_allowed_origin(request))

    def test_an_origin_that_cannot_be_parsed_is_refused_not_crashed(self):
        # urlparse() raises ValueError on these; uncaught, each was a 500 with a
        # traceback in the log, ahead of the rate limit.
        for origin in ("http://[", "http://[::1", "https://[zz]", "http://a]b"):
            with self.subTest(origin=origin):
                response = self.client.post(
                    "/api/recommend", data={"answers": valid_answers()},
                    content_type="application/json", HTTP_ORIGIN=origin,
                )
                self.assertEqual(response.status_code, 403)

    @override_settings(RATELIMIT_ENABLE=False)
    def test_same_origin_requests_are_accepted(self):
        response = self.client.post(
            "/api/recommend", data={"answers": valid_answers()}, content_type="application/json",
            HTTP_ORIGIN="http://testserver",
        )
        self.assertEqual(response.status_code, 200)


class RefusalLoggingTests(TestCase):
    """N-05: a refusal must say which client was refused, without flooding the log."""

    def setUp(self):
        cache.clear()
        _refusal_log.clear()

    def post(self, **headers):
        return self.client.post(
            "/api/recommend", data={"answers": valid_answers()}, content_type="application/json",
            REMOTE_ADDR="203.0.113.9", **headers,
        )

    @override_settings(RATELIMIT_ENABLE=True, RECOMMEND_RATE_LIMIT="2/5m")
    def test_a_429_names_the_client_once_and_says_when_to_retry(self):
        self.post(), self.post()
        with self.assertLogs("app.views", level="WARNING") as logs:
            responses = [self.post() for _ in range(5)]
        self.assertEqual({r.status_code for r in responses}, {429})
        self.assertEqual(responses[0]["Retry-After"], "300")
        self.assertEqual(len(logs.output), 1)  # five refusals, one line
        self.assertIn("reason=rate-limit client=203.0.113.9", logs.output[0])

    def test_a_cross_site_refusal_names_the_client_but_not_the_origin(self):
        with self.assertLogs("app.views", level="WARNING") as logs:
            response = self.post(HTTP_ORIGIN="https://evil.example")
        self.assertEqual(response.status_code, 403)
        self.assertIn("reason=cross-site client=203.0.113.9", logs.output[0])
        self.assertNotIn("evil", logs.output[0])  # nothing the sender wrote reaches the log


class SupplyChainTests(SimpleTestCase):
    """T-08: the base image and the Python packages must be pinned."""

    def test_base_image_is_pinned_by_digest(self):
        dockerfile = (ROOT / "Dockerfile").read_text()
        self.assertRegex(dockerfile, r"FROM python:[^\s]+@sha256:[0-9a-f]{64}")

    def test_runtime_requirements_are_hash_locked(self):
        requirements = (ROOT / "requirements.txt").read_text()
        self.assertIn("--hash=sha256:", requirements)
        self.assertIn("--require-hashes", (ROOT / "Dockerfile").read_text())


class SpecImmutabilityTests(SimpleTestCase):
    """T-10: per-request data must not leak through the shared form definition."""

    def test_public_spec_is_a_deep_copy(self):
        first = public_spec()
        first["sections"][0]["fields"][0]["label"] = "tampered"
        first["sections"][0]["fields"][0]["options"] = ["tampered"]
        second = public_spec()
        self.assertNotEqual(second["sections"][0]["fields"][0]["label"], "tampered")
        self.assertNotEqual(second["sections"][0]["fields"][0].get("options"), ["tampered"])

    def test_year_rollover_does_not_mutate_the_shared_field(self):
        from datetime import date
        from unittest import mock

        class NextYear(date):
            @classmethod
            def today(cls):
                return date(date.today().year + 1, 1, 1)

        original = FIELD_BY_ID["year_built"]["max"]
        with mock.patch("app.formspec.date", NextYear):
            validate({**valid_answers(), "year_built": date.today().year + 1})
            self.assertEqual(FIELD_BY_ID["year_built"]["max"], original)
            spec = public_spec()
            year = next(
                field for section in spec["sections"] for field in section["fields"]
                if field["id"] == "year_built"
            )
            self.assertEqual(year["max"], date.today().year + 1)


class DebugGuardTests(SimpleTestCase):
    """T-11: DEBUG=1 must not silently remove every production guard in the container."""

    def test_debug_is_refused_inside_the_image(self):
        # N-06: the Dockerfile sets the marker.
        self.assertIn("DJANGO_IN_CONTAINER=1", (ROOT / "Dockerfile").read_text())
        result = run_settings("import config.settings", DJANGO_DEBUG="1", DJANGO_IN_CONTAINER="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("DJANGO_DEBUG=1 is refused", result.stderr)

    def test_the_container_marker_does_not_affect_production_mode(self):
        result = run_settings(
            "import json, config.settings as s; print(json.dumps(s.DEBUG))", DJANGO_IN_CONTAINER="1"
        )
        self.assertEqual(result.returncode, 0, result.stderr[-500:])
        self.assertFalse(json.loads(result.stdout))

    def test_debug_can_be_opted_into_explicitly_for_a_debug_task(self):
        result = run_settings(
            "import json, config.settings as s; print(json.dumps(s.DEBUG))",
            DJANGO_DEBUG="1",
            DJANGO_IN_CONTAINER="1",
            DJANGO_ALLOW_DEBUG_IN_CONTAINER="1",
        )
        self.assertEqual(result.returncode, 0, result.stderr[-500:])
        self.assertTrue(json.loads(result.stdout))

    def test_debug_is_still_allowed_outside_a_container(self):
        result = run_settings("import json, config.settings as s; print(json.dumps(s.DEBUG))", DJANGO_DEBUG="1")
        self.assertEqual(result.returncode, 0, result.stderr[-500:])
        self.assertTrue(json.loads(result.stdout))


class UnusedFrameworkSurfaceTests(SimpleTestCase):
    def test_unused_apps_and_middleware_are_gone(self):
        for app in (
            "django.contrib.auth",
            "django.contrib.contenttypes",
            "django.contrib.sessions",
            "django.contrib.messages",
        ):
            self.assertNotIn(app, settings.INSTALLED_APPS)
        for middleware in (
            "django.contrib.sessions.middleware.SessionMiddleware",
            "django.contrib.auth.middleware.AuthenticationMiddleware",
            "django.contrib.messages.middleware.MessageMiddleware",
        ):
            self.assertNotIn(middleware, settings.MIDDLEWARE)

    def test_no_session_or_auth_cookie_is_set(self):
        response = self.client.get("/api/form-spec")
        self.assertNotIn("sessionid", response.cookies)
        self.assertNotIn("csrftoken", response.cookies)


class PersonalDataTests(TestCase):
    @override_settings(RATELIMIT_ENABLE=False)
    def test_the_report_does_not_echo_the_postal_code(self):
        response = self.client.post(
            "/api/recommend", data={"answers": valid_answers()}, content_type="application/json"
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("N9A", response.content.decode())

    @override_settings(RATELIMIT_ENABLE=False)
    def test_a_refused_answer_does_not_log_it(self):
        with self.assertNoLogs("app.views", level="INFO"):
            self.client.post(
                "/api/recommend", data={"answers": {**valid_answers(), "floor_area": 1}},
                content_type="application/json",
            )
