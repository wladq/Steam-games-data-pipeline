FROM python:3.14-slim 
WORKDIR /app 
COPY . . 
RUN pip install -e . 
ENTRYPOINT ["python", "main.py"]
