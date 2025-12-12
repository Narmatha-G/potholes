
import os
import sys
import io
import json
import time
import base64
import uuid
import argparse
import logging
from datetime import datetime

import requests
from PIL import Image, ImageDraw, ImageFont
from email.message import EmailMessage
import smtplib

# Optional: load .env in dev
try:
    from dotenv import load_dotenv
    load_dotenv()
except Exception:
    # dotenv is optional; environment variables can be set by other means
    pass

# --------------- Config from env -----------------
ROBOFLOW_API_URL = os.getenv("ROBOFLOW_API_URL")
ROBOFLOW_API_KEY = os.getenv("ROBOFLOW_API_KEY")

SMTP_HOST = os.getenv("ALERT_SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(os.getenv("ALERT_SMTP_PORT", 587))
SMTP_USER = os.getenv("ALERT_SMTP_USERNAME")
SMTP_PASS = os.getenv("ALERT_SMTP_PASSWORD")
ALERT_FROM = os.getenv("ALERT_FROM", SMTP_USER)
ALERT_TO = [s.strip() for s in os.getenv("ALERT_TO", "").split(",") if s.strip()]
ALERT_MIN_COUNT = int(os.getenv("ALERT_MIN_COUNT", 1))

# Output paths
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__))) if __file__.endswith('detect.py') else os.getcwd()
OUTPUTS_DIR = os.path.join(PROJECT_ROOT, '..', 'outputs') if os.path.basename(__file__) == 'detect.py' else os.path.join(PROJECT_ROOT, 'outputs')
# Attempt to create outputs dir (safe)
os.makedirs(OUTPUTS_DIR, exist_ok=True)

# Logging
logging.basicConfig(level=logging.INFO, format='[%(levelname)s] %(message)s')
logger = logging.getLogger('pothole_alert')


# ---------- Utilities for drawing boxes ----------

def draw_boxes_on_image(image: Image.Image, predictions: list) -> Image.Image:
    """Draw bounding boxes and labels on a PIL image.

    predictions: list of dicts. Each dict hopefully contains keys:
      - x, y, width, height (Roboflow style: center x/y + width/height)
      OR - x_min, y_min, x_max, y_max
      - confidence
      - class or label
    """
    draw = ImageDraw.Draw(image)
    W, H = image.size

    # Try to load a truetype font; fall back to default
    try:
        font = ImageFont.truetype("arial.ttf", size=16)
    except Exception:
        font = ImageFont.load_default()

    for p in predictions:
        try:
            label = p.get('class') or p.get('label') or p.get('label_name') or 'pothole'
            conf = p.get('confidence') or p.get('score') or p.get('prob', 0)

            if 'x' in p and 'y' in p and 'width' in p and 'height' in p:
                # Roboflow returns center x/y and width/height (pixels)
                cx, cy, w, h = float(p['x']), float(p['y']), float(p['width']), float(p['height'])
                x_min = cx - w/2
                y_min = cy - h/2
                x_max = cx + w/2
                y_max = cy + h/2
            elif 'x_min' in p and 'y_min' in p and 'x_max' in p and 'y_max' in p:
                x_min = float(p['x_min'])
                y_min = float(p['y_min'])
                x_max = float(p['x_max'])
                y_max = float(p['y_max'])
            else:
                # try normalized coords
                x_min = float(p.get('left', 0))
                y_min = float(p.get('top', 0))
                x_max = float(p.get('right', W))
                y_max = float(p.get('bottom', H))

            # clamp
            x_min, y_min = max(0, x_min), max(0, y_min)
            x_max, y_max = min(W, x_max), min(H, y_max)

            # draw rectangle
            rect_color = (255, 0, 0)  # red
            draw.rectangle([x_min, y_min, x_max, y_max], outline=rect_color, width=3)

            # label text
            txt = f"{label} {conf:.2f}" if isinstance(conf, (float, int)) else str(label)
            text_size = draw.textsize(txt, font=font)
            text_bg = (0, 0, 0)
            draw.rectangle([x_min, y_min - text_size[1] - 4, x_min + text_size[0] + 4, y_min], fill=text_bg)
            draw.text((x_min + 2, y_min - text_size[1] - 2), txt, fill=(255, 255, 255), font=font)

        except Exception as e:
            logger.debug("Failed to draw one box: %s", e)
            continue

    return image


# ---------- Email helpers ----------

def compose_email(pothole_info: dict, attach_image_bytes: bytes = None, annotated_bytes: bytes = None) -> EmailMessage:
    msg = EmailMessage()
    subject = f"🚨 Pothole Alert — {pothole_info.get('count', 0)} detections — {pothole_info.get('timestamp')}"
    msg['Subject'] = subject
    msg['From'] = ALERT_FROM
    msg['To'] = ', '.join(ALERT_TO)

    body = [
        f"Detection ID: {pothole_info.get('id')}",
        f"Timestamp: {pothole_info.get('timestamp')}",
        f"Location: {pothole_info.get('latitude', 'N/A')}, {pothole_info.get('longitude', 'N/A')}",
        f"Detected potholes: {pothole_info.get('count', 0)}",
        f"Notes: {pothole_info.get('notes', '')}",
        "\nAttached: annotated image and original crop (if available).",
    ]
    msg.set_content("\n".join(body))

    # Attach annotated image
    if annotated_bytes:
        msg.add_attachment(annotated_bytes, maintype='image', subtype='jpeg', filename=f"annotated_{pothole_info.get('id')}.jpg")

    # Attach original crop if present
    if attach_image_bytes:
        msg.add_attachment(attach_image_bytes, maintype='image', subtype='jpeg', filename=f"original_{pothole_info.get('id')}.jpg")

    # Attach metadata json
    try:
        meta = {k: v for k, v in pothole_info.items() if k != 'image_bytes' and k != 'annotated_bytes'}
        msg.add_attachment(json.dumps(meta, indent=2), filename=f"{pothole_info.get('id')}_metadata.json")
    except Exception:
        pass

    return msg


def send_email_message(msg: EmailMessage) -> bool:
    if not (SMTP_USER and SMTP_PASS and ALERT_TO):
        logger.error("Email credentials or recipients not configured in environment variables.")
        return False

    try:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=30) as server:
            server.ehlo()
            server.starttls()
            server.ehlo()
            server.login(SMTP_USER, SMTP_PASS)
            server.send_message(msg)
        logger.info("Email sent to %s", ALERT_TO)
        return True
    except Exception as e:
        logger.exception("Failed to send email: %s", e)
        return False


# ---------- Core: call Roboflow and process response ----------

def call_roboflow_api(image_path: str) -> dict:
    """Send image as base64 to Roboflow serverless workflow and return parsed JSON.
    Expects ROBOFLOW_API_URL and ROBOFLOW_API_KEY to be set in env.
    """
    if not ROBOFLOW_API_URL or not ROBOFLOW_API_KEY:
        logger.error("ROBOFLOW_API_URL or ROBOFLOW_API_KEY not set in environment")
        return {}

    with open(image_path, 'rb') as f:
        img_bytes = f.read()
    img_b64 = base64.b64encode(img_bytes).decode('utf-8')

    payload = {
        'api_key': ROBOFLOW_API_KEY,
        'inputs': {
            'image': {'type': 'base64', 'value': img_b64}
        }
    }

    try:
        res = requests.post(ROBOFLOW_API_URL, json=payload, timeout=60)
    except Exception as e:
        logger.exception("Failed to reach Roboflow API: %s", e)
        return {}

    if not res.ok:
        logger.error("Roboflow API returned HTTP %s: %s", res.status_code, res.text)
        return {}

    try:
        data = res.json()
        return data
    except Exception as e:
        logger.exception("Failed to parse Roboflow JSON response: %s", e)
        return {}


def parse_predictions(roboflow_json: dict) -> list:
    """Return a list of prediction dicts in a consistent format.
    Roboflow serverless workflows typically return structure with 'results' -> list -> 'predictions'.
    """
    preds = []
    try:
        results = roboflow_json.get('results') or []
        if isinstance(results, list) and len(results) > 0:
            preds = results[0].get('predictions', [])
    except Exception:
        preds = []
    return preds


def save_annotated_image(image_path: str, predictions: list) -> bytes:
    img = Image.open(image_path).convert('RGB')
    annotated = draw_boxes_on_image(img, predictions)
    bio = io.BytesIO()
    annotated.save(bio, format='JPEG', quality=85)
    # write output to outputs/result.jpg
    out_path = os.path.join(OUTPUTS_DIR, f"result_{int(time.time())}.jpg")
    annotated.save(out_path)
    logger.info("Annotated image saved to %s", out_path)
    return bio.getvalue()


# ---------- Main flow ----------

def detect_and_alert(image_path: str, latitude: float = None, longitude: float = None):
    start = time.time()
    rf_json = call_roboflow_api(image_path)
    if not rf_json:
        logger.error("No response from model. Exiting.")
        return

    predictions = parse_predictions(rf_json)
    count = len(predictions)
    logger.info("Detections found: %d", count)

    annotated_bytes = save_annotated_image(image_path, predictions) if count > 0 else None

    pothole_info = {
        'id': str(uuid.uuid4())[:8],
        'timestamp': datetime.utcnow().isoformat() + 'Z',
        'latitude': latitude,
        'longitude': longitude,
        'count': count,
        'notes': 'Automated detection via Roboflow model',
    }

    # attach original image bytes for context
    with open(image_path, 'rb') as f:
        orig_bytes = f.read()

    # Trigger email only if detection count >= ALERT_MIN_COUNT
    if count >= ALERT_MIN_COUNT and ALERT_TO:
        msg = compose_email(pothole_info, attach_image_bytes=orig_bytes, annotated_bytes=annotated_bytes)
        ok = send_email_message(msg)
        if ok:
            logger.info("Alert email sent successfully.")
        else:
            logger.error("Failed to send alert email.")
    else:
        logger.info("No alert triggered (count < ALERT_MIN_COUNT or no recipients configured)")

    elapsed = time.time() - start
    logger.info("Done in %.2f sec", elapsed)


# ---------- CLI ----------

if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--image', '-i', required=True, help='Path to input image')
    parser.add_argument('--lat', type=float, help='Optional latitude')
    parser.add_argument('--lon', type=float, help='Optional longitude')
    args = parser.parse_args()

    if not os.path.exists(args.image):
        logger.error("Image path does not exist: %s", args.image)
        sys.exit(1)

    detect_and_alert(args.image, latitude=args.lat, longitude=args.lon)
