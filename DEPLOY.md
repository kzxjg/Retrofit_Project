# Running in Docker

The tool has two parts:

| Part | What it is |
| --- | --- |
| Page | The React app in `frontend/`, built to static files |
| API | The Django app (`config/`, `app/`) in the `Dockerfile` |

The page and the API must be on **one address**: whatever serves the page also
sends `/api/*` to the API. Leave `VITE_API_URL` unset when you build the page. On
a separate API address the browser would need CORS, which the API does not allow,
so every form submission would fail.

The app stores nothing: there is no database server and no cache server. The
rate-limit counts live in each gunicorn worker's memory.

## 1. API

```bash
docker build -t retrofit-api .
```

Copy `.env.example` to `prod.env` and fill in `DJANGO_SECRET_KEY` (at least 50
random characters; the file says how to make one) and `DJANGO_ALLOWED_HOSTS`.

```bash
docker run --env-file prod.env -p 8000:8000 retrofit-api
```

The image sets `DJANGO_DEBUG=0` and refuses `DJANGO_DEBUG=1`. Its health check
calls `/api/health`, which needs no `ALLOWED_HOSTS` entry and is not redirected
to HTTPS.

Before going live, run the deploy check inside the image with the production
variables. With HTTPS left to whatever is in front (section 4), the only warnings
should be `security.W004` and `security.W008` (HSTS and the HTTPS redirect):

```bash
docker run --rm --env-file prod.env retrofit-api python manage.py check --deploy
```

## 2. Page

```bash
npm --prefix frontend ci
```

```bash
npm --prefix frontend run build
```

Serve `frontend/dist/` from the same address as the API. Whatever serves it
should also send the security headers: the same Content-Security-Policy the
build puts in `index.html` plus `frame-ancestors 'none'`,
`X-Content-Type-Options: nosniff`, `Referrer-Policy: same-origin` and, once
there is HTTPS, HSTS.

## 3. Logs

The API and gunicorn log to standard output; `docker logs` shows it. Errors are
logged with their tracebacks. Set `DJANGO_LOG_LEVEL` to `WARNING` to keep only
problems. Answers to the questionnaire (postal code and so on) are never logged.

## 4. HTTPS and HSTS

The image does not serve HTTPS itself, so `.env.example` turns off Django's
HTTPS redirect and HSTS. Put HTTPS in whatever sits in front (nginx, Caddy or
similar) and have that do the redirect and send `Strict-Transport-Security`.
Keep `DJANGO_SECURE_SSL_REDIRECT=0` behind it: the app does not trust proxy
headers, so it cannot see that the visitor used HTTPS and would redirect forever.
