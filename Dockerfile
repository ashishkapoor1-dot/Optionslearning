FROM python:3.11-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY options_dashboard.py .

EXPOSE 7860

CMD ["python", "options_dashboard.py"]