"""Security header integration checks; no application database is needed."""
from html.parser import HTMLParser
from pathlib import Path
import re

from django.conf import settings
from django.contrib.auth.models import AnonymousUser
from django.http import HttpResponse
from django.middleware.csp import ContentSecurityPolicyMiddleware
from django.template.loader import render_to_string
from django.test import RequestFactory, SimpleTestCase, override_settings


class ScriptParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.scripts = []
        self.handlers = []

    def handle_starttag(self, tag, attrs):
        if tag == "script":
            self.scripts.append(dict(attrs))
        self.handlers.extend(name for name, _ in attrs if name.startswith("on"))


@override_settings(SECURE_SSL_REDIRECT=False, SECURE_PROXY_SSL_HEADER=None)
class SecurityHeaderTests(SimpleTestCase):
    def assert_authorized_scripts(self, html, policy):
        parser = ScriptParser()
        parser.feed(html)
        self.assertTrue(parser.scripts)
        self.assertEqual(parser.handlers, [])
        nonces = {script.get("nonce") for script in parser.scripts}
        self.assertEqual(len(nonces), 1)
        nonce = nonces.pop()
        self.assertTrue(nonce)
        self.assertIn("'nonce-" + nonce + "'", policy)
        return nonce

    def test_public_pages_enforce_csp_and_keep_existing_headers(self):
        for url in ("/", "/accounts/login/"):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                policy = response.headers["Content-Security-Policy"]
                self.assert_authorized_scripts(response.content.decode(), policy)
                script_policy = next(p for p in policy.split(";") if p.strip().startswith("script-src "))
                self.assertNotIn("unsafe-inline", script_policy)
                self.assertNotIn("unsafe-eval", script_policy)
                self.assertIn("script-src-attr 'none'", policy)
                self.assertIn("object-src 'none'", policy)
                self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
                self.assertEqual(response.headers["X-Frame-Options"], "DENY")
                self.assertEqual(response.headers["Referrer-Policy"], "same-origin")

    def test_nonce_changes_between_requests(self):
        nonces = []
        for _ in range(2):
            response = self.client.get("/")
            nonces.append(self.assert_authorized_scripts(response.content.decode(), response.headers["Content-Security-Policy"]))
        self.assertNotEqual(*nonces)

    @override_settings(SECURE_HSTS_SECONDS=3600)
    def test_hsts_is_only_sent_on_https(self):
        self.assertNotIn("Strict-Transport-Security", self.client.get("/", secure=False).headers)
        self.assertEqual(self.client.get("/", secure=True).headers["Strict-Transport-Security"], "max-age=3600")

    @override_settings(SECURE_SSL_REDIRECT=True)
    def test_https_deployment_redirects_http(self):
        response = self.client.get("/accounts/login/")
        self.assertEqual(response.status_code, 301)
        self.assertEqual(response.headers["Location"], "https://testserver/accounts/login/")

    @override_settings(SECURE_HSTS_SECONDS=3600, SECURE_PROXY_SSL_HEADER=("HTTP_X_FORWARDED_PROTO", "https"))
    def test_trusted_https_proxy_support(self):
        response = self.client.get("/", HTTP_X_FORWARDED_PROTO="https")
        self.assertEqual(response.headers["Strict-Transport-Security"], "max-age=3600")

    def test_forwarded_header_is_not_trusted_by_default(self):
        response = self.client.get("/", HTTP_X_FORWARDED_PROTO="https")
        self.assertNotIn("Strict-Transport-Security", response.headers)

    def test_role_shells_render_with_matching_nonce(self):
        templates = ["student/base_student.html", "teacher/base_teacher.html", "supervisor/base_supervisor.html", "admin/base_admin.html", "superadmin/base_superadmin.html"]
        for template in templates:
            with self.subTest(template=template):
                request = RequestFactory().get("/")
                request.user = AnonymousUser()
                middleware = ContentSecurityPolicyMiddleware(lambda request: HttpResponse())
                middleware.process_request(request)
                html = render_to_string(template, request=request)
                response = middleware.process_response(request, HttpResponse(html))
                self.assert_authorized_scripts(html, response.headers["Content-Security-Policy"])

    def test_templates_do_not_reintroduce_unapproved_inline_scripts(self):
        for path in (Path(settings.BASE_DIR) / "templates").rglob("*.html"):
            source = path.read_text(encoding="utf-8")
            for script in re.findall(r"<script\b[^>]*>", source):
                self.assertIn('nonce="{{ csp_nonce }}"', script, str(path))
            self.assertIsNone(re.search(r"\son[a-z]+\s*=", source), str(path))
