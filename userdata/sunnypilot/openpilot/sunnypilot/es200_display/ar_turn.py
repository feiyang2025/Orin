"""Draw shared turn geometry on the Car TV canvas."""
import cv2
import numpy as np

from openpilot.sunnypilot.carrot_web.fusion import Guidance as Guidance, anchor as anchor


GOLD = (253, 224, 71)


def draw_turn(roi, view, turn):
  action, d, point = turn
  h, w = roi.shape[:2]
  x, y = w//2, int(.30*h)
  if point is not None:
    u, v = map(int, view.project(point))
    if 73 <= u < w-73 and 158 <= v < h:
      x, y = u, v-43
      cv2.line(roi, (x, y+21), (u, v), GOLD, 3, cv2.LINE_AA)
  cv2.rectangle(roi, (x-70,y-21), (x+70,y+21), (13,21,31), -1)
  cv2.rectangle(roi, (x-70,y-21), (x+70,y+21), GOLD, 2, cv2.LINE_AA)
  text = f"{int(d+.5)}m"
  labels = {19:"IN", "exit":"OUT", 20:"END"}
  if action in labels:
    cv2.putText(roi, labels[action], (x-63,y+7), 0, .66, GOLD, 2, cv2.LINE_AA)
  else:
    sign = -1 if action in (1,3,5,7,9,11,14,16) else 1
    path = [(0,12),(0,-12)]
    if action in (1,2):
      path = [(9,12),(9,-9),(-11,-9)]
      sign *= -1
    elif action == 7:
      path = [(-10,12),(-10,-7),(-5,-12),(6,-12),(11,-7),(11,9)]
    elif action in (5,6):
      path = [(-10,12),(-10,-10),(11,10)]
    elif action not in (12,17):
      path = [(-9,12),(11,-10)]
    pts = [(x-42+sign*a, y+b) for a,b in path]
    cv2.polylines(roi, [np.int32(pts)], False, GOLD, 3, cv2.LINE_AA)
    cv2.arrowedLine(roi, pts[-2], pts[-1], GOLD, 3, cv2.LINE_AA, tipLength=.42)
  cv2.putText(roi, text, (x-10,y+8), 0, .82, GOLD, 2, cv2.LINE_AA)
