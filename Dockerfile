FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 \
    TZ=Europe/Moscow \
    MAIL_AGENT_CONFIG=/etc/mail-agent/config.json \
    MAIL_AGENT_STATE_DIR=/var/lib/mail-agent

# tzdata нужен для zoneinfo.ZoneInfo("Europe/Moscow") в slim-образе
RUN apt-get update \
 && apt-get install -y --no-install-recommends tzdata \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /opt/mail-agent
COPY mail_agent.py /opt/mail-agent/mail_agent.py

# run [--dry-run] | loop | digest [--dry-run] | test-telegram | status
ENTRYPOINT ["python3", "/opt/mail-agent/mail_agent.py"]
CMD ["loop"]
