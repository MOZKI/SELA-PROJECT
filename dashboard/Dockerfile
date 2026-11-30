FROM python:3.12-slim
WORKDIR /srv

COPY requirements.txt .
# tzdata: dashboard memakai zona waktu Asia/Jakarta
RUN pip install --no-cache-dir -r requirements.txt tzdata

# Hanya file yang dibutuhkan. .env sengaja TIDAK disalin ke image.
COPY app.py style.css ./
COPY .streamlit ./.streamlit

EXPOSE 8501
CMD ["streamlit", "run", "app.py", \
     "--server.address=0.0.0.0", \
     "--server.port=8501", \
     "--server.headless=true", \
     "--browser.gatherUsageStats=false"]