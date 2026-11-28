
"""
Server-side cattle presence detector.

Model:
    static/models/n_960_fp16.onnx

Runs on:
    EC2 CPU using ONNX Runtime

Purpose:
    Detect whether a cow is present in an image.
    This does NOT perform pose, orientation, head, horn or ear-tag detection.
"""

import os
import time
import threading
from pathlib import Path

import cv2
import numpy as np
import onnxruntime as ort


# ---------------------------------------------------------
# CONFIGURATION
# ---------------------------------------------------------

BASE_DIR = Path(__file__).resolve().parent.parent

MODEL_PATH = BASE_DIR / "static" / "models" / "n_960_fp16.onnx"

INPUT_SIZE = 960

CONF_THRESHOLD = 0.40
IOU_THRESHOLD = 0.45
MIN_AREA_FRACTION = 0.12

TARGET_CLASS_ID = 0

# Keep CPU usage controlled on the current 2-vCPU EC2 instance.
CPU_THREADS = int(os.getenv("CATTLE_MODEL_CPU_THREADS", "2"))


# ---------------------------------------------------------
# MODEL SESSION - LOAD ONLY ONCE
# ---------------------------------------------------------

_session = None
_session_lock = threading.Lock()


def get_session():
    """
    Load the ONNX model once and reuse it for future requests.
    """

    global _session

    if _session is not None:
        return _session

    with _session_lock:

        if _session is not None:
            return _session

        if not MODEL_PATH.exists():
            raise FileNotFoundError(
                f"Cattle detection model not found: {MODEL_PATH}"
            )

        print("[CATTLE DETECTOR] Loading ONNX model...")

        options = ort.SessionOptions()
        options.intra_op_num_threads = CPU_THREADS
        options.inter_op_num_threads = 1
        options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL

        session = ort.InferenceSession(
            str(MODEL_PATH),
            sess_options=options,
            providers=["CPUExecutionProvider"],
        )

        if session.get_providers()[0] != "CPUExecutionProvider":
            raise RuntimeError(
                "Cattle model is not running on CPUExecutionProvider"
            )

        input_info = session.get_inputs()[0]
        output_info = session.get_outputs()[0]

        print("[CATTLE DETECTOR] Model loaded successfully")
        print("[CATTLE DETECTOR] Provider:", session.get_providers())
        print("[CATTLE DETECTOR] Input:", input_info.name, input_info.shape)
        print("[CATTLE DETECTOR] Output:", output_info.name, output_info.shape)

        if input_info.shape != [1, 3, INPUT_SIZE, INPUT_SIZE]:
            raise RuntimeError(
                f"Unexpected model input shape: {input_info.shape}"
            )

        _session = session

    return _session


# ---------------------------------------------------------
# IMAGE DECODING
# ---------------------------------------------------------

def decode_image(image_bytes):
    """
    Decode uploaded image bytes into an OpenCV BGR image.
    """

    if not image_bytes:
        raise ValueError("Empty image received")

    image_array = np.frombuffer(image_bytes, dtype=np.uint8)

    image = cv2.imdecode(image_array, cv2.IMREAD_COLOR)

    if image is None:
        raise ValueError("Could not decode uploaded image")

    height, width = image.shape[:2]

    if width < 2 or height < 2:
        raise ValueError("Invalid image dimensions")

    return image


# ---------------------------------------------------------
# LETTERBOX PREPROCESSING
# ---------------------------------------------------------

def letterbox_image(image):
    """
    Resize image to 960x960 while preserving aspect ratio.

    Uses:
        Padding colour: RGB 114
        Resize: OpenCV INTER_LINEAR
        Centered padding
    """

    height, width = image.shape[:2]

    scale = min(
        INPUT_SIZE / width,
        INPUT_SIZE / height
    )

    # Match JavaScript Math.round behaviour.
    new_width = int(width * scale + 0.5)
    new_height = int(height * scale + 0.5)

    pad_x = (INPUT_SIZE - new_width) // 2
    pad_y = (INPUT_SIZE - new_height) // 2

    # OpenCV image is BGR.
    resized = cv2.resize(
        image,
        (new_width, new_height),
        interpolation=cv2.INTER_LINEAR
    )

    canvas = np.full(
        (INPUT_SIZE, INPUT_SIZE, 3),
        114,
        dtype=np.uint8
    )

    canvas[
        pad_y:pad_y + new_height,
        pad_x:pad_x + new_width
    ] = resized

    # BGR -> RGB
    canvas = cv2.cvtColor(canvas, cv2.COLOR_BGR2RGB)

    # HWC -> NCHW, normalize to 0-1.
    tensor = canvas.astype(np.float32) / 255.0

    tensor = np.transpose(
        tensor,
        (2, 0, 1)
    )

    tensor = np.expand_dims(tensor, axis=0)

    return tensor, scale, pad_x, pad_y


# ---------------------------------------------------------
# YOLO OUTPUT DECODING
# ---------------------------------------------------------

def decode_yolo_output(output, scale, pad_x, pad_y):
    """
    Decode model output.

    Expected output:
        [1, 5, 18900]

    Values:
        0 = center_x
        1 = center_y
        2 = width
        3 = height
        4 = cattle confidence
    """

    if output.ndim != 3 or output.shape[0] != 1:
        raise RuntimeError(
            f"Unexpected YOLO output dimensions: {output.shape}"
        )

    data = output[0]

    num_attributes, num_anchors = data.shape

    if num_attributes != 5:
        raise RuntimeError(
            f"Expected 5 output attributes, got {num_attributes}"
        )

    boxes = []
    scores = []

    for i in range(num_anchors):

        score = float(data[4, i])

        if score < CONF_THRESHOLD:
            continue

        cx = float(data[0, i])
        cy = float(data[1, i])
        box_width = float(data[2, i])
        box_height = float(data[3, i])

        x1 = (cx - box_width / 2 - pad_x) / scale
        y1 = (cy - box_height / 2 - pad_y) / scale

        x2 = (cx + box_width / 2 - pad_x) / scale
        y2 = (cy + box_height / 2 - pad_y) / scale

        boxes.append([x1, y1, x2, y2])
        scores.append(score)

    return boxes, scores


# ---------------------------------------------------------
# NON-MAXIMUM SUPPRESSION
# ---------------------------------------------------------

def calculate_iou(box_a, box_b):

    x1 = max(box_a[0], box_b[0])
    y1 = max(box_a[1], box_b[1])

    x2 = min(box_a[2], box_b[2])
    y2 = min(box_a[3], box_b[3])

    intersection = (
        max(0, x2 - x1) *
        max(0, y2 - y1)
    )

    area_a = (
        (box_a[2] - box_a[0]) *
        (box_a[3] - box_a[1])
    )

    area_b = (
        (box_b[2] - box_b[0]) *
        (box_b[3] - box_b[1])
    )

    union = area_a + area_b - intersection

    if union <= 0:
        return 0.0

    return intersection / union


def non_max_suppression(boxes, scores):
    """
    Keep the highest-confidence boxes and suppress overlapping boxes.
    """

    indexes = sorted(
        range(len(scores)),
        key=lambda i: scores[i],
        reverse=True
    )

    keep = []

    while indexes:

        current = indexes.pop(0)

        keep.append(current)

        remaining = []

        for index in indexes:

            iou = calculate_iou(
                boxes[current],
                boxes[index]
            )

            if iou <= IOU_THRESHOLD:
                remaining.append(index)

        indexes = remaining

    return keep


# ---------------------------------------------------------
# MAIN DETECTION FUNCTION
# ---------------------------------------------------------

def detect_cow(image_bytes):
    """
    Main function called by the FastAPI detection endpoint.

    Input:
        Raw image bytes.

    Returns:
        Detection status, confidence, bounding box and inference time.

    Does not save images or write to the database.
    """

    start_time = time.perf_counter()

    # 1. Decode incoming image.
    image = decode_image(image_bytes)

    original_height, original_width = image.shape[:2]

    frame_area = original_width * original_height

    # 2. Preprocess image.
    tensor, scale, pad_x, pad_y = letterbox_image(image)

    # 3. Load/reuse model.
    session = get_session()

    input_name = session.get_inputs()[0].name
    output_name = session.get_outputs()[0].name

    # 4. Run inference.
    inference_start = time.perf_counter()

    output = session.run(
        [output_name],
        {input_name: tensor}
    )[0]

    inference_ms = (
        time.perf_counter() - inference_start
    ) * 1000

    # 5. Decode YOLO predictions.
    boxes, scores = decode_yolo_output(
        output,
        scale,
        pad_x,
        pad_y
    )

    # 6. Apply NMS.
    keep = non_max_suppression(boxes, scores)

    # 7. Apply minimum bounding-box area.
    valid_detections = []

    for index in keep:

        x1, y1, x2, y2 = boxes[index]

        box_area = (
            max(0, x2 - x1) *
            max(0, y2 - y1)
        )

        area_fraction = box_area / frame_area

        if area_fraction >= MIN_AREA_FRACTION:

            valid_detections.append({
                "confidence": float(scores[index]),
                "box": {
                    "x1": round(x1, 2),
                    "y1": round(y1, 2),
                    "x2": round(x2, 2),
                    "y2": round(y2, 2),
                }
            })

    # 8. Select highest-confidence valid detection.
    valid_detections.sort(
        key=lambda item: item["confidence"],
        reverse=True
    )

    total_ms = (
        time.perf_counter() - start_time
    ) * 1000

    if valid_detections:

        best = valid_detections[0]

        return {
            "detected": True,
            "confidence": round(best["confidence"], 4),
            "confidence_percent": round(
                best["confidence"] * 100, 2
            ),
            "box": best["box"],
            "image_width": original_width,
            "image_height": original_height,
            "inference_ms": round(inference_ms, 2),
            "total_ms": round(total_ms, 2),
        }

    return {
        "detected": False,
        "confidence": 0.0,
        "confidence_percent": 0.0,
        "box": None,
        "image_width": original_width,
        "image_height": original_height,
        "inference_ms": round(inference_ms, 2),
        "total_ms": round(total_ms, 2),
    }
