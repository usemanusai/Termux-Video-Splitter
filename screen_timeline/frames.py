"""Frame container and image helpers shared by capture, detection and storage."""

from __future__ import annotations

from dataclasses import dataclass

import cv2
import numpy as np


@dataclass(frozen=True)
class Frame:
    """One decoded video frame in planar YUV 4:2:0 (I420) layout.

    ``ts_ms`` is epoch milliseconds for live capture and presentation time in
    milliseconds for imported video. ``data`` is a flat uint8 array holding the
    Y plane followed by the U and V planes, exactly as ffmpeg writes it.
    """

    ts_ms: int
    width: int
    height: int
    data: np.ndarray
    segment: int = 0

    @property
    def luma(self) -> np.ndarray:
        """Full-resolution brightness plane as a zero-copy 2-D view."""
        return self.data[: self.width * self.height].reshape(self.height, self.width)


def i420_size(width: int, height: int) -> int:
    """Byte size of one I420 frame, valid for odd dimensions as well."""
    chroma_w = (width + 1) // 2
    chroma_h = (height + 1) // 2
    return width * height + 2 * chroma_w * chroma_h


def to_bgr(frame: Frame) -> np.ndarray:
    """Convert an I420 frame to a BGR image for encoding."""
    if frame.width % 2 or frame.height % 2:
        raise ValueError(f"I420 conversion needs even dimensions, got {frame.width}x{frame.height}")
    planar = frame.data.reshape(frame.height * 3 // 2, frame.width)
    return cv2.cvtColor(planar, cv2.COLOR_YUV2BGR_I420)


_EXTENSIONS = {"jpg": ".jpg", "webp": ".webp", "png": ".png"}


def image_extension(image_format: str) -> str:
    return _EXTENSIONS[image_format]


def encode_image(frame: Frame, image_format: str, quality: int, max_width: int = 0) -> bytes:
    """Encode a frame as JPEG, WebP or PNG and return the file bytes.

    ``max_width`` of 0 keeps the native resolution. A positive value downsizes
    wider frames with area interpolation, which keeps text edges legible.
    """
    image = to_bgr(frame)
    if max_width and frame.width > max_width:
        scale = max_width / frame.width
        new_size = (max_width, max(2, int(round(frame.height * scale))))
        image = cv2.resize(image, new_size, interpolation=cv2.INTER_AREA)
    if image_format == "jpg":
        params = [cv2.IMWRITE_JPEG_QUALITY, int(quality)]
    elif image_format == "webp":
        params = [cv2.IMWRITE_WEBP_QUALITY, int(quality)]
    elif image_format == "png":
        params = [cv2.IMWRITE_PNG_COMPRESSION, 6]
    else:
        raise ValueError(f"unsupported image format: {image_format}")
    ok, buffer = cv2.imencode(image_extension(image_format), image, params)
    if not ok:
        raise RuntimeError(f"image encoder failed for format {image_format}")
    return buffer.tobytes()
