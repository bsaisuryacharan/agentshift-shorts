"""Original cutaway animations. Normalized geometry, illustrative time and lighting."""
import math
import subprocess
from functools import lru_cache

import cv2
import numpy as np


def smooth(x):
    x = min(1, max(0, x))
    return x*x*(3-2*x)


@lru_cache(maxsize=2)
def studio():
    y, x = np.mgrid[-480:480, -270:270].astype('float32')
    r = np.hypot(x, y)
    a = np.arctan2(y, x)
    floor = np.clip(1-r/380, 0, 1)
    base = np.stack([13+36*floor, 8+22*floor, 5+12*floor], axis=2)
    def metal(light):
        return np.clip(light[..., None]*[1.09, 1.0, .90], 0, 255).astype('uint8')
    # Anisotropic brushed steel, two softboxes and a narrow edge light.
    shine = 42+65*np.cos(2*a+.7)**4+105*np.cos(3*a-1)**20+52*np.cos(a+2)**60
    for lo, hi in [(96,138), (214,252)]:
        edge = np.minimum(r-lo, hi-r)
        light = shine + 5*np.sin(r*2.9) + 105*np.exp(-((edge-2)/1.3)**2)
        light -= 42*np.exp(-((edge-6)/1.5)**2)
        mask = edge >= 0
        base[mask] = metal(light)[mask]
    t = (r>138)&(r<214)
    base[t] = metal(12+shine*.24+15*np.cos((r-176)/12))[t]
    y, x = np.mgrid[-38:39,-38:39].astype('float32')/38
    z = np.sqrt(np.maximum(0,1-x*x-y*y))
    u, v = 2*x*z, 2*y*z
    value = 27+95*z**2+88*np.tanh(-v*6)+130*np.exp(-((v+.65)/.18)**2)
    value += 160*np.exp(-((u-.74)/.11)**2)+110*(1-z)**3+90*np.exp(-((v-.7)/.09)**2)
    ball = metal(np.maximum(14, value))
    return base.astype('uint8'), ball, z>0


def bearing(t, zoom=1., cage=1., crowd=0.):
    """Stationary outer race. Cage speed = inner speed * 138 / (2 * 176).
    Crowding, available only in the comparison demo, is staged for clarity."""
    base, ball, mask = studio()
    frame = base.copy()
    phase = t*math.pi/4
    for i in range(8):
        a = phase*352/138 + i*math.pi/4
        cv2.line(frame, point(a,107), point(a,126), (41,34,28), 3, cv2.LINE_AA)
    if cage:
        layer = frame.copy()
        cv2.circle(layer,(270,480),176,(22,75,128),44,cv2.LINE_AA)
        cv2.circle(layer,(270,480),176,(56,144,229),39,cv2.LINE_AA)
        for j in range(10):
            a = phase + j*math.pi/5
            cv2.circle(layer,point(a,176),43,(76,181,253),-1,cv2.LINE_AA)
            cv2.circle(layer,point(a,176),40,(14,17,22),-1,cv2.LINE_AA)
            p = point(a+math.pi/10,176)
            cv2.circle(layer,p,7,(21,68,124),-1,cv2.LINE_AA)
            cv2.circle(layer,p,4,(162,224,255),-1,cv2.LINE_AA)
        frame = cv2.addWeighted(layer,cage,frame,1-cage,0)
    gap = math.pi/5*(1-crowd)+2*math.asin(38/176)*crowd
    for i in range(-5,5):
        a = phase+i*gap
        x,y = point(a,176)
        patch = frame[y-38:y+39,x-38:x+39]
        patch[mask] = ball[mask]
        # Small tracking mark on one rolling element.
        if i == 0:
            spin = -phase*176/38
            cv2.circle(frame,(x+round(23*math.cos(spin)),y+round(23*math.sin(spin))),4,(248,211,26),-1,cv2.LINE_AA)
    transform = cv2.getRotationMatrix2D((446,480),0,zoom)
    transform[0,2] -= (1-1/zoom)*190
    return cv2.warpAffine(frame,transform,(540,960),flags=cv2.INTER_CUBIC)


def point(a,r):
    return 270+round(r*math.cos(a)),480+round(r*math.sin(a))


def interference(t):
    """Illustrative pressure at the ear, with imperfect cancellation."""
    frame = np.full((960, 540, 3), (42, 28, 19), np.uint8)
    x = np.arange(46, 469)
    hum = 48*np.sin((x-46)*math.pi/78 - 5*t)
    anti = -hum*.89*smooth((t-.22)/.97)
    rows = [('ENGINE HUM', hum, (248, 222, 64)),
            ('ANTI-NOISE', anti, (72, 151, 255)),
            ('AT YOUR EAR', hum + anti, (154, 248, 174))]
    for i, (label, signal, color) in enumerate(rows):
        y = 282 + i*166
        cv2.putText(frame, label, (46, y-67), cv2.FONT_HERSHEY_DUPLEX,
                    .82, color, 2, cv2.LINE_AA)
        for grid in range(46, 469, 39):
            cv2.line(frame, (grid, y-51), (grid, y+51), (64, 46, 34))
        cv2.line(frame, (46, y), (468, y), (99, 78, 61))
        pts = np.column_stack((x, np.rint(y-signal))).astype(np.int32)
        cv2.polylines(frame, [pts], False, tuple(v//3 for v in color), 11, cv2.LINE_AA)
        cv2.polylines(frame, [pts], False, color, 4, cv2.LINE_AA)
        cv2.circle(frame, tuple(pts[195]), 7, (255, 255, 255), -1, cv2.LINE_AA)
    return frame


def cutaway(query, dest):
    wave = query.lower().strip() == 'anti noise waves'
    if not wave and query.lower().strip() not in ('ball bearing', 'ball bearings', 'ball bearing cage'):
        return None
    with subprocess.Popen(['ffmpeg','-v','error','-y','-f','rawvideo','-pix_fmt','bgr24','-s','540x960','-r','24','-i','-',
                           '-c:v','libx264','-crf','16','-pix_fmt','yuv420p',str(dest)], stdin=subprocess.PIPE) as process:
        for n in range(144):
            frame = interference(n/24) if wave else bearing(n/24, 1+1.15*(1-smooth(n/55)))
            process.stdin.write(frame.tobytes())
        process.stdin.close()
    if process.returncode:
        return None
    return dict(file=dest.name, id='anc-wave' if wave else 'bearing-cutaway',
                title='Active noise cancellation' if wave else 'Ball bearing cutaway', center='Agent Shift',
                license='Original illustration', source='Original animation by Agent Shift')
