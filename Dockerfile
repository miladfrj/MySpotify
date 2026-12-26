FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /archive
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && groupadd --gid 10001 archive \
    && useradd --uid 10001 --gid archive --no-create-home archive \
    && mkdir data audio \
    && chown archive:archive data audio
COPY alembic.ini .
COPY migrations migrations
COPY app app
USER archive
ENTRYPOINT ["python", "-m", "app.main"]
CMD ["serve"]
