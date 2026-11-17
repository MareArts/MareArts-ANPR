#!/usr/bin/env python3
"""
MareArts ANPR Webhook Receiver

Receives plate detection results from MareArts ANPR Mobile App.
Same multipart format as Discord webhooks - works as a drop-in replacement.

The mobile app sends payload_json (metadata) and, when Attach photo is on
and a file exists on the phone, an image. JSON is always saved. The image
is saved only when the POST includes a file.

Requirements:
    pip install fastapi uvicorn python-multipart

Run:
    WEBHOOK_TOKEN=<a long random string> python webhook_receiver.py

    It listens on 127.0.0.1:9000 only. The app sends to https:// addresses only, so put an https tunnel or
    reverse proxy in front of it (for example Cloudflare Tunnel, ngrok, or Caddy/nginx with a certificate)
    and set this URL in MareArts ANPR Mobile App:
        https://YOUR_DOMAIN/webhook/<WEBHOOK_TOKEN>

    The token in the path is the shared secret: requests without it get 404. Keep it out of logs and
    screenshots, and change it if it leaks. Without WEBHOOK_TOKEN a new random one is printed at start.

Test (on the same computer):
    curl -X POST http://127.0.0.1:9000/webhook/<WEBHOOK_TOKEN> \
      -F "file=@plate.jpg" \
      -F 'payload_json={"source":"marearts_anpr","event":"plate_detected","plate":{"number":"ABC-123","detection_confidence":0.95,"ocr_confidence":0.99}}'
"""

import hmac
import json
import os
import re
import secrets
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI, File, Form, UploadFile, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from starlette.datastructures import UploadFile as StarletteUploadFile

# ============================================================================
# CONFIGURATION
# ============================================================================

# Where to save received JSON (always) and images (when present)
SAVE_DIR = "received_plates"

# The shared secret in the URL path (/webhook/<token>). Set WEBHOOK_TOKEN so it stays the same across restarts.
WEBHOOK_TOKEN = os.environ.get("WEBHOOK_TOKEN") or secrets.token_urlsafe(24)

# Listen on this computer only; the https tunnel or reverse proxy forwards to it. Use 0.0.0.0 only on a network
# you trust, and never open port 9000 to the internet directly.
HOST = os.environ.get("WEBHOOK_HOST", "127.0.0.1")
PORT = int(os.environ.get("WEBHOOK_PORT", "9000"))

# Largest request accepted (one photo plus its JSON), and print the raw payloads only when debugging.
MAX_BYTES = 10 * 1024 * 1024
DEBUG = os.environ.get("WEBHOOK_DEBUG") == "1"

# Optional: Forward to Slack (set your Slack webhook URL or leave empty)
SLACK_WEBHOOK_URL = ""  # e.g. "https://hooks.slack.com/services/T.../B.../xxx"

# Optional: Forward to Telegram (set bot token + chat ID or leave empty)
TELEGRAM_BOT_TOKEN = ""  # e.g. "123456:ABC-DEF..."
TELEGRAM_CHAT_ID = ""    # e.g. "-1001234567890"

# ============================================================================
# SERVER
# ============================================================================

app = FastAPI(title="MareArts ANPR Webhook Receiver")

def round_floats(obj, precision=4):
    """Recursively round float values for cleaner saved JSON."""
    if isinstance(obj, float):
        return round(obj, precision)
    if isinstance(obj, dict):
        return {k: round_floats(v, precision) for k, v in obj.items()}
    if isinstance(obj, list):
        return [round_floats(v, precision) for v in obj]
    return obj


def extract_detection(metadata):
    """Plate, confidence, time, GPS. App sends plate_number + gps; nested plate/location still accepted."""
    plate = metadata.get("plate") if isinstance(metadata.get("plate"), dict) else {}
    loc = metadata.get("location") if isinstance(metadata.get("location"), dict) else {}
    if not loc:
        loc = metadata.get("gps") if isinstance(metadata.get("gps"), dict) else {}
    return {
        "number": (
            plate.get("number")
            or metadata.get("plateNumber")
            or metadata.get("plate_number")
            or "unknown"
        ),
        "det_conf": (
            plate.get("detection_confidence")
            or metadata.get("detectionConfidence")
            or metadata.get("detection_confidence")
            or 0
        ),
        "ocr_conf": (
            plate.get("ocr_confidence")
            or metadata.get("ocrConfidence")
            or metadata.get("ocr_confidence")
            or 0
        ),
        "timestamp": metadata.get("timestamp") or datetime.now().isoformat(),
        "lat": loc.get("latitude"),
        "lon": loc.get("longitude"),
    }


def image_extension(data: bytes):
    """.jpg or .png from the file's own bytes; None for anything else (the sender's file name is not trusted)."""
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    return None


def debug(text):
    if DEBUG:
        print(text)


@app.post("/webhook/{token}")
async def receive_webhook(token: str, request: Request):
    """
    Receive plate detection from MareArts ANPR Mobile App.

    Supports multiple formats:
      - multipart/form-data with file + payload_json (Discord-compatible)
      - application/json body (direct JSON post)
      - Any other multipart fields the app sends

    Payload format (new):
    {
        "source": "marearts_anpr",
        "event": "plate_detected",
        "timestamp": "2026-02-10T22:52:35",
        "plate": {
            "number": "VGZ-277",
            "detection_confidence": 0.92,
            "ocr_confidence": 1.00
        },
        "bbox": {
            "left": 220.56,
            "top": 421.41,
            "right": 476.06,
            "bottom": 512.11
        },
        "location": {
            "latitude": 60.1538,
            "longitude": 24.7464,
            "address": null
        },
        "scan_mode": "scan"
    }
    """
    if not hmac.compare_digest(token.encode(), WEBHOOK_TOKEN.encode()):
        return PlainTextResponse("Not Found", status_code=404)
    try:
        declared = int(request.headers.get("content-length") or 0)
    except ValueError:
        declared = 0
    if declared > MAX_BYTES:
        return PlainTextResponse("Too large", status_code=413)

    content_type = request.headers.get("content-type", "")
    metadata = {}
    file_data = None
    file_name = "plate.jpg"

    if "multipart/form-data" in content_type:
        # Parse multipart form
        try:
            form = await request.form(max_files=1, max_fields=20)
        except TypeError:   # an older Starlette without the limits
            form = await request.form()

        # Debug: show all received field names
        debug(f"\n  [DEBUG] Multipart fields: {list(form.keys())}")

        # Get image file (try common field names, including files[0])
        for field_name in form.keys():
            upload = form[field_name]
            if hasattr(upload, "read"):
                file_data = await upload.read()
                file_name = getattr(upload, "filename", "plate.jpg") or "plate.jpg"
                debug(f"  [DEBUG] Image field: '{field_name}', size: {len(file_data)} bytes, name: {file_name}")
                break

        # Get metadata JSON (try multiple field names, in priority order)
        for field_name in ["metadata_json", "payload_json", "metadata", "data", "json", "content"]:
            if field_name in form:
                val = form[field_name]
                if hasattr(val, "read"):
                    continue  # skip file fields
                raw = val if isinstance(val, str) else str(val)
                debug(f"  [DEBUG] JSON field: '{field_name}', value: {raw[:300]}")
                try:
                    parsed = json.loads(raw)
                    # Handle Discord wrapper: {"content": "{\"plateNumber\":...}"}
                    if isinstance(parsed, dict) and "content" in parsed and len(parsed) <= 2:
                        inner = parsed["content"]
                        if isinstance(inner, str):
                            try:
                                metadata = json.loads(inner)
                                debug(f"  [DEBUG] Unwrapped Discord content -> keys: {list(metadata.keys())}")
                            except json.JSONDecodeError:
                                metadata = parsed
                        else:
                            metadata = parsed
                    else:
                        metadata = parsed
                except json.JSONDecodeError:
                    pass
                if metadata:
                    break

        # If no JSON field found, collect all non-file fields as metadata
        if not metadata:
            for key in form.keys():
                val = form[key]
                if not hasattr(val, "read"):
                    raw = val if isinstance(val, str) else str(val)
                    try:
                        metadata[key] = json.loads(raw)
                    except (json.JSONDecodeError, TypeError):
                        metadata[key] = raw
            debug(f"  [DEBUG] Collected fields as metadata: {json.dumps(metadata, default=str)[:300]}")

    elif "application/json" in content_type:
        # Direct JSON body
        body = await request.body()
        debug(f"\n  [DEBUG] JSON body: {body.decode()[:300]}")
        try:
            metadata = json.loads(body)
        except json.JSONDecodeError:
            metadata = {}
    else:
        # Try to read as raw body
        body = await request.body()
        debug(f"\n  [DEBUG] Raw body ({content_type}): {body[:300]}")
        try:
            metadata = json.loads(body)
        except (json.JSONDecodeError, UnicodeDecodeError):
            metadata = {}

    det = extract_detection(metadata)
    plate_number = det["number"]
    det_conf = det["det_conf"]
    ocr_conf = det["ocr_conf"]
    timestamp = det["timestamp"]
    lat = det["lat"]
    lon = det["lon"]

    # Print to console
    print(f"\n{'='*50}")
    print(f"  Plate Detected: {plate_number}")
    print(f"  Detection: {det_conf:.2f}  OCR: {ocr_conf:.2f}")
    print(f"  Time: {timestamp}")
    if lat and lon:
        print(f"  GPS: {lat:.4f}, {lon:.4f}")
    print(f"{'='*50}")

    save_dir = Path(SAVE_DIR)
    save_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    safe_plate = re.sub(r"[^A-Za-z0-9-]", "_", str(plate_number))[:32] or "plate"
    stem = f"{safe_plate}_{ts}"

    saved_path = None
    if file_data and len(file_data) > MAX_BYTES:
        return PlainTextResponse("Too large", status_code=413)
    ext = image_extension(file_data) if file_data else None
    if file_data and ext is None:
        print("  Not saved: the file is not a JPEG or PNG")
    if ext:
        saved_path = save_dir / f"{stem}{ext}"
        with open(saved_path, "wb") as f:
            f.write(file_data)
        print(f"  Saved: {saved_path} ({len(file_data)} bytes)")

    json_path = saved_path.with_suffix(".json") if saved_path else save_dir / f"{stem}.json"
    metadata_clean = round_floats(metadata, precision=4)
    with open(json_path, "w") as f:
        json.dump(metadata_clean, f, indent=2)
    print(f"  Saved: {json_path}")

    # Optional: Forward to Slack
    if SLACK_WEBHOOK_URL:
        forward_to_slack(metadata, saved_path)

    # Optional: Forward to Telegram
    if TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID:
        forward_to_telegram(metadata, saved_path)

    return {
        "status": "ok",
        "plate": plate_number,
        "saved": str(saved_path) if saved_path else None,
        "saved_json": str(json_path),
    }


@app.get("/")
def root():
    """Server info"""
    return {
        "service": "MareArts ANPR Webhook Receiver",
        "version": "1.0",
        "endpoint": "POST /webhook",
        "status": "ready"
    }


@app.get("/health")
def health():
    """Health check"""
    return {"status": "ok"}


# ============================================================================
# OPTIONAL: Forward to other services
# ============================================================================

def forward_to_slack(metadata, image_path=None):
    """Forward detection to Slack channel"""
    try:
        import requests

        det = extract_detection(metadata)
        text = (
            f"*Plate Detected: {det['number']}*\n"
            f"Detection: {det['det_conf']:.2f} | "
            f"OCR: {det['ocr_conf']:.2f}\n"
            f"Time: {det['timestamp']}"
        )
        if det["lat"] and det["lon"]:
            text += f"\nGPS: {det['lat']:.4f}, {det['lon']:.4f}"

        requests.post(SLACK_WEBHOOK_URL, json={"text": text}, timeout=5)
        print("  -> Forwarded to Slack")
    except Exception as e:
        print(f"  -> Slack error: {type(e).__name__}")   # the message can hold the URL


def forward_to_telegram(metadata, image_path=None):
    """Forward detection to Telegram chat"""
    try:
        import requests

        det = extract_detection(metadata)
        text = (
            f"Plate: {det['number']}\n"
            f"Det: {det['det_conf']:.2f} | "
            f"OCR: {det['ocr_conf']:.2f}\n"
            f"Time: {det['timestamp']}"
        )
        if det["lat"] and det["lon"]:
            text += f"\nGPS: {det['lat']:.4f}, {det['lon']:.4f}"

        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}"

        if image_path and os.path.exists(image_path):
            with open(image_path, "rb") as img:
                requests.post(
                    f"{url}/sendPhoto",
                    data={"chat_id": TELEGRAM_CHAT_ID, "caption": text},
                    files={"photo": img},
                    timeout=10
                )
        else:
            requests.post(
                f"{url}/sendMessage",
                json={"chat_id": TELEGRAM_CHAT_ID, "text": text},
                timeout=5
            )
        print("  -> Forwarded to Telegram")
    except Exception as e:
        print(f"  -> Telegram error: {type(e).__name__}")   # the message can hold the bot token


# ============================================================================
# RUN
# ============================================================================

def get_local_ip():
    """Get the machine's local network IP address"""
    import socket
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


if __name__ == "__main__":
    import uvicorn

    port = PORT

    print("\n" + "=" * 60)
    print("  MareArts ANPR Webhook Receiver")
    print("=" * 60)
    print(f"\n  Listening: {HOST}:{port}")
    print(f"  Endpoint:  POST /webhook/<token>   (token: {'from WEBHOOK_TOKEN' if os.environ.get('WEBHOOK_TOKEN') else WEBHOOK_TOKEN})")
    print(f"  Save dir:  {SAVE_DIR}/")
    if SLACK_WEBHOOK_URL:
        print(f"  Slack:     enabled")
    if TELEGRAM_BOT_TOKEN:
        print(f"  Telegram:  enabled")
    print(f"\n  Put an https tunnel or reverse proxy in front, then set in MareArts ANPR Mobile App:")
    print(f"    https://YOUR_DOMAIN/webhook/<token>")
    print(f"\n  Test (this computer):")
    print(f'    curl -X POST http://127.0.0.1:{port}/webhook/<token> \\')
    print(f'      -F "file=@plate.jpg" \\')
    print(f"      -F 'payload_json={{\"plate\":{{\"number\":\"TEST-123\"}}}}'")
    print("\n" + "=" * 60)

    # access_log=False: the request line holds the token
    uvicorn.run(app, host=HOST, port=port, access_log=False)
