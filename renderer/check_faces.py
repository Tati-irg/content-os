"""Post-render check: every slide with a photo must show a whole face, keep text off it, and keep it in the light
(Тата 2.11.2026: covers have dark gradients, a face half in shadow looks «наполовину демон, наполовину ангел»).
Light = median L* of the inner face: <35 fails («В ТЕНИ»), <40 or a strong light/shadow split warns («СВЕТ?», check by eye).
A slide with "scene": true (generated people, not Татьяна) is not light-checked.
Usage: python3 check_faces.py spec.json out_dir   (exit 1 if any slide fails)"""
import json, os, sys
import cv2
import numpy as np

spec, out = sys.argv[1], sys.argv[2]
slides = json.load(open(spec))['slides']
report_path = os.path.join(out, 'render_report.json')
report = json.load(open(report_path))['slides'] if os.path.exists(report_path) else []
MODEL = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'models', 'yunet.onnx')

def faces(img):
    h, w = img.shape[:2]
    det = cv2.FaceDetectorYN.create(MODEL, '', (w, h), 0.7)
    _, found = det.detect(img)
    return [] if found is None else [tuple(int(v) for v in f[:4]) for f in found]

bad = []
for i, s in enumerate(slides, 1):
    if not s.get('photo'):
        continue
    img = cv2.imread(os.path.join(out, f'slide_{i:02d}.png'))
    h, w = img.shape[:2]
    m = 8  # px margin: a face touching the slide edge counts as cut
    ok = [f for f in faces(img) if f[0] > m and f[1] > m and f[0] + f[2] < w - m and f[1] + f[3] < h - m]
    if not ok:
        print(f'slide {i:02d} {s["photo"]}: NO FACE')
        if s.get('layout') == 'cover':
            if float(s.get('zoom') or 1.6) > 1.05:
                print('AUTOFIX ' + json.dumps({
                    'slide': i, 'action': 'adjust_cover_crop',
                    'zoom': 1.0, 'focus': [50, 20],
                }, separators=(',', ':')))
            else:
                print('AUTOFIX ' + json.dumps({
                    'slide': i, 'action': 'replace_cover_photo',
                }, separators=(',', ':')))
        else:
            print('AUTOFIX ' + json.dumps({'slide': i, 'action': 'remove_internal_photo'}, separators=(',', ':')))
        bad.append(i)
        continue
    x, y, fw, fh = max(ok, key=lambda f: f[2] * f[3])
    # YuNet's rectangle may include hair and background around a close portrait.
    # Protect the actual facial-feature area, not the whole head: text may sit on
    # hair or above the head, but never over eyes, nose, mouth, or central face.
    inset_x = max(2, int(fw * .04))
    inset_top = max(2, int(fh * .05))
    inset_bottom = max(2, int(fh * .03))
    face = (x + inset_x, y + inset_top,
            x + fw - inset_x, y + fh - inset_bottom)
    boxes = report[i - 1].get('text_boxes', []) if i <= len(report) else []
    overlaps = []
    for box in boxes:
        bx1, by1 = box['x'], box['y']
        bx2, by2 = bx1 + box['width'], by1 + box['height']
        if min(face[2], bx2) > max(face[0], bx1) and min(face[3], by2) > max(face[1], by1):
            overlaps.append(box)
    if overlaps:
        print(f'slide {i:02d} {s["photo"]}: TEXT ON FACE ({len(overlaps)} line(s)): move text, crop, or choose another photo')
        if s.get('layout') == 'cover':
            margin, gap = 80, 28
            choices = [
                ('left', margin, max(0, face[0] - gap - margin)),
                ('right', face[2] + gap, max(0, w - margin - face[2] - gap)),
            ]
            side, left, width = max(choices, key=lambda choice: choice[2])
            if width >= 280:
                hint = {
                    'slide': i, 'action': 'move_cover_text', 'side': side,
                    'title_left': int(left), 'title_width': int(width),
                    'label_left': int(left), 'label_width': int(min(width, 500)),
                }
                if s.get('title_left') is not None:
                    hint['hide_cover_nav'] = True
                    hint['title_size'] = min(int(s.get('title_size') or 90), 68)
                print('AUTOFIX ' + json.dumps(hint, separators=(',', ':')))
        else:
            print('AUTOFIX ' + json.dumps({
                'slide': i, 'action': 'remove_internal_photo',
            }, separators=(',', ':')))
        bad.append(i)
        continue
    inner = cv2.cvtColor(img, cv2.COLOR_BGR2LAB)[y + fh // 5:y + fh, x + fw // 6:x + fw - fw // 6, 0].astype(float) * 100 / 255
    p25, med, p75 = np.percentile(inner, [25, 50, 75])
    light = f'light {med:.0f} (spread {p75 - p25:.0f})'
    if s.get('scene'):
        print(f'slide {i:02d} {s["photo"]}: OK, scene, {light}')
    elif med < 35:
        print(f'slide {i:02d} {s["photo"]}: В ТЕНИ, {light}: lighten the face (lighter photo, gradient away from the face, focus/_padL) or change photo')
        if s.get('layout') != 'cover':
            print('AUTOFIX ' + json.dumps({'slide': i, 'action': 'remove_internal_photo'}, separators=(',', ':')))
        bad.append(i)
    elif med < 40 or p75 - p25 > 30:
        print(f'slide {i:02d} {s["photo"]}: СВЕТ?, {light}: look by eye, half the face must not sink into shadow')
    else:
        print(f'slide {i:02d} {s["photo"]}: OK, {light}')
sys.exit(1 if bad else 0)
