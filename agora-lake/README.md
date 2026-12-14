# agora-lake: stream Agora-only Wyze cameras into the bridge

Some newer Wyze cameras, such as the **Bulb Cam Pro (`HL_BCP`)**, don't stream over TUTK (the bridge gets `IOTC_ER_UNLICENSE`) or over KVS WebRTC (the camera never answers). Wyze's own players reach them through **Agora**, which Wyze calls provider `lake`. This relay does the same thing and publishes the result into the bridge's MediaMTX. The bridge's existing ONVIF endpoint then serves the stream to UniFi Protect.

```
Wyze API (get_streams "lake" + wcsa/create-connection)
   → Agora channel (Agora Python server SDK, AES-128-GCM2)
   → camera HEVC → ffmpeg → H.264 → rtsp://127.0.0.1:8554/<camera_uri> (bridge MediaMTX)
   → bridge ONVIF → UniFi Protect
```

## How the session works

The flow was taken from the my.wyze.com player and IDisposable/docker-wyze-bridge#181.

1. Call `POST app.wyzecam.com/app/v4/camera/get_streams` with `provider: "lake"`. It returns the channel, the encryption mode (7 = aes-128-gcm2), and the key and salt. The key and salt are XXTEA-encrypted, with the Wyze access token as the XXTEA key.
2. Call `POST /app/v4/wcsa/create-connection`. It returns the Agora `app_id`, the `rtc_token`, our `uid`, and the camera's uid (`device_uid`, normally 1). Mode 4 works with mobile-app signing. Mode 3 is the web player's.
3. Join the channel as a broadcaster that publishes nothing. An audience client can't send data-stream messages. Data-stream encryption is on for this model.
4. Send `[{"cmd":"run_action","action":"sight-safe::check-user","params":{"userId":<wyze user_id>}}]` on the data stream every 500 ms until video arrives. `GW_*` and `HL_CAM3P` models use `[{"c":"check_user","p":{"user_id":..},"ts":..}]` instead.
5. Subscribe to the camera uid's encoded video. This camera sends HEVC.

The camera only publishes to accounts allowed to live-view it. This was tested with a camera on **Cam Unlimited**.

## Run

```
docker build -t wyze-agora-lake:local .   # FROM the bridge image (wyze-bridge-onvif:local); pulls agora-python-server-sdk
mkdir -p data && docker cp wyze-bridge:/tokens/auth.pickle data/auth.pickle
docker compose up -d
```

Set `CAM_MAC`, `CAM_MODEL` and `CAM_URI` in `docker-compose.yml`. `CAM_URI` must match the bridge's RTSP path. The bridge must have the camera in `FILTER_NAMES`, so that the path exists and ONVIF advertises it.

## Return to home (pan/tilt cameras)

The Wyze app moves the camera with `camera-position` commands on the channel's data stream, and the relay sees them. With `--home-position H,V --home-after N` in `LAKE_ARGS`, the relay waits N seconds after a viewer's last move and then sends `camera-position::set-position` with that position itself.

- `H,V` are the `horizontal` and `vertical` of the home waypoint. To find them, tap the waypoint in the Wyze app and read the relay log: `position command from <uid>: camera-position::set-position {'horizontal': 138, 'vertical': 236}`.
- A tap on that same waypoint cancels the pending return.
- The due time is kept in `data/home_due_<mac>`, so a session restart doesn't lose it.
- `kill -USR1 <lake_stream.py pid>` sends the camera home now.
- Moves the camera makes on its own (motion tracking) don't appear on the data stream and don't start the timer.

## Robustness

- **Watchdog.** If video stops for 3 s, the relay re-sends `check-user`. After 10 s with no video, the session ends. `run.sh` then starts a new session about 2 s later.
- **Token expiry.** The Agora RTC token is renewed through `/app/v4/wcsa/renew-token` before it expires. An expired Wyze access token is refreshed and written back to `data/auth.pickle`.
- **Other viewers.** If another viewer, such as the Wyze app or my.wyze.com, leaves the channel, the camera may drop the stream. The watchdog recovers in about 15 s.

## Known gaps

- Resolution: the relay requests `camera::resolution=2k` and the camera acks it, but it keeps sending 640x360 to this client. When the phone app asks for 2K, the camera does switch to 2560x1440.
- Video only. The camera's audio comes from uid 3 and isn't relayed.
