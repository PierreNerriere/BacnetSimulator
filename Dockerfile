FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

COPY pyproject.toml poetry.lock README.md ./
COPY bacnet_simulator ./bacnet_simulator

RUN pip install --no-cache-dir .

RUN useradd --create-home --uid 1000 bacnet
USER bacnet

# BACnet/IP (UDP 47808) et interface web (TCP 8080)
EXPOSE 47808/udp 8080/tcp

ENTRYPOINT ["bacnet-simulator"]
CMD ["--web", "--web-address", "0.0.0.0:8080"]
