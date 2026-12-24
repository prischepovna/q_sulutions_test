FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

# apache2-dev + build-essential нужны для сборки mod_wsgi, curl - для отладки, ffmpeg - для зума
RUN sed -i 's|deb.debian.org|mirror.yandex.ru|g' /etc/apt/sources.list.d/*.sources /etc/apt/sources.list 2>/dev/null || true \
    && apt-get update && apt-get install -y --no-install-recommends \
        apache2 apache2-dev build-essential curl ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements-server.txt .
RUN pip install --no-cache-dir -r requirements-server.txt

# mod_wsgi собирается под Python образа и нужен только для Apache-деплоя,
# поэтому не добавляется в общий requirements.txt для локального запуска Task 4.
RUN pip install --no-cache-dir 'mod_wsgi>=5.0.0'

# mod_wsgi собран под Python образа; module-config выдаёт нужный LoadModule
RUN mod_wsgi-express module-config > /etc/apache2/mods-available/wsgi.load \
    && a2enmod wsgi

COPY apache/videoapp.conf /etc/apache2/sites-available/videoapp.conf
RUN a2dissite 000-default && a2ensite videoapp

COPY web_service.py make_video_links.py pipeline.py run_pipeline.py app.wsgi apply_zoom.py enrich_companies.py impressum.py schema.sql companies.csv ./
COPY docker/entrypoint.sh /entrypoint.sh

ENV DEEPSEEK_API_KEY=""

RUN chmod +x /entrypoint.sh \
    && mkdir -p /app/uploads \
    && chown www-data:www-data /app/uploads

EXPOSE 80

ENTRYPOINT ["/entrypoint.sh"]
