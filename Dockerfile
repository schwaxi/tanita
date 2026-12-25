FROM python:3.12-slim
WORKDIR /app
RUN pip install --no-cache-dir fastapi "uvicorn[standard]" python-multipart
ADD https://cdn.jsdelivr.net/npm/echarts@5/dist/echarts.min.js echarts.min.js
COPY app.py index.html ./
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000"]
