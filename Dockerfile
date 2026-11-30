FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DJANGO_SETTINGS_MODULE=certischolar.settings.base

WORKDIR /app

COPY requirements-api.txt ./
RUN pip install --no-cache-dir -r requirements-api.txt

COPY . .

RUN DJANGO_DEBUG=true python manage.py collectstatic --noinput

RUN useradd --system --create-home --uid 10001 --user-group certischolar
ENV HOME=/tmp
USER certischolar
EXPOSE 8000

CMD ["sh", "-c", "python manage.py migrate --noinput && if [ \"$PILOT_SEED_ON_BOOT\" = \"true\" ]; then python manage.py seed_lpu_pilot --if-empty; fi && exec gunicorn certischolar.wsgi:application --bind 0.0.0.0:${PORT:-8000} --workers 2 --threads 4 --timeout 60"]
