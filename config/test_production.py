"""Tests for running in production mode: the container's health check, logging,
gunicorn and the container image.

Settings are read once when Python starts, so the production cases run a fresh
interpreter with production environment variables, as a real container would."""

import json
import os
import runpy
import subprocess
import sys
import textwrap
from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase

from app.tests.tests_submission import STRONG_KEY, valid_answers

ROOT = Path(settings.BASE_DIR)
SITE = "retrofit.example.com"
PRODUCTION = {
    "DJANGO_SECRET_KEY": STRONG_KEY,
    "DJANGO_ALLOWED_HOSTS": SITE,
    "DJANGO_CSRF_TRUSTED_ORIGINS": f"https://{SITE}",
}

# Runs in the fresh interpreter. Sends each request in REQUESTS, prints one JSON
# line per answer, then prints what the app logged.
REQUEST_SCRIPT = textwrap.dedent("""
    import io, json, logging, os, sys
    sys.path.insert(0, os.getcwd())
    os.environ["DJANGO_SETTINGS_MODULE"] = "config.settings"
    import django
    django.setup()
    from django.test import Client
    captured = io.StringIO()
    logging.getHandlerByName("console").setStream(captured)
    from unittest import mock
    results = []
    for req in json.loads(sys.argv[1]):
        client = Client(raise_request_exception=False, enforce_csrf_checks=True)
        headers = {"HTTP_HOST": req["host"], "secure": bool(req.get("https"))}
        patches = [mock.patch(req["break"], side_effect=RuntimeError("deliberate failure"))] if req.get("break") else []
        for p in patches: p.start()
        if req["method"] == "post":
            r = client.post(req["path"], data=req["body"], content_type="application/json",
                            HTTP_ORIGIN="https://" + req["host"], **headers)
        else:
            r = getattr(client, req["method"])(req["path"], **headers)
        for p in patches: p.stop()
        results.append({"status": r.status_code, "location": r.get("Location", ""),
                        "headers": {k: r.get(k, "") for k in ("X-Frame-Options", "Content-Security-Policy",
                                                              "X-Content-Type-Options")},
                        "body": r.content.decode()[:200]})
    print(json.dumps({"results": results, "log": captured.getvalue()}))
""")


def run_production(requests, **env):
    clean = {k: v for k, v in os.environ.items() if not k.startswith(("DJANGO_", "GUNICORN_"))}
    result = subprocess.run(
        [sys.executable, "-c", REQUEST_SCRIPT, json.dumps(requests)],
        cwd=ROOT, capture_output=True, text=True, env={**clean, **PRODUCTION, **env},
    )
    if result.returncode != 0:
        raise AssertionError(result.stderr[-2000:])
    return json.loads(result.stdout.strip().splitlines()[-1])


def get(path, host=SITE, https=False, method="get"):
    return {"method": method, "path": path, "host": host, "https": https}


class HealthCheckTests(SimpleTestCase):
    """What the container's health check and a visitor send, against the real production settings."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.cases = {
            "check at localhost": get("/api/health", host="127.0.0.1"),
            "check head": get("/api/health", host="127.0.0.1", method="head"),
            "check with site name": get("/api/health"),
            "spec at localhost": get("/api/form-spec", host="127.0.0.1", https=True),
            "health with slash at localhost": get("/api/health/", host="127.0.0.1"),
            "delete health at localhost": get("/api/health", host="127.0.0.1", method="delete"),
            "spec over http": get("/api/form-spec"),
            "spec over https": get("/api/form-spec", https=True),
            "recommend": {**get("/api/recommend", https=True, method="post"),
                          "body": json.dumps({"answers": valid_answers()})},
        }
        cls.out = run_production(list(cls.cases.values()))
        cls.by_name = dict(zip(cls.cases, cls.out["results"]))

    def test_health_check_answers_at_any_host_over_http(self):
        r = self.by_name["check at localhost"]
        self.assertEqual(r["status"], 200)
        self.assertEqual(json.loads(r["body"]), {"status": "ok"})
        self.assertEqual(self.by_name["check head"]["status"], 200)
        self.assertEqual(self.by_name["check with site name"]["status"], 200)  # not redirected to https

    def test_health_check_still_carries_the_security_headers(self):
        headers = self.by_name["check at localhost"]["headers"]
        self.assertEqual(headers["X-Frame-Options"], "DENY")
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertIn("default-src 'none'", headers["Content-Security-Policy"])

    def test_only_the_health_check_skips_the_host_check(self):
        self.assertEqual(self.by_name["spec at localhost"]["status"], 400)
        self.assertEqual(self.by_name["health with slash at localhost"]["status"], 400)
        self.assertEqual(self.by_name["delete health at localhost"]["status"], 400)

    def test_everything_else_is_redirected_to_https(self):
        r = self.by_name["spec over http"]
        self.assertEqual(r["status"], 301)
        self.assertEqual(r["location"], f"https://{SITE}/api/form-spec")

    def test_a_visit_over_https_works_end_to_end(self):
        self.assertEqual(self.by_name["spec over https"]["status"], 200)
        r = self.by_name["recommend"]
        self.assertEqual(r["status"], 200, r["body"])
        self.assertTrue(r["body"].startswith('{"archetype"'), r["body"])

    def test_each_recommendation_is_logged_without_the_answers(self):
        log = self.out["log"]
        self.assertIn("INFO app.views recommendation top=", log)
        self.assertNotIn("N9A", log)  # the sample postal code


class ProductionLoggingTests(SimpleTestCase):
    def test_a_crash_is_logged_with_its_traceback(self):
        out = run_production([{**get("/api/recommend", https=True, method="post"),
                               "body": json.dumps({"answers": valid_answers()}),
                               "break": "app.views.build_report"}])
        self.assertEqual(out["results"][0]["status"], 500)
        self.assertIn("ERROR django.request Internal Server Error: /api/recommend", out["log"])
        self.assertIn("Traceback", out["log"])
        self.assertIn("RuntimeError: deliberate failure", out["log"])

    def test_the_log_level_can_be_raised_to_keep_only_problems(self):
        out = run_production([{**get("/api/recommend", https=True, method="post"),
                               "body": json.dumps({"answers": valid_answers()})}], DJANGO_LOG_LEVEL="warning")
        self.assertEqual(out["results"][0]["status"], 200)
        self.assertNotIn("recommendation top=", out["log"])

    def test_an_unknown_log_level_stops_startup(self):
        with self.assertRaisesMessage(AssertionError, "DJANGO_LOG_LEVEL"):
            run_production([], DJANGO_LOG_LEVEL="loud")


class GunicornConfigTests(SimpleTestCase):
    def load(self, **env):
        names = ("PORT", "GUNICORN_WORKERS", "GUNICORN_THREADS", "GUNICORN_TIMEOUT")
        saved = {name: os.environ.pop(name, None) for name in names}
        os.environ.update(env)
        try:
            return runpy.run_path(str(ROOT / "gunicorn.conf.py"))
        finally:
            for name in names:
                os.environ.pop(name, None)
                if saved[name] is not None:
                    os.environ[name] = saved[name]

    def test_defaults_listen_on_8000_and_log_to_stdout(self):
        conf = self.load()
        self.assertEqual(conf["bind"], "0.0.0.0:8000")
        self.assertEqual((conf["workers"], conf["timeout"]), (3, 30))
        # Threaded, so one stalled connection cannot hold a whole worker.
        self.assertEqual((conf["worker_class"], conf["threads"]), ("gthread", 8))
        self.assertEqual((conf["accesslog"], conf["errorlog"]), ("-", "-"))

    def test_port_and_workers_can_be_set(self):
        conf = self.load(PORT="9000", GUNICORN_WORKERS="5", GUNICORN_TIMEOUT="60")
        self.assertEqual((conf["bind"], conf["workers"], conf["timeout"]), ("0.0.0.0:9000", 5, 60))

    def test_bad_numbers_stop_startup(self):
        for env in ({"PORT": "abc"}, {"GUNICORN_WORKERS": "0"}, {"GUNICORN_WORKERS": "-2"},
                    {"GUNICORN_TIMEOUT": "1.5"}, {"GUNICORN_WORKERS": "²"}):
            with self.subTest(env=env), self.assertRaises(SystemExit):
                self.load(**env)


class ContainerImageTests(SimpleTestCase):
    """The Dockerfile cannot be built here, so check what it promises."""

    dockerfile = (ROOT / "Dockerfile").read_text()
    dockerignore = (ROOT / ".dockerignore").read_text().splitlines()

    def test_secrets_and_local_files_never_enter_the_image(self):
        rules = [line.strip() for line in self.dockerignore if line.strip() and not line.startswith("#")]
        self.assertEqual(rules[0], "*")  # everything is excluded unless listed
        allowed = [rule[1:] for rule in rules if rule.startswith("!")]
        for name in allowed:
            self.assertFalse(name.startswith((".env", ".venv", "db.sqlite3", "frontend")), name)

    def test_every_file_the_image_copies_exists_and_is_allowed_in(self):
        allowed = {line[1:].rstrip("/") for line in self.dockerignore if line.startswith("!")}
        for line in self.dockerfile.splitlines():
            if line.startswith("COPY "):
                for source in line.split()[1:-1]:
                    with self.subTest(source=source):
                        self.assertTrue((ROOT / source).exists())
                        self.assertIn(source.rstrip("/"), allowed)

    def test_the_image_runs_gunicorn_as_a_normal_user_in_production_mode(self):
        self.assertIn('CMD ["gunicorn", "config.wsgi"]', self.dockerfile)
        self.assertRegex(self.dockerfile, r"\nUSER app\n")
        self.assertIn("DJANGO_DEBUG=0", self.dockerfile)

    def test_runtime_packages_are_pinned_and_hash_locked(self):
        text = (ROOT / "requirements.txt").read_text()
        lines = text.splitlines()
        for package in ("gunicorn", "Django", "django-ratelimit"):
            with self.subTest(package=package):
                self.assertTrue(any(line.startswith(f"{package}==") for line in lines))
        self.assertIn("--hash=sha256:", text)
        self.assertIn("--require-hashes", self.dockerfile)

    def test_the_base_image_is_pinned(self):
        self.assertRegex(self.dockerfile, r"FROM python:[^\s]+@sha256:[0-9a-f]{64}")
