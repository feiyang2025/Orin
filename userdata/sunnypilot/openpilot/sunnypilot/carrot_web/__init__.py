"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
"""sunnypilot Vision web viewer.

The browser page lives in ``web``. ``server`` is the standard-library HTTP
composition root: it serves the page, forwards ``/stream`` to the local
``webrtcd`` and exposes a compact HUD snapshot over ``/api/state``. The generic
upstream ``system/webrtc`` daemon is deliberately left alone so livestreaming
and bridging keep their original lifecycle.
"""
