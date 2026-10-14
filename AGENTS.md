# Agent notes — opentd.org

Django app for building tower-defense games that run in the browser. Project package is `opentd`. Local apps are `core` (editor, play, accounts, gallery) and `opentd_docs` (the docs pages).

## Commands

uv only. No Node.

```bash
uv sync
./scripts/build-css.sh
uv run python manage.py migrate
uv run python manage.py runserver
uv run python manage.py test
```

`./scripts/build-css.sh` calls the standalone `tailwindcss` CLI. Rebuild `static/css/output.css` after template or `input.css` changes.

`DB_URL` selects Postgres (Coolify and the review stack). Unset `DB_URL` keeps SQLite at `SQLITE_PATH` for local dev. Do not commit `DB_URL`.

## Production

Coolify project `OpenTD_org`, resource `opentd`. Compose services: `app` (host **8080**), `static` (Caddy, host **8180**). Server data dir: `/data/django-apps/opentd`. Public host is `opentd.org`.

Signups wait for staff approval at `/staff/beta-signups/`. Turnstile is on only when both Turnstile keys are set.

## Leave alone

- `db.sqlite3`, `staticfiles/`, and `mediafiles/` when present. Do not read or grep them.
- `static/js/htmx.min.js` and `static/css/output.css` — vendored and built files.
- `static/js/editor.js`, `static/js/playtest.js`, and `core/game_schema.py` are each over a thousand lines. Grep the symbol you need. Do not open the whole file.
