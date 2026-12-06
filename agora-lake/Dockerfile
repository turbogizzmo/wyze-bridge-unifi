# Agora ("lake") PoC for Wyze cameras that don't stream over TUTK or KVS.
# Built on the bridge image so the wyzecam API helpers and their deps are present.
ARG BASE=wyze-bridge-onvif:local
FROM ${BASE}

# The SDK's setup.py downloads Agora's native Linux SDK from download.agora.io.
RUN pip install --no-cache-dir agora-python-server-sdk==2.4.11 \
 && python3 -c "import agora.rtc.agora_service"   # fetch the native libs at build time, not on every start

COPY lake_stream.py run.sh /opt/lake/
ENV PYTHONPATH=/app PYTHONUNBUFFERED=1
WORKDIR /opt/lake
ENTRYPOINT ["python3", "/opt/lake/lake_stream.py"]
