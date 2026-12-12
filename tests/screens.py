"""Synthetic phone screens for tests, drawn with OpenCV at 1080x2400."""

import cv2
import numpy as np

W, H = 1080, 2400
FONT = cv2.FONT_HERSHEY_SIMPLEX

def base(dark=False):
    bg = 18 if dark else 250
    fg = (235,235,235) if dark else (25,25,25)
    img = np.full((H, W, 3), bg, np.uint8)
    cv2.rectangle(img, (0,0), (W, 96), (40,40,40) if dark else (235,235,235), -1)      # status bar
    cv2.putText(img, "12:41", (40, 66), FONT, 1.3, fg, 3, cv2.LINE_AA)
    cv2.putText(img, "87%", (930, 66), FONT, 1.3, fg, 3, cv2.LINE_AA)
    cv2.rectangle(img, (0,96), (W, 260), (60,90,200), -1)                                # app bar
    cv2.putText(img, "Agent session", (60, 200), FONT, 1.8, (255,255,255), 4, cv2.LINE_AA)
    return img, fg

def chat(lines, dark=False, clock="12:41", battery="87%"):
    img, fg = base(dark)
    if clock != "12:41" or battery != "87%":
        cv2.rectangle(img, (0,0), (W, 96), (40,40,40) if dark else (235,235,235), -1)
        cv2.putText(img, clock, (40, 66), FONT, 1.3, fg, 3, cv2.LINE_AA)
        cv2.putText(img, battery, (930, 66), FONT, 1.3, fg, 3, cv2.LINE_AA)
    y = 360
    for text in lines:
        cv2.putText(img, text, (60, y), FONT, 1.25, fg, 3, cv2.LINE_AA)
        y += 70
    return img

def cursor(img, x, y):
    out = img.copy(); cv2.rectangle(out, (x, y-50), (x+3, y+10), (30,30,30), -1); return out

def spinner(img, angle, cx=540, cy=2000, r=28):
    out = img.copy(); cv2.ellipse(out, (cx,cy), (r,r), angle, 0, 270, (60,90,200), 6, cv2.LINE_AA); return out

def banner(img, text="Battery low: 15% remaining"):
    out = img.copy()
    cv2.rectangle(out, (30, 110), (W-30, 330), (245,245,245), -1)
    cv2.rectangle(out, (30, 110), (W-30, 330), (150,150,150), 3)
    cv2.putText(out, text, (70, 240), FONT, 1.3, (20,20,20), 3, cv2.LINE_AA)
    return out

def cookie(img):
    out = img.copy()
    cv2.rectangle(out, (0, 1900), (W, H), (255,255,255), -1)
    cv2.rectangle(out, (0, 1900), (W, H), (120,120,120), 3)
    cv2.putText(out, "We use cookies to improve your experience", (50, 2030), FONT, 1.2, (20,20,20), 3, cv2.LINE_AA)
    cv2.rectangle(out, (60, 2120), (500, 2260), (60,90,200), -1)
    cv2.putText(out, "Accept all", (120, 2210), FONT, 1.4, (255,255,255), 3, cv2.LINE_AA)
    return out

def touch_dot(img, x, y):
    out = img.copy(); cv2.circle(out, (x,y), 44, (255,255,255), -1, cv2.LINE_AA); cv2.circle(out, (x,y), 44, (120,120,120), 3, cv2.LINE_AA); return out

def to_i420(img):
    return cv2.cvtColor(img, cv2.COLOR_BGR2YUV_I420).reshape(-1)


def shrink(img, width=540):
    """Scale a screen down for faster tests."""
    height = int(round(img.shape[0] * width / img.shape[1]))
    return cv2.resize(img, (width, height), interpolation=cv2.INTER_AREA)


def other_app():
    """A completely different full screen, as opened by a mis-tap."""
    img = np.full((H, W, 3), 30, np.uint8)
    cv2.rectangle(img, (0, 96), (W, 300), (40, 160, 90), -1)
    cv2.putText(img, "Settings", (60, 230), FONT, 2.0, (255, 255, 255), 4, cv2.LINE_AA)
    for row in range(8):
        y = 420 + row * 220
        cv2.rectangle(img, (40, y), (W - 40, y + 170), (60, 60, 60), -1)
        cv2.putText(img, f"Option {row + 1}", (90, y + 105), FONT, 1.4, (230, 230, 230), 3, cv2.LINE_AA)
    return img
