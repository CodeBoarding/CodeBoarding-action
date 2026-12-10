FROM python:3.12-slim
WORKDIR /app
COPY . .
RUN pip install --no-cache-dir gunicorn==22.0.0 \
    uvicorn
RUN pip install .
CMD ["gunicorn", "acme_pricing.app:app"]
