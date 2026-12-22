"""TASK-026 duration policy. Preserve immutable historical 5–7s packs."""
NEW_SECONDS = 15
LEGACY_SECONDS = (5, 6, 7)

def valid_duration(value):
    return type(value) in (int,float) and (5 <= value <= 7 or value == NEW_SECONDS)

def valid_render_request(value):
    return type(value) is int and value in (*LEGACY_SECONDS,NEW_SECONDS)

def valid_frames(count,fps):
    return 5*fps <= count <= 7*fps or count == NEW_SECONDS*fps
