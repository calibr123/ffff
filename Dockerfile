# Panel host image: the aiogram panel plus its collector endpoint.
# The repository is filled by hand through the GitHub web UI, which drops folder
# structure on a drag-and-drop, so the image does not trust the layout: it finds
# the package (or rebuilds bot/ from a flat upload) before the container starts.
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY . .

# requirements.txt may arrive at the root or inside the uploaded folder.
RUN set -eu; \
    req=$(find /app -maxdepth 3 -type f -name requirements.txt | head -n1); \
    if [ -z "$req" ]; then \
        echo "requirements.txt not found"; find /app -maxdepth 2 | head -n 40; exit 1; \
    fi; \
    echo "installing from $req"; \
    python -m pip install --no-cache-dir -r "$req"

# Normalise the tree so `python -m bot` always resolves:
#   1. bot/__main__.py already at the root      -> nothing to do
#   2. package nested somewhere (x/bot/...)     -> hoist x/* into /app
#   3. flat upload, folders lost                -> rebuild bot/{,handlers,services}
RUN set -eu; \
    if [ -f /app/bot/__main__.py ]; then echo "layout: bot/ present"; exit 0; fi; \
    nested=$(find /app -type f -path '*/bot/__main__.py' | grep -v '^/app/bot/' | head -n1 || true); \
    if [ -n "${nested:-}" ]; then \
        src=$(dirname "$(dirname "$nested")"); \
        echo "layout: hoisting $src"; \
        find "$src" -mindepth 1 -maxdepth 1 -exec mv {} /app/ \; ; \
        exit 0; \
    fi; \
    panel=$(find /app -maxdepth 4 -type f -name 'panel.py' | head -n1 || true); \
    if [ -n "${panel:-}" ] && [ -f "$(dirname "$panel")/config.py" ]; then \
        src=$(dirname "$panel"); \
        echo "layout: flat upload in $src, rebuilding bot/"; \
        mkdir -p "$src/bot/handlers" "$src/bot/services"; \
        for f in __init__ __main__ config db keyboards middleware panel preflight texts ui; do \
            if [ -f "$src/$f.py" ]; then mv "$src/$f.py" "$src/bot/"; fi; \
        done; \
        for f in access branding build fallback logs merge mm start tunnel users; do \
            if [ -f "$src/$f.py" ]; then mv "$src/$f.py" "$src/bot/handlers/"; fi; \
        done; \
        for f in backup banner binder builder filter icon netcheck server tunnel; do \
            if [ -f "$src/$f.py" ]; then mv "$src/$f.py" "$src/bot/services/"; fi; \
        done; \
        if [ "$src" != "/app" ]; then find "$src" -mindepth 1 -maxdepth 1 -exec mv {} /app/ \; ; fi; \
        ls /app/bot; exit 0; \
    fi; \
    echo "layout: cannot find the panel sources"; find /app -maxdepth 2 -type f -name '*.py' | head -n 40; exit 1

# Re-export whatever modules exist in each package. Hard-coded lists rot: a new
# handler (bot/handlers/mm.py) used to arrive at the root and never get imported,
# and emptying __init__.py broke `handlers.access.router` on boot.
RUN python /app/normalize.py /app

# A missing module or a broken re-export must fail HERE, with the import name in
# the build log — not at runtime, where the platform only says "container not
# found" and the actual error stays buried.
RUN cd /app && python -c "import bot, bot.preflight, bot.handlers, bot.services, bot.__main__; print('imports ok')"

# Create required data directories and grant write permissions before VOLUME
RUN mkdir -p /app/data/builds /app/data/uploads /app/data/assets /app/data/backups && chmod -R 777 /app/data

# data/ (panel.db, builds, uploads, assets) lives outside the image.
VOLUME ["/app/data"]

# Render and friends inject PORT; the panel binds it when SERVER_PORT is unset.
EXPOSE 10000

# The panel answers /health even in degraded mode (bad token, bad env), so this
# reports "process up but misconfigured" as starting:true rather than looping.
HEALTHCHECK --interval=30s --timeout=5s --start-period=25s --retries=3 \
    CMD python -c "import os,sys,urllib.request; p=os.environ.get('SERVER_PORT') or os.environ.get('PORT') or '8080'; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:%s/health' % p, timeout=4).status == 200 else 1)" 2>/dev/null || exit 1

CMD ["python", "-m", "bot"]
