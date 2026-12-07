# KYC agent for the cloud server: checks the Aadhaar QR code of farmers waiting
# for review and sends its decision to the API's internal agent port (agent.py).
FROM python:3.13-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY kyc.py agent.py uidai_*.cer ./
ENV PYTHONUNBUFFERED=1 PYTHONIOENCODING=utf-8
USER nobody
CMD ["python", "agent.py"]
