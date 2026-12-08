# KYC agent for the cloud server: checks the Aadhaar of farmers waiting for
# review and sends its decision to the API's internal agent port (agent.py).
# KYC_MODE=text (V1) reads the printed details with two OCR engines that run
# here (Tesseract and RapidOCR); nothing is sent to an outside service.
FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-eng tesseract-ocr-osd \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY kyc.py ocr.py agent.py uidai_*.cer ./
ENV PYTHONUNBUFFERED=1 PYTHONIOENCODING=utf-8
USER nobody
CMD ["python", "agent.py"]
