# AUTO-GENERATED from server/states.py by scripts/gen_states.py — DO NOT EDIT.
# Regenerate with: make check-states
STATE_RGB = {
    'connecting': (34, 211, 238),
    'disconnecting': (148, 163, 184),
    'error': (239, 75, 75),
    'idle': (127, 214, 255),
    'listening': (34, 197, 94),
    'music': (167, 139, 250),
    'off': (0, 0, 0),
    'ready': (52, 211, 153),
    'speaking': (167, 139, 250),
    'success': (52, 211, 153),
    'thinking': (245, 165, 36),
    'tool': (249, 115, 22),
}
BOARD_STATES = ('connecting', 'disconnecting', 'error', 'idle', 'off', 'ready', 'success', 'thinking', 'tool')
REVERT_MS = {
    'disconnecting': 1200,
    'error': 1600,
    'listening': 6000,
    'ready': 1200,
    'success': 1200,
}
