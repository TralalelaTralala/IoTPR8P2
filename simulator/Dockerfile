FROM python:3.11-slim
RUN pip install --no-cache-dir --retries 10 --timeout 60 paho-mqtt==1.6.1
WORKDIR /app
COPY parking_sim.py map.html driver.html survey.html ./
EXPOSE 8098
CMD ["python", "-u", "parking_sim.py"]
