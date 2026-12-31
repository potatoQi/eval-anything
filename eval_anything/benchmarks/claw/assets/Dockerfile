ARG PYTHON_BASE_IMAGE=python:3.12-slim-bookworm
FROM ${PYTHON_BASE_IMAGE}
WORKDIR /opt/claw
COPY pyproject.toml ./
COPY src ./src
ARG PIP_INDEX_URL=https://pypi.org/simple
ARG ENVWEAVER_VERSION
RUN pip install --no-cache-dir ".[mock]" "envweaver==${ENVWEAVER_VERSION}"
COPY mock_services ./mock_services
COPY --link --from=fixtures / ./tasks
COPY --link tasks ./tasks
COPY --from=adapter services.py snapshot.py ./
ENV PYTHONPATH=/opt/claw/src
