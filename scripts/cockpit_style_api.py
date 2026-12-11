"""Local, authenticated settings for post-reply polishing."""

from app.style.clarity_rewrite import REWRITE_MODES, rewrite_mode_state, save_rewrite_mode

_PATH = "/api/style/rewrite"


def handle_style_api(request, path: str) -> bool:
    if path != _PATH or request.command not in ("GET", "POST"):
        return False
    if not request._check_host_and_origin(require_csrf_header=True):
        return True
    if request.server.auth.is_initialized() and not request._require_unlocked():
        return True
    request.server.touch_activity(clear_window_closed=True)
    data_dir = request.server.effective_data_dir
    if request.command == "POST":
        body = request._read_json_body()
        if body is None:
            return True
        mode = body.get("mode")
        if body.keys() != {"mode"} or not isinstance(mode, str) or mode not in REWRITE_MODES:
            request._send_json(400, {"ok": False, "error": "Invalid rewrite mode"})
            return True
        try:
            save_rewrite_mode(mode, data_dir)
        except (OSError, ValueError, RuntimeError):
            request._send_json(500, {"ok": False, "error": "Could not save rewrite mode"})
            return True
    request._send_json(200, rewrite_mode_state(data_dir))
    return True
