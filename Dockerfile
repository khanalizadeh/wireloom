FROM python:3.13-slim-bookworm@sha256:e7eb637a371cde6969075753238611dfda78dc9eeea4b5790708ebf4f1addee7 AS base

FROM base AS build
WORKDIR /build
COPY pyproject.toml README.md LICENSE ./
COPY src/ ./src/
RUN python -m pip install --no-cache-dir setuptools==80.9.0 \
    && python -m pip wheel --no-cache-dir --no-deps --no-build-isolation --wheel-dir /wheels .

FROM base AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONUTF8=1
WORKDIR /app
COPY requirements-runtime.txt /tmp/requirements-runtime.txt
COPY --from=build /wheels/ /wheels/
RUN python -m pip install --no-cache-dir -r /tmp/requirements-runtime.txt /wheels/*.whl \
    && python -m pip check \
    && rm -r /wheels /tmp/requirements-runtime.txt \
    && groupadd --gid 10001 wireloom \
    && useradd --uid 10001 --gid wireloom --no-create-home --shell /usr/sbin/nologin wireloom \
    && install -d -o wireloom -g wireloom -m 0700 /app/data
USER 10001:10001
ENTRYPOINT ["wireloom"]
CMD ["serve", "--config", "/app/config/wireloom.yaml"]
