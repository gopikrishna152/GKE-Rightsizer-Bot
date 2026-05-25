FROM python:3.12-slim

WORKDIR /app

RUN pip install --no-cache-dir \
      requests==2.32.3 \
      kubernetes==31.0.0 \
      google-auth==2.35.0

COPY rightsizer.py /app/rightsizer.py

USER 1000

ENTRYPOINT ["python", "/app/rightsizer.py"]