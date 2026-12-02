FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    PETCLINIC_HISTORY=/state/analyses.sqlite3 \
    PETCLINIC_RUNS_ROOT=/evidence/runs \
    PETCLINIC_ANALYZER_MODE=signals \
    PETCLINIC_ISOLATION_MODE=observation
WORKDIR /app
ARG ANALYZER_COMMIT=unrecorded
ENV PETCLINIC_ANALYZER_COMMIT=$ANALYZER_COMMIT
COPY requirements.txt constraints-model02.txt ./
RUN pip install --no-cache-dir -r requirements.txt -c constraints-model02.txt \
    && groupadd --gid 10001 analyzer \
    && useradd --uid 10001 --gid analyzer --no-create-home analyzer \
    && mkdir /state && chown analyzer:analyzer /state
COPY *.py ./
COPY signals ./signals
COPY config ./config
USER 10001:10001
EXPOSE 8000
CMD ["python", "-m", "uvicorn", "observation_api:app", "--host", "0.0.0.0", "--port", "8000"]
