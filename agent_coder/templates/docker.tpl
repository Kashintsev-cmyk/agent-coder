FROM python:@python@-slim
COPY --from=ghcr.io/astral-sh/uv:0.13.1 /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock ./
COPY src/ src/
RUN uv sync --locked --no-dev --no-editable@docker_data@
USER 10001:10001
@docker_env@CMD ["/app/.venv/bin/python", "-m", "@package@"]
