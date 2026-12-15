FROM python:3.12-slim
COPY . /app
CMD ["uvicorn", "stock.api:app", "--host", "0.0.0.0", "--port", "8000"]
