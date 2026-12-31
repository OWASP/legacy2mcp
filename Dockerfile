FROM python:3.12-slim

WORKDIR /app

COPY pyproject.toml ./
COPY src/ ./src/
COPY tests/ ./tests/
COPY examples/ ./examples/

RUN pip install --no-cache-dir .

# Default: a read-only server over the bundled CSV (examples/spreadsheet),
# which needs no network or other container, so `docker run -i <image>`
# answers MCP initialize and tools/list on its own (registries such as Glama
# check exactly that). Mount your own config and set CONFIG_PATH to serve a
# real system. For the SOAP demo against a mock Calculator service, see
# examples/soap/docker-compose.yml, which passes its own --config.
ENV CONFIG_PATH=/app/examples/spreadsheet/config.template.yaml

CMD ["sh", "-c", "legacy2mcp run --config ${CONFIG_PATH}"]
