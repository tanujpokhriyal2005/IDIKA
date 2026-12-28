# Land check agent for the cloud server: takes KML checks uploaded on the dashboard
# and stores the reports (worker.py). Earth Engine signs in with the service-account
# key mounted at EE_KEY_FILE.
FROM python:3.13-slim
WORKDIR /app
# rasterio (reads the 1 m tree map) needs libexpat, which the slim image leaves out.
RUN apt-get update && apt-get install -y --no-install-recommends libexpat1 && rm -rf /var/lib/apt/lists/*
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY landcheck.py plantcover.py plantcover.npz rules_v3.py worker.py training_2021.json training_south.json calibration.json risk.json ./
ENV PYTHONUNBUFFERED=1 PYTHONIOENCODING=utf-8
USER nobody
CMD ["python", "worker.py"]
