"""In-process client for exercising the real encrypted dispatch boundary."""

from core.peer_crypto import load_relay_box_key
from core.secure_relay import open_reply, seal_request


def relay_wire(hub, path, payload, caller):
    public = load_relay_box_key(hub.data_dir)[1]
    raw, key = seal_request(public, path, payload, caller)

    def decode(code, result):
        return code, open_reply(key, raw, result) if code == 200 else result

    return raw, decode
