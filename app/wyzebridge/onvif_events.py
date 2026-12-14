"""ONVIF Events service: motion for cameras whose motion never reaches the bridge.

The bridge has no motion source of its own for Agora/KVS cameras, so this
module follows an external detector (``video-motion/motion.py``) over its
Server-Sent Events stream and republishes each detection as the two standard
ONVIF motion topics:

    tns1:VideoSource/MotionAlarm            Data State   = true/false
    tns1:RuleEngine/CellMotionDetector/Motion Data IsMotion = true/false

Clients can use either a PullPoint (CreatePullPointSubscription + PullMessages)
or a basic push subscription (Subscribe, with Notify sent to their address).

Configure with ONVIF_MOTION_URL, either one URL used for every camera or
``<stream-uri>=<url>`` pairs separated by commas, e.g.
``ONVIF_MOTION_URL=driveway-cam=http://127.0.0.1:8765/events``.
ONVIF_MOTION_HOLD (seconds, default 10) is how long motion stays true after
the last detection.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple
from xml.sax.saxutils import escape, quoteattr

from wyzebridge.logging import logger

MOTION_HOLD = float(os.environ.get("ONVIF_MOTION_HOLD") or 10)
DEFAULT_TERMINATION = 600   # seconds a subscription lives without Renew
MAX_TERMINATION = 3600
MAX_PULL_WAIT = 30          # longest PullMessages long-poll, seconds
MAX_QUEUE = 100             # messages kept per pull point
MAX_SUBSCRIPTIONS = 20

NS = (
    'xmlns:s="http://www.w3.org/2003/05/soap-envelope" '
    'xmlns:wsa="http://www.w3.org/2005/08/addressing" '
    'xmlns:wsnt="http://docs.oasis-open.org/wsn/b-2" '
    'xmlns:wstop="http://docs.oasis-open.org/wsn/t-1" '
    'xmlns:tev="http://www.onvif.org/ver10/events/wsdl" '
    'xmlns:tt="http://www.onvif.org/ver10/schema" '
    'xmlns:tns1="http://www.onvif.org/ver10/topics" '
    'xmlns:xs="http://www.w3.org/2001/XMLSchema"'
)
EVENTS_PATH = "/onvif/events_service"
SUB_PATH = EVENTS_PATH + "/subscription/"
TOPIC_DIALECT = "http://www.onvif.org/ver10/tev/topicExpression/ConcreteSet"


def parse_motion_urls(value: str) -> Dict[str, str]:
    """``url`` -> {"*": url}; ``uri=url,uri=url`` -> {uri: url}."""
    urls: Dict[str, str] = {}
    for part in (value or "").split(","):
        part = part.strip()
        if not part:
            continue
        uri, sep, url = part.partition("=")
        if sep and not uri.startswith(("http://", "https://")):
            urls[uri.strip()] = url.strip()
        else:
            urls["*"] = part
    return urls


def parse_duration(text: Optional[str], default: float) -> float:
    """Seconds from an xs:duration (PT1M30S) or an absolute xs:dateTime."""
    if not text:
        return default
    text = text.strip()
    m = re.fullmatch(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?)?", text)
    if m and any(m.groups()):
        d, h, mi, s = m.groups()
        return int(d or 0) * 86400 + int(h or 0) * 3600 + int(mi or 0) * 60 + float(s or 0)
    try:
        when = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return (when - datetime.now(timezone.utc)).total_seconds()
    except ValueError:
        return default


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")[:-4] + "Z"


class _Subscription:
    def __init__(self, sid: str, seconds: float, address: Optional[str] = None):
        self.id = sid
        self.expires = time.time() + seconds
        self.address = address          # push consumer, None for a pull point
        self.queue: List[str] = []


class EventHub:
    """Motion state per camera plus the ONVIF subscriptions that receive it."""

    def __init__(self, cameras: Dict, motion_url: str):
        self.cameras = cameras          # stream uri -> OnvifCamera
        self.urls = parse_motion_urls(motion_url)
        self.active: Dict[str, bool] = {uri: False for uri in cameras}
        self.until: Dict[str, float] = {uri: 0.0 for uri in cameras}
        self.subs: Dict[str, _Subscription] = {}
        self.cond = threading.Condition()

    @property
    def enabled(self) -> bool:
        return bool(self.urls)

    def url_for(self, uri: str) -> Optional[str]:
        return self.urls.get(uri) or self.urls.get("*")

    # ---- motion input -------------------------------------------------
    def start(self) -> None:
        if not self.enabled:
            return
        followed = {}
        for uri in self.cameras:
            url = self.url_for(uri)
            if url:
                followed.setdefault(url, []).append(uri)
        for url, uris in followed.items():
            threading.Thread(target=self._follow, args=(url, uris), daemon=True,
                             name=f"onvif-motion-{uris[0]}").start()
            logger.info(f"[ONVIF] Motion events for {', '.join(uris)} from {url}")
        threading.Thread(target=self._expire_loop, daemon=True, name="onvif-motion-expire").start()

    def _follow(self, url: str, uris: List[str]) -> None:
        delay = 2
        while True:
            try:
                with urllib.request.urlopen(url, timeout=60) as resp:
                    delay = 2
                    logger.info(f"[ONVIF] Connected to motion stream {url}")
                    event = None
                    for raw in resp:
                        line = raw.decode(errors="ignore").rstrip("\r\n")
                        if line.startswith("event:"):
                            event = line[6:].strip()
                        elif line.startswith("data:") and event == "motion":
                            for uri in uris:
                                self.motion(uri)
                        elif not line:
                            event = None
            except Exception as err:
                logger.debug(f"[ONVIF] Motion stream {url} dropped: {err}")
            time.sleep(delay)
            delay = min(delay * 2, 60)

    def motion(self, uri: str) -> None:
        with self.cond:
            self.until[uri] = time.time() + MOTION_HOLD
            if not self.active.get(uri):
                self.active[uri] = True
                self._publish(uri, True, "Changed")

    def _expire_loop(self) -> None:
        while True:
            time.sleep(0.5)
            now = time.time()
            with self.cond:
                for uri, on in self.active.items():
                    if on and now >= self.until[uri]:
                        self.active[uri] = False
                        self._publish(uri, False, "Changed")
                for sid in [s for s, sub in self.subs.items() if sub.expires < now]:
                    del self.subs[sid]

    # ---- messages -----------------------------------------------------
    def _messages(self, uri: str, state: bool, operation: str) -> List[str]:
        cam = self.cameras[uri]
        source = escape(cam.profiles[0]["video_source"]["token"])
        value = "true" if state else "false"
        utc = iso(time.time())
        return [
            f'''<wsnt:NotificationMessage><wsnt:Topic Dialect="{TOPIC_DIALECT}">tns1:VideoSource/MotionAlarm</wsnt:Topic><wsnt:Message><tt:Message UtcTime="{utc}" PropertyOperation="{operation}"><tt:Source><tt:SimpleItem Name="Source" Value="{source}"/></tt:Source><tt:Data><tt:SimpleItem Name="State" Value="{value}"/></tt:Data></tt:Message></wsnt:Message></wsnt:NotificationMessage>''',
            f'''<wsnt:NotificationMessage><wsnt:Topic Dialect="{TOPIC_DIALECT}">tns1:RuleEngine/CellMotionDetector/Motion</wsnt:Topic><wsnt:Message><tt:Message UtcTime="{utc}" PropertyOperation="{operation}"><tt:Source><tt:SimpleItem Name="VideoSourceConfigurationToken" Value="{source}"/><tt:SimpleItem Name="VideoAnalyticsConfigurationToken" Value="VideoAnalytics_{source}"/><tt:SimpleItem Name="Rule" Value="MotionDetectorRule"/></tt:Source><tt:Data><tt:SimpleItem Name="IsMotion" Value="{value}"/></tt:Data></tt:Message></wsnt:Message></wsnt:NotificationMessage>''',
        ]

    def _initial(self) -> List[str]:
        msgs: List[str] = []
        for uri in self.cameras:
            msgs += self._messages(uri, self.active.get(uri, False), "Initialized")
        return msgs

    def _publish(self, uri: str, state: bool, operation: str) -> None:
        """Called with self.cond held."""
        msgs = self._messages(uri, state, operation)
        logger.info(f"[ONVIF] Motion {'started' if state else 'ended'} on {uri} "
                    f"({len(self.subs)} subscriber{'s' if len(self.subs) != 1 else ''})")
        for sub in self.subs.values():
            if sub.address:
                threading.Thread(target=self._notify, args=(sub.address, msgs), daemon=True).start()
            else:
                sub.queue = (sub.queue + msgs)[-MAX_QUEUE:]
        self.cond.notify_all()

    def _notify(self, address: str, msgs: List[str]) -> None:
        body = (f'<?xml version="1.0" encoding="UTF-8"?><s:Envelope {NS}><s:Header>'
                f'<wsa:Action>http://docs.oasis-open.org/wsn/bw-2/NotificationConsumer/Notify</wsa:Action>'
                f'<wsa:To>{escape(address)}</wsa:To></s:Header><s:Body><wsnt:Notify>'
                + "".join(msgs) + '</wsnt:Notify></s:Body></s:Envelope>')
        req = urllib.request.Request(address, data=body.encode(), method="POST",
                                     headers={"Content-Type": "application/soap+xml; charset=utf-8"})
        try:
            urllib.request.urlopen(req, timeout=5).read()
        except Exception as err:
            logger.debug(f"[ONVIF] Notify to {address} failed: {err}")

    # ---- subscriptions ------------------------------------------------
    def _new(self, seconds: float, address: Optional[str]) -> _Subscription:
        seconds = max(10.0, min(seconds, MAX_TERMINATION))
        with self.cond:
            if len(self.subs) >= MAX_SUBSCRIPTIONS:
                oldest = min(self.subs.values(), key=lambda s: s.expires)
                del self.subs[oldest.id]
            sub = _Subscription(uuid.uuid4().hex, seconds, address)
            if address is None:
                sub.queue = self._initial()
            self.subs[sub.id] = sub
        if address:
            threading.Thread(target=self._notify, args=(address, self._initial()), daemon=True).start()
        return sub

    def get(self, sid: Optional[str]) -> Optional[_Subscription]:
        with self.cond:
            return self.subs.get(sid or "")

    def pull(self, sub: _Subscription, wait: float, limit: int) -> List[str]:
        deadline = time.time() + max(0.0, min(wait, MAX_PULL_WAIT))
        with self.cond:
            while not sub.queue and sub.id in self.subs:
                left = deadline - time.time()
                if left <= 0:
                    break
                self.cond.wait(left)
            msgs, sub.queue = sub.queue[:limit], sub.queue[limit:]
            return msgs

    def renew(self, sub: _Subscription, seconds: float) -> None:
        with self.cond:
            sub.expires = time.time() + max(10.0, min(seconds, MAX_TERMINATION))

    def remove(self, sub: _Subscription) -> None:
        with self.cond:
            self.subs.pop(sub.id, None)
            self.cond.notify_all()


# ---- SOAP --------------------------------------------------------------------
def _envelope(action: str, body: str, relates_to: Optional[str] = None) -> bytes:
    header = f"<wsa:Action>{action}</wsa:Action>"
    if relates_to:
        header += f"<wsa:RelatesTo>{escape(relates_to)}</wsa:RelatesTo>"
    return (f'<?xml version="1.0" encoding="UTF-8"?><s:Envelope {NS}><s:Header>{header}</s:Header>'
            f'<s:Body>{body}</s:Body></s:Envelope>').encode("utf-8")


def _text(element, name: str) -> Optional[str]:
    for el in element.iter():
        tag = el.tag.split("}")[-1] if isinstance(el.tag, str) else ""
        if tag == name and el.text:
            return el.text.strip()
    return None


def _ref(base: str, sub: _Subscription) -> str:
    return (f"<wsa:Address>{escape(base + SUB_PATH + sub.id)}</wsa:Address>")


def events_capabilities(base: str) -> str:
    """The <tt:Events> block for GetCapabilities."""
    return (f"<tt:Events><tt:XAddr>{escape(base + EVENTS_PATH)}</tt:XAddr>"
            "<tt:WSSubscriptionPolicySupport>false</tt:WSSubscriptionPolicySupport>"
            "<tt:WSPullPointSupport>true</tt:WSPullPointSupport>"
            "<tt:WSPausableSubscriptionManagerInterfaceSupport>false</tt:WSPausableSubscriptionManagerInterfaceSupport>"
            "</tt:Events>")


EVENT_ACTIONS = {
    "GetEventProperties", "CreatePullPointSubscription", "PullMessages", "Renew",
    "Unsubscribe", "SetSynchronizationPoint", "Subscribe", "GetServiceCapabilities",
}


def handle(hub: EventHub, action: str, element, root, path: str, base: str) -> Optional[bytes]:
    """Answer an Events-service action, or None if it isn't one."""
    if action not in EVENT_ACTIONS:
        return None
    if action == "GetServiceCapabilities" and "event" not in path:
        return None
    message_id = _text(root, "MessageID")
    tev = "http://www.onvif.org/ver10/events/wsdl"

    if action == "GetServiceCapabilities":
        return _envelope(f"{tev}/EventPortType/GetServiceCapabilitiesResponse",
                         '<tev:GetServiceCapabilitiesResponse><tev:Capabilities WSSubscriptionPolicySupport="false" '
                         'WSPullPointSupport="true" WSPausableSubscriptionManagerInterfaceSupport="false" '
                         f'MaxNotificationProducers="{MAX_SUBSCRIPTIONS}" MaxPullPoints="{MAX_SUBSCRIPTIONS}" '
                         'PersistentNotificationStorage="false"/></tev:GetServiceCapabilitiesResponse>', message_id)

    if action == "GetEventProperties":
        topics = (
            '<tns1:VideoSource wstop:topic="false"><MotionAlarm wstop:topic="true"><tt:MessageDescription IsProperty="true">'
            '<tt:Source><tt:SimpleItemDescription Name="Source" Type="tt:ReferenceToken"/></tt:Source>'
            '<tt:Data><tt:SimpleItemDescription Name="State" Type="xs:boolean"/></tt:Data>'
            '</tt:MessageDescription></MotionAlarm></tns1:VideoSource>'
            '<tns1:RuleEngine wstop:topic="false"><CellMotionDetector wstop:topic="false"><Motion wstop:topic="true">'
            '<tt:MessageDescription IsProperty="true"><tt:Source>'
            '<tt:SimpleItemDescription Name="VideoSourceConfigurationToken" Type="tt:ReferenceToken"/>'
            '<tt:SimpleItemDescription Name="VideoAnalyticsConfigurationToken" Type="tt:ReferenceToken"/>'
            '<tt:SimpleItemDescription Name="Rule" Type="xs:string"/></tt:Source>'
            '<tt:Data><tt:SimpleItemDescription Name="IsMotion" Type="xs:boolean"/></tt:Data>'
            '</tt:MessageDescription></Motion></CellMotionDetector></tns1:RuleEngine>'
        )
        body = ('<tev:GetEventPropertiesResponse>'
                '<tev:TopicNamespaceLocation>http://www.onvif.org/onvif/ver10/topics/topicns.xml</tev:TopicNamespaceLocation>'
                '<wsnt:FixedTopicSet>true</wsnt:FixedTopicSet>'
                f'<wstop:TopicSet>{topics}</wstop:TopicSet>'
                f'<wsnt:TopicExpressionDialect>http://www.onvif.org/ver10/tev/topicExpression/ConcreteSet</wsnt:TopicExpressionDialect>'
                '<wsnt:TopicExpressionDialect>http://docs.oasis-open.org/wsn/t-1/TopicExpression/Concrete</wsnt:TopicExpressionDialect>'
                '<tev:MessageContentFilterDialect>http://www.onvif.org/ver10/tev/messageContentFilter/ItemFilter</tev:MessageContentFilterDialect>'
                '<tev:MessageContentSchemaLocation>http://www.onvif.org/onvif/ver10/schema/onvif.xsd</tev:MessageContentSchemaLocation>'
                '</tev:GetEventPropertiesResponse>')
        return _envelope(f"{tev}/EventPortType/GetEventPropertiesResponse", body, message_id)

    if action == "CreatePullPointSubscription":
        sub = hub._new(parse_duration(_text(element, "InitialTerminationTime"), DEFAULT_TERMINATION), None)
        logger.info(f"[ONVIF] Pull-point subscription {sub.id[:8]} created")
        now = time.time()
        body = (f'<tev:CreatePullPointSubscriptionResponse><tev:SubscriptionReference>{_ref(base, sub)}'
                f'</tev:SubscriptionReference><wsnt:CurrentTime>{iso(now)}</wsnt:CurrentTime>'
                f'<wsnt:TerminationTime>{iso(sub.expires)}</wsnt:TerminationTime>'
                '</tev:CreatePullPointSubscriptionResponse>')
        return _envelope(f"{tev}/EventPortType/CreatePullPointSubscriptionResponse", body, message_id)

    if action == "Subscribe":
        address = _text(element, "Address")
        if not address or not address.startswith(("http://", "https://")):
            return None
        sub = hub._new(parse_duration(_text(element, "InitialTerminationTime"), DEFAULT_TERMINATION), address)
        logger.info(f"[ONVIF] Push subscription {sub.id[:8]} created for {address}")
        now = time.time()
        body = (f'<wsnt:SubscribeResponse><wsnt:SubscriptionReference>{_ref(base, sub)}</wsnt:SubscriptionReference>'
                f'<wsnt:CurrentTime>{iso(now)}</wsnt:CurrentTime><wsnt:TerminationTime>{iso(sub.expires)}</wsnt:TerminationTime>'
                '</wsnt:SubscribeResponse>')
        return _envelope("http://docs.oasis-open.org/wsn/bw-2/NotificationProducer/SubscribeResponse", body, message_id)

    # The rest act on an existing subscription, addressed by URL path (or wsa:To).
    sid = path[len(SUB_PATH):] if path.startswith(SUB_PATH) else None
    if not sid:
        to = _text(root, "To") or ""
        sid = to.rsplit("/", 1)[-1] if SUB_PATH in to else None
    sub = hub.get(sid)
    if sub is None:
        return None

    if action == "PullMessages":
        wait = parse_duration(_text(element, "Timeout"), 10)
        try:
            limit = max(1, int(_text(element, "MessageLimit") or 10))
        except ValueError:
            limit = 10
        msgs = hub.pull(sub, wait, limit)
        hub.renew(sub, max(DEFAULT_TERMINATION, sub.expires - time.time()))
        now = time.time()
        body = (f'<tev:PullMessagesResponse><tev:CurrentTime>{iso(now)}</tev:CurrentTime>'
                f'<tev:TerminationTime>{iso(sub.expires)}</tev:TerminationTime>{"".join(msgs)}'
                '</tev:PullMessagesResponse>')
        return _envelope(f"{tev}/PullPointSubscription/PullMessagesResponse", body, message_id)

    if action == "Renew":
        hub.renew(sub, parse_duration(_text(element, "TerminationTime"), DEFAULT_TERMINATION))
        now = time.time()
        body = (f'<wsnt:RenewResponse><wsnt:TerminationTime>{iso(sub.expires)}</wsnt:TerminationTime>'
                f'<wsnt:CurrentTime>{iso(now)}</wsnt:CurrentTime></wsnt:RenewResponse>')
        return _envelope("http://docs.oasis-open.org/wsn/bw-2/SubscriptionManager/RenewResponse", body, message_id)

    if action == "Unsubscribe":
        hub.remove(sub)
        logger.info(f"[ONVIF] Subscription {sub.id[:8]} removed")
        return _envelope("http://docs.oasis-open.org/wsn/bw-2/SubscriptionManager/UnsubscribeResponse",
                         "<wsnt:UnsubscribeResponse/>", message_id)

    if action == "SetSynchronizationPoint":
        with hub.cond:
            sub.queue = (sub.queue + hub._initial())[-MAX_QUEUE:]
            hub.cond.notify_all()
        return _envelope(f"{tev}/PullPointSubscription/SetSynchronizationPointResponse",
                         "<tev:SetSynchronizationPointResponse/>", message_id)
    return None
