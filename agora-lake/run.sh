#!/bin/sh
# Keep one camera's Agora stream published into the bridge's MediaMTX as H.264.
# lake_stream.py writes the camera's HEVC to stdout; ffmpeg re-encodes it to
# H.264 (UniFi Protect's safe choice) and publishes rtsp://127.0.0.1:8554/$CAM_URI.
# Whenever either side exits (stall, token trouble, camera dropped), start over.
set -u
: "${CAM_MAC:?set CAM_MAC (e.g. HL_BCP_XXXXXXXXXXXX)}"
: "${CAM_MODEL:?set CAM_MODEL (e.g. HL_BCP)}"
: "${CAM_URI:?set CAM_URI (the bridge path, e.g. driveway-cam)}"
MTX="${MTX:-rtsp://127.0.0.1:8554}"
AUTH="${AUTH:-/data/auth.pickle}"
BITRATE="${BITRATE:-1000k}"

while true; do
  echo "[lake] $CAM_URI: starting Agora session -> $MTX/$CAM_URI" >&2
  python3 /opt/lake/lake_stream.py --mac "$CAM_MAC" --model "$CAM_MODEL" \
      --auth "$AUTH" --log-dir /data/agora_log --out - ${LAKE_ARGS:-} \
    | ffmpeg -hide_banner -loglevel warning -nostats \
        -fflags +genpts+nobuffer -use_wallclock_as_timestamps 1 -f hevc -i pipe:0 \
        -fps_mode passthrough \
        -an -c:v libx264 -preset veryfast -tune zerolatency -profile:v main -pix_fmt yuv420p \
        -b:v "$BITRATE" -maxrate "$BITRATE" -bufsize 2M -g 40 -keyint_min 40 \
        -f rtsp -rtsp_transport tcp "$MTX/$CAM_URI"
  echo "[lake] $CAM_URI: stream ended; restarting in 2s" >&2
  sleep 2
done
