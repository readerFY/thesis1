# Security headers

CSP is enforced through Django 6.0 middleware. Template scripts use a random
per-response nonce. Inline event attributes are blocked; select filters use the
shared change listener. Script sources allow the existing jsDelivr and unpkg
libraries. Styles allow inline CSS for the current templates and Bootstrap,
plus Google Fonts. Connections and form submissions are restricted to this origin.
Objects and framing by other pages are blocked.

Do not cache full HTML responses or template fragments containing nonces: their
nonce must match the header generated for the same response.

## Local HTTP

Keep `DJANGO_HTTPS_ENABLED=0` and `DJANGO_TRUST_PROXY_SSL_HEADER=0`.
Restart Django and refresh the page before repeating the scan. CSP should be
present; missing HSTS on an HTTP URL is expected. Browsers only honor HSTS over HTTPS.
The other three informational findings describe existing protections.

## HTTPS deployment

1. Configure the hosting server with a valid HTTPS certificate.
2. Set `DJANGO_HTTPS_ENABLED=1` to enable HTTPS redirects and Secure cookies.
3. If TLS terminates at a reverse proxy, enable
   `DJANGO_TRUST_PROXY_SSL_HEADER=1` only when that trusted proxy removes incoming
   X-Forwarded-Proto values and sets its own value. Otherwise, leave it off.
4. HSTS starts at `max-age=3600` on HTTPS responses. Verify the login, dashboards,
   evaluations, filters, charts, uploads and reports on the deployed site, then
   increase `DJANGO_SECURE_HSTS_SECONDS` (for example to 31536000).
   Subdomain coverage and preload are intentionally disabled.
5. Inspect the final public HTTPS response headers and browser console. A hosting
   proxy can change headers, so local checks cannot certify the deployed endpoint.

Use production DEBUG, secret key and allowed-host settings appropriate to the host.
No database migration is needed for these header changes.

## Automated checks

Run from the directory containing manage.py:

```
../.venv/Scripts/python.exe manage.py test core.test_security_headers --settings=teacher_eval.test_settings
```

These checks use no application database. They check public page headers, nonce
consistency and uniqueness, role shell rendering, and HTTP/HTTPS/proxy behavior.
