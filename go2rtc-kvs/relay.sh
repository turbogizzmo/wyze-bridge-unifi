#!/bin/sh
# Relay each go2rtc KVS stream into the bridge's MediaMTX, so the EXISTING
# rtsp://<bridge>:8554/<camera_uri> path (which the ONVIF server already advertises
# to UniFi Protect) carries the video. No re-encode (-c copy). ONVIF stays untouched.
#
# The bridge's MediaMTX paths are `source: publisher` + `overridePublisher: true`
# and allow a localhost publisher, so the dead-TUTK path simply accepts our stream.
#
# Config via environment (see docker-compose.yml):
#   CAMERAS    comma-separated camera URIs, e.g. "driveway,front_yard_cam"
#   GO2RTC     go2rtc RTSP base            (default rtsp://127.0.0.1:8561)
#   MTX        bridge MediaMTX RTSP base   (default rtsp://127.0.0.1:8554)
#              may carry a STREAM_PUBLISH_AUTH login: rtsp://user:pass@host:port
#   RELAY_AUDIO 0 to relay video only      (default 1: video + audio if present)

set -eu
: "${CAMERAS:?set CAMERAS=cam1,cam2 (comma-separated camera URIs)}"
GO2RTC="${GO2RTC:-rtsp://127.0.0.1:8561}"
MTX="${MTX:-rtsp://127.0.0.1:8554}"
RELAY_AUDIO="${RELAY_AUDIO:-1}"
AUDIO_MAP="-map 0:a?"
[ "$RELAY_AUDIO" = "0" ] && AUDIO_MAP="-an"
MTX_LOG=$(printf '%s' "$MTX" | sed -E 's#//[^@/]+@#//<login>@#')   # keep passwords out of logs

relay_one() {
  cam="$1"
  while true; do
    echo "[relay] $cam: $GO2RTC/$cam  ->  $MTX_LOG/$cam"
    # go2rtc's SDP carries no SPS/PPS, so ffmpeg must wait for an in-band keyframe.
    # With the default 5MB/short probe it can give up and silently publish AUDIO
    # ONLY; the long probe + explicit video map prevent a video-less relay.
    # shellcheck disable=SC2086  # AUDIO_MAP is one or two words on purpose
    ffmpeg -hide_banner -loglevel warning \
      -rtsp_transport tcp -analyzeduration 10000000 -probesize 10000000 \
      -i "$GO2RTC/$cam" \
      -map 0:v:0 $AUDIO_MAP \
      -c copy -f rtsp -rtsp_transport tcp "$MTX/$cam" || true
    echo "[relay] $cam: ffmpeg exited; restarting in 5s"
    sleep 5
  done
}

# Launch one resilient ffmpeg per camera.
OLDIFS=$IFS; IFS=','
for c in $CAMERAS; do
  [ -n "$c" ] && relay_one "$c" &
done
IFS=$OLDIFS
wait
