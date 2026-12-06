# Local video motion detection

The Bulb Cam Pro (HL_BCP) only streams over Agora, so UniFi Protect gets its video
through this bridge but no motion events. The bridge's ONVIF server reports none,
and Protect doesn't analyse third-party video itself. Wyze's own motion alerts go
through the Wyze cloud and arrive too late to light a driveway for a car.

`motion.py` watches the stream the bridge already publishes. ffmpeg decodes it into
160x90 grayscale frames at 5 fps, and the script compares each frame with the one
two frames earlier inside a zone. A detection is published:

- as a Server-Sent Events stream on `http://<host>:8765/events`. Home Assistant's
  `wyze_bulb_cam_pro` component keeps this open, so HA connects out and the IoT
  network never has to reach HA. HA sees motion about one second after the camera does.
- optionally as a POST to `WEBHOOK_URL`.
- to UniFi Protect (or any ONVIF client) through the bridge. Set
  `ONVIF_MOTION_URL` on the bridge and its ONVIF server adds an Events service
  (`app/wyzebridge/onvif_events.py`) that follows this stream and publishes
  `tns1:VideoSource/MotionAlarm` and `tns1:RuleEngine/CellMotionDetector/Motion`,
  by pull-point or push subscription.

`GET /status` shows the last motion and how many listeners are connected.

## Lighting changes

The camera's own light changes color (and turns white on motion), which would
otherwise look like motion. A frame is treated as a lighting change, and the
following `LIGHT_SETTLE` seconds are skipped, when either:

- more than `MAX_FRACTION` of the zone changes, or
- the zone's average brightness jumps by more than `LIGHT_MEAN` gray levels.

Home Assistant also ignores motion for 8 seconds after any driveway light changes.

## Tuning (driveway, 2026-12-05)

- **Zone:** `ZONE=0.26,0.64,1,1` covers the driveway only. The trees above flicker in
  the night image, and the lit tree and bin at the left edge glare.
- **Timestamp:** `EXCLUDE` masks the camera's timestamp.
- **Threshold:** `MIN_FRACTION=0.015`.
- **Debugging:** run with `DEBUG=1` to print every frame's change fraction and brightness shift.
- **Load:** about 7% of one CPU on the bridge VM.

## Bridge settings for ONVIF motion

    ONVIF_MOTION_URL=driveway-cam=http://127.0.0.1:8765/events   # <stream-uri>=<url>[,...], or one URL for all
    ONVIF_MOTION_HOLD=10                                          # seconds motion stays true after the last detection

For another camera or bridge, run a second detector on its own port (`LISTEN_PORT`)
with its stream's `RTSP_URL` and zone, then point that bridge's `ONVIF_MOTION_URL` at it.

## Run

    cp docker-compose.sample.yml docker-compose.yml   # then adjust RTSP_URL, ZONE, etc.
    docker compose up -d
