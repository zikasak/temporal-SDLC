FROM python:3.12-slim
WORKDIR /service
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY src ./src
ENV PYTHONPATH=/service/src
EXPOSE 8080
CMD ["uvicorn", "rooms.main:app", "--host", "0.0.0.0", "--port", "8080"]
