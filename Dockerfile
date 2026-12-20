FROM mcr.microsoft.com/playwright/python:v1.49.1-noble
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir --break-system-packages "playwright==1.49.1"
COPY . .
ENV PYTHONUNBUFFERED=1
CMD ["python3", "server.py"]
