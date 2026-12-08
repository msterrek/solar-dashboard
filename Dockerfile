FROM python:3.12-alpine
RUN pip install --no-cache-dir tzdata cryptography
WORKDIR /app
COPY app/ /app/
ENV PYTHONUNBUFFERED=1 DATA_DIR=/data PORT=8080
VOLUME /data
EXPOSE 8080
HEALTHCHECK --interval=60s --timeout=5s CMD wget -qO- http://127.0.0.1:8080/health || exit 1
CMD ["python", "/app/server.py"]
