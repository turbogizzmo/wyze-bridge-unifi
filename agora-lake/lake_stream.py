"""Proof of concept: pull a Wyze camera's live video over Agora ("lake").

Newer Wyze cameras, such as the Bulb Cam Pro (HL_BCP), don't stream over TUTK
or KVS WebRTC. The Wyze app gets them from Agora instead:

  1. POST /app/v4/camera/get_streams with provider "lake" returns the channel,
     encryption mode, and XXTEA-encrypted encryption key and salt.
  2. POST /app/v4/wcsa/create-connection returns the Agora app_id, rtc_token,
     our uid and the camera's uid (device_uid).
  3. Join the channel with the Agora server SDK and subscribe to the camera's
     encoded H.264.

The flow follows IDisposable/docker-wyze-bridge#181. H.264 is written as an
Annex-B stream to stdout (or --out), so ffmpeg can republish it over RTSP.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import pickle
import random
import signal
import struct
import sys
import time

from requests import post
from wyzecam import api

from agora.rtc.agora_base import (
    AudioSubscriptionOptions,
    ChannelProfileType,
    ClientRoleType,
    EncryptionConfig,
    RTCConnConfig,
    RtcConnectionPublishConfig,
    VideoStreamType,
    VideoSubscriptionOptions,
)
from agora.rtc.agora_service import AgoraService, AgoraServiceConfig
from agora.rtc.local_user_observer import IRTCLocalUserObserver
from agora.rtc.rtc_connection_observer import IRTCConnectionObserver
from agora.rtc.video_encoded_frame_observer import IVideoEncodedFrameObserver

log = logging.getLogger("lake")
WYZE_APP = "https://app.wyzecam.com/app"
WEB_APP_ID = "strv_e7f78e9e7738dc50"
WEB_SECRET = "gbJojEBViLklgwyyDikx5ztSvKBXI5oU"  # from the my.wyze.com bundle
NO_DATASTREAM_ENC = {"ME_DB1", "HL_CAM3P", "GW_WC", "GW_GC1", "GW_PANOG", "ME_WCO3", "HL_PAN4"}
APP_ID = "9319141212m2ik"


# --- XXTEA (same layout as the common xxtea JS/PHP libraries) --------------
_DELTA = 0x9E3779B9


def _to_u32(data: bytes, include_length: bool) -> list[int]:
    n = (len(data) + 3) // 4
    out = list(struct.unpack(f"<{n}I", data.ljust(n * 4, b"\0")))
    if include_length:
        out.append(len(data))
    return out


def _from_u32(v: list[int], include_length: bool) -> bytes | None:
    raw = struct.pack(f"<{len(v)}I", *v)
    if include_length:
        n = v[-1]
        if n < 0 or n > (len(v) - 1) * 4 or n < (len(v) - 2) * 4 - 3:
            return None
        return raw[:n]
    return raw


def xxtea_decrypt(data: bytes, key: bytes) -> bytes | None:
    if not data:
        return data
    v = _to_u32(data, False)
    k = _to_u32(key[:16].ljust(16, b"\0"), False)
    n = len(v) - 1
    if n < 1:
        return None
    rounds = 6 + 52 // (n + 1)
    s = (rounds * _DELTA) & 0xFFFFFFFF
    y = v[0]
    while s:
        e = (s >> 2) & 3
        for p in range(n, -1, -1):
            z = v[p - 1] if p > 0 else v[n]
            mx = (((z >> 5) ^ (y << 2)) + ((y >> 3) ^ (z << 4))) ^ ((s ^ y) + (k[(p & 3) ^ e] ^ z))
            v[p] = (v[p] - mx) & 0xFFFFFFFF
            y = v[p]
        s = (s - _DELTA) & 0xFFFFFFFF
    return _from_u32(v, True)


# --- Wyze API --------------------------------------------------------------
def load_auth(path: str):
    with open(path, "rb") as f:
        return pickle.load(f)


CLIENT = "mobile"  # set from --client


def _web_headers(auth, body: str) -> dict:
    # What my.wyze.com sends to app.wyzecam.com (signing helper "pg" in its bundle).
    key = hashlib.md5((auth.access_token + WEB_SECRET).encode()).hexdigest().encode()
    return {
        "content-type": "application/json",
        "appinfo": "wyze_web_2.3.1",
        "appid": WEB_APP_ID,
        "signature2": hmac.new(key, body.encode(), hashlib.md5).hexdigest(),
        "requestid": str(random.randint(0, 99)),
        "access_token": auth.access_token,
        "authorization": auth.access_token,
    }


AUTH_PATH = ""  # set from --auth; refreshed credentials are written back here


def refresh_auth(auth):
    new = api.refresh_token(auth)
    auth.access_token, auth.refresh_token = new.access_token, new.refresh_token
    try:
        with open(AUTH_PATH, "wb") as f:
            pickle.dump(auth, f)
    except OSError as e:
        log.warning("could not save refreshed token: %s", e)
    log.info("refreshed Wyze access token")


def wyze_call(auth, path: str, payload: dict, _retry: bool = True) -> dict:
    try:
        return _wyze_call(auth, path, payload)
    except TokenExpired:
        if not _retry:
            raise
        refresh_auth(auth)
        return wyze_call(auth, path, payload, _retry=False)


class TokenExpired(RuntimeError):
    pass


def _wyze_call(auth, path: str, payload: dict) -> dict:
    payload = dict(payload, nonce=int(time.time() * 1000)) if "nonce" in payload else payload
    if CLIENT == "web":
        body = json.dumps(payload, separators=(",", ":"))  # JSON.stringify keeps insertion order
        headers = _web_headers(auth, body)
    else:
        body = api.sort_dict(payload)
        headers = api.sign_payload(auth, APP_ID, body)
        headers["authorization"] = auth.access_token
    resp = post(f"{WYZE_APP}{path}", data=body, headers=headers, timeout=15)
    if resp.status_code in (401, 403):
        raise TokenExpired(f"{path}: HTTP {resp.status_code}")
    resp.raise_for_status()
    data = resp.json()
    if str(data.get("code")) in ("2001", "2"):
        raise TokenExpired(f"{path}: code={data.get('code')}")
    if str(data.get("code")) != "1":
        raise RuntimeError(f"{path}: code={data.get('code')} msg={data.get('msg')}")
    return data["data"]


def get_session(auth, mac: str, model: str, mode: int = 3, wakeup: bool = False, resolution: int = 2) -> dict:
    uid = random.randint(100000, 2**31 - 1)
    if wakeup:
        r = wyze_call(auth, "/v4/device/wakeup", {
            "nonce": int(time.time() * 1000), "device_id": mac, "device_model": model,
            "params": {"mode": mode, "user_id": auth.user_id, "rtc_client_uid": uid}})
        log.info("wakeup ok: %s", type(r).__name__)
    nonce = int(time.time() * 1000)
    streams = wyze_call(auth, "/v4/camera/get-streams" if CLIENT == "web" else "/v4/camera/get_streams", {
        "device_list": [{"device_id": mac, "device_model": model, "provider": "lake",
                         "parameters": {"use_trickle": True}}],
        "nonce": nonce,
    })[0]["params"]
    conn = wyze_call(auth, "/v4/wcsa/create-connection", {
        "nonce": int(time.time() * 1000), "device_id": mac, "device_model": model,
        "mode": mode, "uid": uid, "expire_time": 3600, "resolution": resolution,
    })

    token_key = auth.access_token.encode()
    key = xxtea_decrypt(base64.b64decode(streams["encryption_key"]), token_key)
    salt_b64 = xxtea_decrypt(base64.b64decode(streams["encryption_salt"]), token_key)
    if key is None or salt_b64 is None:
        raise RuntimeError("XXTEA decrypt of encryption key/salt failed")
    salt = base64.b64decode(salt_b64)
    log.info("session: channel=%d chars, mode=%s, key=%d chars, salt=%d bytes, our uid=%s, cam uid=%s, p2p_mode=%s",
             len(streams["channel"]), streams.get("encryption_mode"), len(key), len(salt),
             conn.get("uid"), conn.get("device_uid"), conn.get("p2p_mode"))
    return {
        "app_id": conn["app_id"], "rtc_token": conn["rtc_token"], "uid": str(conn.get("uid", uid)),
        "device_uid": int(conn.get("device_uid", 1)), "channel": streams["channel"],
        "mode": int(streams.get("encryption_mode", 7)), "key": key.decode(), "salt": salt,
    }


def renew_rtc_token(auth, mac: str, model: str, uid: str) -> str:
    data = wyze_call(auth, "/v4/wcsa/renew-token", {
        "nonce": 0, "device_id": mac, "device_model": model, "uid": int(uid), "expire_time": 3600})
    return data["rtc_token"]


# --- Agora -----------------------------------------------------------------
class ConnObserver(IRTCConnectionObserver):
    def __init__(self, on_dead, on_renew):
        self.on_dead = on_dead
        self.on_renew = on_renew

    def on_connected(self, conn, info, reason):
        log.info("agora connected (reason %s)", reason)

    def on_disconnected(self, conn, info, reason):
        log.warning("agora disconnected (reason %s)", reason)
        self.on_dead("disconnected")

    def on_connection_failure(self, conn, info, reason):
        log.error("agora connection failure (reason %s)", reason)
        self.on_dead("connection failure")

    def on_user_joined(self, conn, user_id):
        log.info("remote user joined: %s", user_id)

    def on_user_left(self, conn, user_id, reason):
        log.warning("remote user left: %s (reason %s)", user_id, reason)
        if str(user_id) == "1":
            self.on_dead("camera left the channel")

    def on_encryption_error(self, conn, error_type):
        log.error("encryption error: %s", error_type)

    def on_token_privilege_will_expire(self, conn, token):
        log.info("rtc token will expire; renewing")
        self.on_renew()

    def on_token_privilege_did_expire(self, conn):
        log.warning("rtc token expired")
        self.on_dead("rtc token expired")


class UserObserver(IRTCLocalUserObserver):
    def __init__(self, on_messages=None):
        self.on_messages = on_messages

    def on_user_video_track_subscribed(self, lu, user_id, info, track):
        log.info("video track subscribed: uid %s", user_id)

    def on_user_video_track_state_changed(self, lu, user_id, track, state, reason, elapsed):
        log.info("video track state: uid %s state=%s reason=%s", user_id, state, reason)

    def on_video_subscribe_state_changed(self, lu, channel, user_id, old, new, elapsed):
        log.info("video subscribe state: uid %s %s -> %s", user_id, old, new)

    def on_first_remote_video_frame(self, lu, user_id, width, height, elapsed):
        log.info("first remote video frame: uid %s %dx%d", user_id, width, height)

    def on_remote_video_stream_info_updated(self, lu, info):
        log.info("remote video stream info: %s", vars(info) if hasattr(info, "__dict__") else info)

    def on_stream_message(self, lu, user_id, stream_id, data, length):
        # Log only the command names: other viewers' messages carry the account's user id.
        try:
            msgs = json.loads(bytes(data[:length]))
            msgs = msgs if isinstance(msgs, list) else [msgs]
            names = [f'{m.get("cmd") or m.get("c")}:{m.get("action") or ""}:{m.get("props") or ""}:{m.get("result", "")}'
                     for m in msgs if isinstance(m, dict)]
        except Exception:
            msgs, names = [], ["<unparsed>"]
        log.info("stream message from %s: %s", user_id, names)
        if self.on_messages and msgs:
            self.on_messages(user_id, [m for m in msgs if isinstance(m, dict)])

    def on_user_state_changed(self, lu, user_id, state):
        log.info("user %s state=%s", user_id, state)


class FrameSink(IVideoEncodedFrameObserver):
    def __init__(self, out):
        self.out = out
        self.frames = 0
        self.size = (0, 0)
        self.last = 0.0

    def on_encoded_video_frame(self, uid, image_buffer, length, info):
        self.frames += 1
        if self.frames <= 1 or self.frames % 300 == 0 or (self.frames > 1 and (info.width, info.height) != self.size):
            log.info("video frame %d: type=%s codec=%s %dx%d fps=%s len=%d from uid %s", self.frames,
                     info.frame_type, info.codec_type, info.width, info.height, info.frames_per_second, length, uid)
        self.size = (info.width, info.height)
        self.last = time.monotonic()
        try:
            self.out.write(bytes(image_buffer[:length]))
            self.out.flush()
        except (BrokenPipeError, ValueError):
            os.kill(os.getpid(), signal.SIGTERM)
        return 1


async def run(args):
    global CLIENT, AUTH_PATH
    AUTH_PATH = args.auth
    auth = load_auth(args.auth)
    CLIENT = args.client
    s = get_session(auth, args.mac, args.model, args.conn_mode, args.wakeup, args.resolution)

    svc_cfg = AgoraServiceConfig()
    svc_cfg.appid = s["app_id"]
    svc_cfg.enable_video = 1
    svc_cfg.log_path = os.path.join(args.log_dir, "agorasdk.log")
    svc_cfg.data_dir = args.log_dir
    svc_cfg.config_dir = args.log_dir
    service = AgoraService()
    service.initialize(svc_cfg)

    conn_cfg = RTCConnConfig(
        auto_subscribe_audio=0,
        auto_subscribe_video=0,
        client_role_type=ClientRoleType.CLIENT_ROLE_BROADCASTER,  # audience cannot send data-stream messages
        channel_profile=ChannelProfileType.CHANNEL_PROFILE_LIVE_BROADCASTING,
        audio_subs_options=AudioSubscriptionOptions(),
    )
    conn = service.create_rtc_connection(conn_cfg, RtcConnectionPublishConfig(is_publish_audio=False, is_publish_video=False))
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    reason = {"why": ""}

    def dead(why):
        reason["why"] = reason["why"] or why
        loop.call_soon_threadsafe(stop.set)

    def renew():
        try:
            conn.renew_token(renew_rtc_token(auth, args.mac, args.model, s["uid"]))
            log.info("rtc token renewed")
        except Exception as e:
            log.error("rtc token renewal failed: %s", e)
            dead("rtc token renewal failed")

    conn.register_observer(ConnObserver(dead, renew))
    # Wyze's web player turns data-stream encryption on for every model except these.
    ds_enc = args.model not in NO_DATASTREAM_ENC
    ret = conn.enable_encryption(1, EncryptionConfig(
        encryption_mode=s["mode"], encryption_key=s["key"], encryption_kdf_salt=bytearray(s["salt"]),
        datastream_encryption_enabled=ds_enc))
    log.info("enable_encryption (datastream=%s) -> %s", ds_enc, ret)

    out = open(args.out, "wb") if args.out != "-" else sys.stdout.buffer
    sink = FrameSink(out)

    # Return to home: the Wyze app moves a pan/tilt camera with camera-position
    # run_actions on this channel's data stream, and every viewer sees them. When
    # somebody moves the camera, wait --home-after seconds after their last move
    # and send the home waypoint's position ourselves. The due time is kept in a
    # file next to the auth pickle, so a restarted session still sends it.
    home_pos = None
    if args.home_position:
        horizontal, vertical = (int(x) for x in args.home_position.split(","))
        home_pos = {"horizontal": horizontal, "vertical": vertical}
    home_on = bool(home_pos) and args.home_after > 0
    due_file = os.path.join(os.path.dirname(os.path.abspath(args.auth)), f"home_due_{args.mac}")
    home = {"due": 0.0}  # wall-clock time to send the camera home; 0 = nothing pending
    if home_on:
        try:
            with open(due_file) as f:
                home["due"] = float(f.read().strip())
            log.info("return home: pending from an earlier session, due in %.0fs", home["due"] - time.time())
        except (OSError, ValueError):
            pass

    def set_home_due(due: float):
        if due and not home["due"]:
            log.info("return home: camera was moved; going home %.0fs after the last move", args.home_after)
        elif home["due"] and not due:
            log.info("return home: nothing pending any more")
        home["due"] = due
        try:
            if due:
                with open(due_file, "w") as f:
                    f.write(str(due))
            elif os.path.exists(due_file):
                os.remove(due_file)
        except OSError as e:
            log.warning("return home: can't update %s: %s", due_file, e)

    def send_home():
        body = [{"action": "camera-position::set-position", "cmd": "run_action", "params": home_pos,
                 "tid": random.randint(1, 65535), "ts": int(time.time() * 1000)}]
        ret = conn.send_stream_message(json.dumps(body, separators=(",", ":")))
        log.info("return home: sent set-position %s -> %s", home_pos, ret)

    def on_messages(user_id, msgs):
        # Called on an SDK thread. Only position commands are logged in full:
        # other messages can carry the account's user id.
        for m in msgs:
            action = str(m.get("action") or "")
            if not action.startswith("camera-position::"):
                continue
            if m.get("cmd") != "run_action":
                log.info("position reply from %s: %s result=%s", user_id, action, m.get("result"))
                continue
            log.info("position command from %s: %s %s", user_id, action, m.get("params"))
            if home_on:
                at_home = action.endswith("::set-position") and m.get("params") == home_pos
                loop.call_soon_threadsafe(set_home_due, 0.0 if at_home else time.time() + args.home_after)

    async def home_timer():
        while not stop.is_set():
            await asyncio.sleep(1)
            if home["due"] and time.time() >= home["due"] and sink.frames:
                send_home()
                set_home_due(0.0)

    user = conn.get_local_user()
    conn.register_local_user_observer(UserObserver(on_messages))
    conn.register_video_encoded_frame_observer(sink)
    user.subscribe_video(str(s["device_uid"]), VideoSubscriptionOptions(
        type=VideoStreamType.VIDEO_STREAM_HIGH, encodedFrameOnly=1))
    ret = conn.connect(s["rtc_token"], s["channel"], s["uid"])
    log.info("connect -> %s", ret)

    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    if home_pos:
        # kill -USR1 <pid>: send the camera home now.
        loop.add_signal_handler(signal.SIGUSR1, send_home)

    check_uid = auth.user_id
    if args.user_field:
        with open(args.user_pickle, "rb") as f:
            check_uid = getattr(pickle.load(f), args.user_field)
    log.info("check_user id from %s (%d chars)", args.user_field or "auth.user_id", len(str(check_uid)))

    def send_check_user():
        if args.model.startswith("GW_") or args.model == "HL_CAM3P":
            body = [{"c": "check_user", "p": {"user_id": check_uid}, "ts": int(time.time() * 1000)}]
        else:
            # Every other model gets the sight-safe run_action form (my.wyze.com player).
            body = [{"cmd": "run_action", "action": "sight-safe::check-user", "params": {"userId": check_uid}}]
        return conn.send_stream_message(json.dumps(body, separators=(",", ":")))

    async def check_user():
        # The camera only publishes after it sees check_user from the account's
        # user_id; the web player repeats it every 500 ms until video plays.
        sent = 0
        while not stop.is_set() and sink.frames == 0:
            ret = send_check_user()
            sent += 1
            if sent <= 2 or sent % 20 == 0:
                log.info("check_user #%d -> %s", sent, ret)
            await asyncio.sleep(0.5)
        log.info("check_user loop done after %d sends", sent)
        # When the camera is already publishing for another viewer, video arrives at
        # once and the single check_user above can go out before the camera sees us
        # join; it then ignores our commands. So check in again before asking for a
        # resolution, and ask twice.
        for _ in range(2):
            if not args.quality or stop.is_set():
                break
            send_check_user()
            await asyncio.sleep(1)
            # Same message the web player sends from its resolution picker.
            msg = json.dumps([{"cmd": "set_property", "props": {"camera::resolution": args.quality},
                               "tid": random.randint(1, 65535), "ts": int(time.time() * 1000)}],
                             separators=(",", ":"))
            log.info("set_property camera::resolution=%s -> %s", args.quality, conn.send_stream_message(msg))
            await asyncio.sleep(5)

    async def watchdog():
        started = time.monotonic()
        while not stop.is_set():
            await asyncio.sleep(1)
            now = time.monotonic()
            if sink.frames == 0 and now - started > args.start_timeout:
                return dead(f"no video within {args.start_timeout:.0f}s")
            gap = now - sink.last
            if sink.frames and gap > args.stall_timeout:
                return dead(f"video stalled for {args.stall_timeout:.0f}s")
            if sink.frames and gap > 3:
                # Nudge the camera before giving up on the session.
                log.info("no video for %.0fs; re-sending check_user -> %s", gap, send_check_user())
            if args.seconds and now - started > args.seconds:
                return stop.set()

    checker = asyncio.create_task(check_user())
    dog = asyncio.create_task(watchdog())
    homer = asyncio.create_task(home_timer())
    await stop.wait()
    await asyncio.gather(checker, dog, homer, return_exceptions=True)
    log.info("stopping after %d frames%s", sink.frames, f" ({reason['why']})" if reason["why"] else "")
    conn.disconnect()
    conn.release()
    service.release()
    return 3 if reason["why"] else (0 if sink.frames else 2)


def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--mac", required=True)
    p.add_argument("--model", required=True)
    p.add_argument("--auth", default="/tokens/auth.pickle")
    p.add_argument("--out", default="-", help="Annex-B H.264 output file, or - for stdout")
    p.add_argument("--seconds", type=float, default=0, help="stop after N seconds (0 = run until signalled)")
    p.add_argument("--log-dir", default="/tmp/agora_log")
    p.add_argument("--conn-mode", type=int, default=4,
                   help="create-connection mode; 4 makes the camera publish, 3 (web player) needs Cam Unlimited")
    p.add_argument("--client", choices=["mobile", "web"], default="mobile", help="sign Wyze API calls as this client")
    p.add_argument("--wakeup", action="store_true", help="call /v4/device/wakeup first, like the web player")
    p.add_argument("--user-field", default="", help="take check_user's user_id from this field of --user-pickle")
    p.add_argument("--user-pickle", default="/tokens/user.pickle")
    p.add_argument("--start-timeout", type=float, default=30, help="give up if no video arrives within N seconds")
    p.add_argument("--stall-timeout", type=float, default=10, help="give up if video stops for N seconds")
    p.add_argument("--resolution", type=int, default=2, help="create-connection resolution (web player: 2 = default, 4 = 2K/HD)")
    p.add_argument("--quality", default="", help="ask the camera for a resolution after video starts: 2k, HD, SD or 360p")
    p.add_argument("--home-position", default="",
                   help="pan/tilt home as HORIZONTAL,VERTICAL (the params of the app's camera-position::set-position)")
    p.add_argument("--home-after", type=float, default=0,
                   help="send the camera to --home-position N seconds after a viewer last moved it (0 = never)")
    args = p.parse_args()
    os.makedirs(args.log_dir, exist_ok=True)
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(asctime)s %(levelname)s %(message)s")
    sys.exit(asyncio.run(run(args)))


if __name__ == "__main__":
    main()
