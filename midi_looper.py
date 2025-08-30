import mido
import random
import time
import threading
import sys
import tty
import termios
import select
import os

# =========================
# Global Config
# =========================
CONFIG = {
    "midi": {"bpm": 120, "step_resolution": 4, "lead_octave_shift_start": 0},
    "chords": {
        "loop_bars_choices": [2, 4, 8],
        "loop_bars_weights": [0.3, 0.5, 0.2],
        "register_low": 48,   # C3
        "register_high": 76,  # E5
        "allow_arps": False,  # chords as block voicings only
        "allow_rests": True,
        "rest_prob": 0.12,
        "anticipation_prob": 0.15,
        "extensions_prob": {"p7": 0.45, "add9": 0.35, "sus": 0.15},
        "rhythm_presets": [[16], [8, 8], [4, 4, 4, 4], [3, 1, 4, 8]],
        "rhythm_weights": [0.2, 0.3, 0.35, 0.15],
    },
    "bass": {
        "loop_bars_choices": [1, 2, 4],
        "loop_bars_weights": [0.5, 0.35, 0.15],
        "follow_chords": True,
        "register_low": 36,
        "register_high": 55,
        "eighth_bounce_prob": 0.25,
        "passing_prob_half": 0.7,
        "passing_prob_last": 0.6,
        "octave_hop_prob": 0.25,
    },
    "lead": {
        "loop_len_choices": [16, 8, 4, 32],  # 16ths
        "loop_len_weights": [0.5, 0.25, 0.125, 0.125],
        "note_prob": 0.3,
        "edit_count": 2,  # how many notes to add/remove per LEFT/RIGHT press
    },
    "drums": {
        "ghost_kick_prob": 0.25,
        "rimshot_prob_offbeat": 0.4,
        "hi_hat_density_closed": 0.2,
        "hi_hat_density_open": 0.2,
        "tom_prob_low": 0.10,
        "tom_prob_mid": 0.08,
        "tom_prob_high": 0.08,
        "crash_prob": 0.07,
        "ride_prob": 0.07,
    },
    "reharm": {
        "enable": True,
        "borrowed_iv_prob": 0.25,
        "sec_dom_before_V_prob": 0.20,
        "minor_IV_lift_prob": 0.20,
    }
}

# =========================
# Derived timing
# =========================
BPM = CONFIG["midi"]["bpm"]
STEP_RESOLUTION = CONFIG["midi"]["step_resolution"]
STEPS_PER_BAR = STEP_RESOLUTION * 4
BEAT_DURATION = 60 / BPM / STEP_RESOLUTION
lead_octave_shift = [CONFIG["midi"]["lead_octave_shift_start"]]

# Channels
CHANNELS = {'drum': 9, 'bass': 2, 'lead': 3, 'chords': 5}

DRUM_PARTS = {
    'kick': [36], 'snare': [38], 'clap': [39], 'rimshot': [37],
    'hats': [42, 46], 'toms': [41, 45, 50], 'cymbals': [49, 51],
}

# Scales
SCALE_PRESETS = {
    'C Major': [60, 62, 64, 65, 67, 69, 71],
    'A Minor': [57, 59, 60, 62, 64, 65, 67],
    'C Minor': [60, 62, 63, 65, 67, 68, 70],
    'E Phrygian': [64, 65, 67, 69, 71, 72, 74],
    'G Pentatonic': [67, 69, 71, 74, 76],
    'E Blues': [64, 67, 69, 70, 71, 74],
    'D Dorian': [62, 64, 65, 67, 69, 71, 72],
    'F Lydian': [65, 67, 69, 71, 72, 74, 76],
    'B Locrian': [71, 72, 74, 76, 77, 79, 81],
    'G Mixolydian': [67, 69, 71, 72, 74, 76, 77],
    'A Harmonic Minor': [57, 59, 60, 62, 64, 65, 69],
    'C Melodic Minor': [60, 62, 63, 65, 67, 69, 71],
    'D Egyptian': [62, 65, 67, 69, 72],
    'F Hungarian Minor': [65, 67, 68, 72, 73, 74, 77],
    'G Whole Tone': [67, 69, 71, 73, 75, 77],
    'A Japanese': [57, 59, 60, 64, 65]
}

ARRANGER = {"chord_roots_16ths": []}
state_lock = threading.Lock()

# ============= Console logging (fix alignment) =============
CSI = "\x1b["
def log(msg):
    """Erase current line and print msg from column 0."""
    sys.stdout.write("\r" + CSI + "2K" + str(msg) + "\n")
    sys.stdout.flush()

def log_multiline(lines):
    for line in lines:
        log(line)

# =========================
# Helpers
# =========================
def clamp_note(n):
    return max(0, min(127, int(n)))

def print_loop_summary(role, pattern):
    note_names = ['C','C#','D','D#','E','F','F#','G','G#','A','A#','B']
    step_notes = []
    for note in pattern:
        if note is None:
            step_notes.append('-')
        else:
            if isinstance(note, list):
                labels = []
                for n in note:
                    val = n[0] if isinstance(n, tuple) else n
                    val = clamp_note(val)
                    labels.append(note_names[val % 12] + str(val // 12 - 1))
                label = '+'.join(labels)
            else:
                n = note[0] if isinstance(note, tuple) else note
                n = clamp_note(n)
                label = note_names[n % 12] + str(n // 12 - 1)
            step_notes.append(label)
    bars = max(1, len(pattern) // STEPS_PER_BAR) if pattern else 1
    log_multiline([
        f"{role.capitalize()} loop length: {bars} bar{'s' if bars != 1 else ''}",
        f"{role.capitalize()} notes: {' '.join(step_notes)}",
        ""
    ])

def safe_send(port, msg):
    try:
        port.send(msg)
    except Exception:
        pass

# ---------- Robust terminal input ----------
def init_terminal():
    """Put terminal into raw mode once and return (fd, old_settings)."""
    fd = sys.stdin.fileno()
    old_settings = termios.tcgetattr(fd)
    tty.setraw(fd)  # raw mode: we manage everything
    return fd, old_settings

def restore_terminal(fd, old_settings):
    termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)

def read_key_event(fd):
    """
    Read a full key event from fd.
    Returns (kind, value) where kind in:
      'CHAR', 'KEY_UP', 'KEY_DOWN', 'KEY_LEFT', 'KEY_RIGHT',
      'KEY_DELETE', 'KEY_BACKSPACE', 'ESC_OTHER'
    """
    # always read at least 1 byte
    c = os.read(fd, 1).decode(errors='ignore')

    # Backspace (ASCII 127)
    if c == '\x7f':
        return ('KEY_BACKSPACE', None)

    # Regular character
    if c != '\x1b':
        return ('CHAR', c)

    # ESC sequence: gather any subsequent bytes with short timeout
    seq = c
    while True:
        r, _, _ = select.select([fd], [], [], 0.02)
        if r:
            seq += os.read(fd, 1).decode(errors='ignore')
        else:
            break

    # Map the sequences we care about
    if seq == '\x1b':
        return ('ESC_OTHER', None)
    if seq == '\x1b[A':
        return ('KEY_UP', None)
    if seq == '\x1b[B':
        return ('KEY_DOWN', None)
    if seq == '\x1b[C':
        return ('KEY_RIGHT', None)
    if seq == '\x1b[D':
        return ('KEY_LEFT', None)

    # Forward Delete variants (ESC [ 3 ~, with optional modifiers)
    if seq.startswith('\x1b[') and seq.endswith('~') and '[3' in seq:
        return ('KEY_DELETE', None)

    # Modifier arrow variants like ESC [ 1 ; 2 A/B/C/D
    if seq.startswith('\x1b[') and seq.endswith('A'):
        return ('KEY_UP', None)
    if seq.startswith('\x1b[') and seq.endswith('B'):
        return ('KEY_DOWN', None)
    if seq.startswith('\x1b[') and seq.endswith('C'):
        return ('KEY_RIGHT', None)
    if seq.startswith('\x1b[') and seq.endswith('D'):
        return ('KEY_LEFT', None)

    return ('ESC_OTHER', None)

def is_prob(p): return random.random() < p

def scale_pitch_classes(scale):
    pcs = []
    for n in scale:
        pc = n % 12
        if pc not in pcs:
            pcs.append(pc)
    return pcs

def diatonic_triad_pcs(scale_pcs, degree):
    L = len(scale_pcs)
    root = scale_pcs[degree % L]
    third = scale_pcs[(degree + 2) % L]
    fifth = scale_pcs[(degree + 4) % L]
    triad = [root, third, fifth]
    p7 = CONFIG["chords"]["extensions_prob"]["p7"]
    p9 = CONFIG["chords"]["extensions_prob"]["add9"]
    ps = CONFIG["chords"]["extensions_prob"]["sus"]
    if is_prob(p7) and L >= 4: triad.append(scale_pcs[(degree + 6) % L])
    if is_prob(p9) and L >= 5: triad.append(scale_pcs[(degree + 1) % L])
    if is_prob(ps):
        triad[1] = scale_pcs[(degree + (1 if is_prob(0.5) else 3)) % L]
    out = []
    for pc in triad:
        if pc not in out: out.append(pc)
    return out

def voice_lead_to_register(prev_voicing, pcs, target_low=None, target_high=None):
    if not pcs: return []
    if target_low is None:  target_low = CONFIG["chords"]["register_low"]
    if target_high is None: target_high = CONFIG["chords"]["register_high"]
    center = round(sum(prev_voicing) / len(prev_voicing)) if prev_voicing else (target_low + target_high) // 2
    voiced = []
    for pc in pcs:
        k = round((center - pc) / 12); n = pc + 12 * k
        while n < target_low:  n += 12
        while n > target_high: n -= 12
        voiced.append(n)
    voiced.sort()
    while voiced and (max(voiced) - min(voiced)) > 16:
        if abs(max(voiced) - center) > abs(min(voiced) - center):
            i = voiced.index(max(voiced)); voiced[i] -= 12
        else:
            i = voiced.index(min(voiced)); voiced[i] += 12
        voiced.sort()
    return voiced

def choose_scale():
    scale_name, scale = random.choice(list(SCALE_PRESETS.items()))
    log(f"\n🎶 Scale: {scale_name}")
    return scale, scale_name

def guess_mode_from_name(name):
    n = (name or "").lower()
    if any(k in n for k in ['minor','phrygian','locrian','dorian','hungarian','egyptian']):
        return 'minorish'
    return 'majorish'

PROGRESSIONS_MAJOR = [[0,4,5,3],[0,5,3,4],[0,1,4,0],[0,3,4,0],[0,4,0,5]]
PROGRESSIONS_MINOR = [[0,5,3,4],[0,4,5,0],[0,6,5,4],[0,3,4,0]]
MARKOV_NEXT = {0:[4,3,5,2],3:[4,0,5],4:[0,3,5],5:[3,4,0],2:[4,0],6:[5,0],1:[4,0]}

def evolve_progression(seq, bars_wanted):
    out = []; i = 0; last = seq[0]
    while len(out) < bars_wanted:
        d = seq[i] if i < len(seq) else random.choice(MARKOV_NEXT.get(last,[0,4,3]))
        if is_prob(0.2) and out: out[-1], d = d, out[-1]
        out.append(d); last = d; i += 1
    return out

# =========================
# Drum part mutators
# =========================
def drum_remove_part_at_step(step_list, part_notes):
    if not step_list: return step_list
    new = []
    for item in step_list:
        note_val = item[0] if isinstance(item, tuple) else item
        if note_val not in part_notes:
            new.append(item)
    return new if new else None

def drum_add_kick(pattern):
    LOOP_LENGTH = STEPS_PER_BAR
    for i in range(LOOP_LENGTH):
        step = i % STEPS_PER_BAR
        pattern[i] = drum_remove_part_at_step(pattern[i], DRUM_PARTS['kick'])
        if step in [0,4,8,12]:
            pattern[i] = (pattern[i] or []); pattern[i].append((36, random.randint(100,120)))
    ghost_step = random.choice([13,14])
    if random.random() < CONFIG["drums"]["ghost_kick_prob"]:
        i = ghost_step; pattern[i] = (pattern[i] or []); pattern[i].append((36, random.randint(50,70)))

def drum_add_snare(pattern):
    LOOP_LENGTH = STEPS_PER_BAR
    for i in range(LOOP_LENGTH):
        step = i % STEPS_PER_BAR
        pattern[i] = drum_remove_part_at_step(pattern[i], DRUM_PARTS['snare'])
        if step in [4,12]:
            pattern[i] = (pattern[i] or []); pattern[i].append((38, random.randint(90,120)))

def drum_add_clap(pattern):
    LOOP_LENGTH = STEPS_PER_BAR
    for i in range(LOOP_LENGTH):
        step = i % STEPS_PER_BAR
        pattern[i] = drum_remove_part_at_step(pattern[i], DRUM_PARTS['clap'])
        if step in [4,12]:
            pattern[i] = (pattern[i] or []); pattern[i].append((39, random.randint(90,120)))

def drum_add_rimshot(pattern):
    LOOP_LENGTH = STEPS_PER_BAR
    for i in range(LOOP_LENGTH):
        step = i % STEPS_PER_BAR
        pattern[i] = drum_remove_part_at_step(pattern[i], DRUM_PARTS['rimshot'])
        if step not in [0,4,8,12] and random.random() < CONFIG["drums"]["rimshot_prob_offbeat"]:
            pattern[i] = (pattern[i] or []); pattern[i].append((37, random.randint(50,100)))

def drum_add_hats(pattern):
    LOOP_LENGTH = STEPS_PER_BAR
    for i in range(LOOP_LENGTH):
        pattern[i] = drum_remove_part_at_step(pattern[i], DRUM_PARTS['hats'])
    hi_hat_loop = [None] * 4
    while all(step is None for step in hi_hat_loop):
        for i in range(4):
            r = random.random()
            if r < CONFIG["drums"]["hi_hat_density_closed"]:
                hi_hat_loop[i] = (42, random.randint(60,110))
            elif r < CONFIG["drums"]["hi_hat_density_closed"] + CONFIG["drums"]["hi_hat_density_open"]:
                hi_hat_loop[i] = (46, random.randint(80,120))
            else:
                hi_hat_loop[i] = None
    for i in range(LOOP_LENGTH):
        hit = hi_hat_loop[i % 4]
        if hit:
            pattern[i] = (pattern[i] or []); pattern[i].append(hit)

def drum_add_toms(pattern):
    LOOP_LENGTH = STEPS_PER_BAR
    for i in range(LOOP_LENGTH):
        pattern[i] = drum_remove_part_at_step(pattern[i], DRUM_PARTS['toms'])
        r = random.random()
        if r < CONFIG["drums"]["tom_prob_low"]:
            pattern[i] = (pattern[i] or []); pattern[i].append((41, random.randint(80,120)))
        elif r < CONFIG["drums"]["tom_prob_low"] + CONFIG["drums"]["tom_prob_mid"]:
            pattern[i] = (pattern[i] or []); pattern[i].append((45, random.randint(80,120)))
        elif r < CONFIG["drums"]["tom_prob_low"] + CONFIG["drums"]["tom_prob_mid"] + CONFIG["drums"]["tom_prob_high"]:
            pattern[i] = (pattern[i] or []); pattern[i].append((50, random.randint(80,120)))

def drum_add_cymbals(pattern):
    LOOP_LENGTH = STEPS_PER_BAR
    for i in range(LOOP_LENGTH):
        pattern[i] = drum_remove_part_at_step(pattern[i], DRUM_PARTS['cymbals'])
        r = random.random()
        if r < CONFIG["drums"]["crash_prob"]:
            pattern[i] = (pattern[i] or []); pattern[i].append((49, random.randint(90,127)))
        elif r < CONFIG["drums"]["crash_prob"] + CONFIG["drums"]["ride_prob"]:
            pattern[i] = (pattern[i] or []); pattern[i].append((51, random.randint(90,127)))

def drum_cleanup(pattern):
    for i in range(len(pattern)):
        if isinstance(pattern[i], list) and len(pattern[i]) == 0:
            pattern[i] = None

# --- FREE randomizer for drum parts (Q/W/E/R/T/Y/U) ---
def drum_randomize_part_free(pattern, part):
    """Wipe the given part and place hits randomly across the bar (16 steps)."""
    LOOP_LENGTH = STEPS_PER_BAR
    notes = DRUM_PARTS[part]
    # remove existing occurrences of this part
    for i in range(LOOP_LENGTH):
        pattern[i] = drum_remove_part_at_step(pattern[i], notes)

    # density selection per part
    if part == 'hats':
        min_hits, max_hits = 6, 14
    elif part == 'kick':
        min_hits, max_hits = 2, 8
    elif part in ('snare', 'clap', 'rimshot'):
        min_hits, max_hits = 2, 8
    elif part == 'toms':
        min_hits, max_hits = 1, 6
    elif part == 'cymbals':
        min_hits, max_hits = 1, 4
    else:
        min_hits, max_hits = 2, 8

    hits = random.randint(min_hits, max_hits)
    chosen_steps = random.sample(range(LOOP_LENGTH), k=hits)

    for step in chosen_steps:
        if pattern[step] is None: pattern[step] = []
        note = random.choice(notes)
        vel = random.randint(50, 127)
        pattern[step].append((note, vel))

    # small chance to add a second hit at a random chosen step (cluster)
    if random.random() < 0.25:
        step = random.choice(chosen_steps)
        if pattern[step] is None: pattern[step] = []
        note = random.choice(notes)
        vel = random.randint(40, 120)
        pattern[step].append((note, vel))

# =========================
# Lead editing helpers (LEFT/RIGHT arrows)
# =========================
def lead_add_notes_inplace(pattern, scale, count=None):
    if pattern is None or not isinstance(pattern, list):
        return
    if count is None: count = CONFIG["lead"]["edit_count"]
    empty_idxs = [i for i, v in enumerate(pattern) if v is None]
    if not empty_idxs:
        return
    k = min(count, len(empty_idxs))
    for i in random.sample(empty_idxs, k=k):
        pattern[i] = random.choice(scale)

def lead_remove_notes_inplace(pattern, count=None):
    if pattern is None or not isinstance(pattern, list):
        return
    if count is None: count = CONFIG["lead"]["edit_count"]
    note_idxs = [i for i, v in enumerate(pattern) if v is not None]
    if not note_idxs:
        return
    k = min(count, len(note_idxs))
    for i in random.sample(note_idxs, k=k):
        pattern[i] = None

# =========================
# Playback loop
# =========================
def play_loop_forever(port, patterns, muted, drum_muted, stop_flag):
    role_steps = {role: 0 for role in CHANNELS}
    last_notes = {role: None for role in CHANNELS}

    while not stop_flag[0]:
        with state_lock:
            local_muted = muted.copy()
            local_drum_muted = drum_muted.copy()
            local_patterns = {k: (v[:] if isinstance(v, list) else v) for k, v in patterns.items()}

        for role, channel in CHANNELS.items():
            if local_muted.get(role, False):
                continue
            pat = local_patterns.get(role) or []
            if not pat:
                continue

            step_idx = role_steps[role] % len(pat)
            current_note = pat[step_idx]

            # Apply octave shift to lead at playback time, and clamp 0–127
            if role == 'lead' and current_note is not None:
                if isinstance(current_note, list):
                    current_note = [clamp_note(n + lead_octave_shift[0]) for n in current_note]
                else:
                    current_note = clamp_note(current_note + lead_octave_shift[0])

            previous_note = last_notes[role]

            if current_note != previous_note:
                if previous_note:
                    notes = previous_note if isinstance(previous_note, list) else [previous_note]
                    for n in notes:
                        note_val = n[0] if isinstance(n, tuple) else n
                        note_val = clamp_note(note_val)
                        safe_send(port, mido.Message('note_off', note=note_val, velocity=0, channel=channel))

                if current_note:
                    notes = current_note if isinstance(current_note, list) else [current_note]
                    if role == 'drum':
                        notes = [n for n in notes if not any(
                            (n[0] if isinstance(n, tuple) else n) in DRUM_PARTS[part] and local_drum_muted[part]
                            for part in DRUM_PARTS)]
                    for n in notes:
                        if isinstance(n, tuple):
                            note_val, velocity = n
                            note_val = clamp_note(note_val)
                        else:
                            note_val, velocity = clamp_note(n), 100
                        safe_send(port, mido.Message('note_on', note=note_val, velocity=velocity, channel=channel))

                last_notes[role] = current_note

            role_steps[role] = (role_steps[role] + 1) % max(1, len(pat))

        time.sleep(BEAT_DURATION)

# =========================
# Note killers
# =========================
def stop_all_notes(port):
    for ch in CHANNELS.values():
        for n in range(21, 109):
            safe_send(port, mido.Message('note_off', note=n, velocity=0, channel=ch))

# =========================
# Pattern generators
# =========================
def generate_pattern(scale, role, scale_name=None):
    if role == 'drum':
        LOOP_LENGTH = STEPS_PER_BAR
        pattern = [None for _ in range(LOOP_LENGTH)]
        # default starter drum kit (can be overwritten by Q..U free randomizers)
        drum_add_kick(pattern)
        drum_add_snare(pattern)
        drum_add_rimshot(pattern)
        drum_add_hats(pattern)
        drum_add_toms(pattern)
        drum_add_cymbals(pattern)
        drum_cleanup(pattern)
        print_loop_summary(role, pattern); return pattern

    elif role == 'bass':
        bass_bars = random.choices(CONFIG["bass"]["loop_bars_choices"], weights=CONFIG["bass"]["loop_bars_weights"])[0]
        LOOP_LENGTH = bass_bars * STEPS_PER_BAR
        pattern = [None for _ in range(LOOP_LENGTH)]
        roots = ARRANGER.get("chord_roots_16ths") or []
        have_roots = len(roots) > 0
        LOW = CONFIG["bass"]["register_low"]; HIGH = CONFIG["bass"]["register_high"]

        def pick_passing(a, b):
            if a is None or b is None: return None
            step = random.choice([2,2,2,3,1]); direction = 1 if (b >= a) else -1
            cand = a + direction * step
            scale_set = {n % 12 for n in scale}
            options = [cand + k for k in (-1,0,1,2,-2) if ((cand + k) % 12) in scale_set]
            x = (min(options, key=lambda n: abs(n - a)) if options else cand)
            while x < LOW: x += 12
            while x > HIGH: x -= 12
            return x

        for bar in range(bass_bars):
            base = bar * STEPS_PER_BAR
            if have_roots and len(roots) >= base + 1:
                r0 = roots[base] if base < len(roots) else None
                r8 = roots[base + 8] if (base + 8) < len(roots) else r0
            else:
                low_notes = [n - 24 for n in scale if LOW <= n - 24 <= HIGH]
                r0 = random.choice(low_notes) if low_notes else LOW + 4
                r8 = random.choice(low_notes) if low_notes else r0

            if random.random() < CONFIG["bass"]["octave_hop_prob"] and r8 is not None:
                r8 = r8 + random.choice([-12, 12])
                if r8 < LOW:  r8 += 12
                if r8 > HIGH: r8 -= 12

            pattern[base + 0] = r0
            pattern[base + 8] = r8
            if random.random() < CONFIG["bass"]["passing_prob_half"]:
                pattern[base + 4] = pick_passing(r0, r8)
            if random.random() < CONFIG["bass"]["passing_prob_last"]:
                pattern[base + 12] = pick_passing(r8, r0)

            if random.random() < CONFIG["bass"]["eighth_bounce_prob"]:
                for i in (2,6,10,14):
                    if random.random() < 0.5:
                        anchor = r0 if i < 8 else r8
                        if anchor is not None:
                            step = random.choice([-2,2])
                            bounce = anchor + step
                            while bounce < LOW:  bounce += 12
                            while bounce > HIGH: bounce -= 12
                            pattern[base + i] = bounce

        print_loop_summary(role, pattern)
        return pattern

    elif role == 'lead':
        LOOP_LENGTH = STEPS_PER_BAR
        pattern = [None for _ in range(LOOP_LENGTH)]
        lead_loop_len = random.choices(CONFIG["lead"]["loop_len_choices"], weights=CONFIG["lead"]["loop_len_weights"])[0]
        lead_loop_len = max(1, min(lead_loop_len, LOOP_LENGTH))
        for i in range(lead_loop_len):
            if random.random() < CONFIG["lead"]["note_prob"]:
                note = random.choice(scale)
                pattern[i] = note
        for i in range(lead_loop_len, LOOP_LENGTH):
            pattern[i] = pattern[i % lead_loop_len]
        print_loop_summary(role, pattern); return pattern

    elif role == 'chords':
        scale_pcs = scale_pitch_classes(scale)
        mode = guess_mode_from_name(scale_name or "")
        base = random.choice(PROGRESSIONS_MINOR if mode == 'minorish' else PROGRESSIONS_MAJOR)

        chord_bars = random.choices(CONFIG["chords"]["loop_bars_choices"], weights=CONFIG["chords"]["loop_bars_weights"])[0]
        chord_steps = chord_bars * STEPS_PER_BAR
        degrees = evolve_progression(base, chord_bars)

        if CONFIG["reharm"]["enable"]:
            for i, d in enumerate(degrees):
                if mode == 'majorish':
                    if d == 3 and random.random() < CONFIG["reharm"]["borrowed_iv_prob"]:
                        degrees[i] = 2
                    if d == 4 and i > 0 and random.random() < CONFIG["reharm"]["sec_dom_before_V_prob"]:
                        degrees[i-1] = 1
                else:
                    if d == 3 and random.random() < CONFIG["reharm"]["minor_IV_lift_prob"]:
                        degrees[i] = 4

        rp = CONFIG["chords"]["rhythm_presets"]; rw = CONFIG["chords"]["rhythm_weights"]
        cells = [rp[random.choices(range(len(rp)), weights=rw)[0]] for _ in range(chord_bars)]

        pattern = [None] * chord_steps
        ARRANGER["chord_roots_16ths"] = [None] * chord_steps
        prev_voicing = None

        step_ptr = 0
        for bar_idx, deg in enumerate(degrees):
            pcs = diatonic_triad_pcs(scale_pcs, deg)
            voicing = voice_lead_to_register(prev_voicing, pcs)
            prev_voicing = voicing[:]

            root_pc = pcs[0]
            bass_root = root_pc
            LOW = CONFIG["bass"]["register_low"]; HIGH = CONFIG["bass"]["register_high"]
            while bass_root < LOW:  bass_root += 12
            while bass_root > HIGH: bass_root -= 12

            raw = cells[bar_idx]
            segments = raw if sum(raw) == STEPS_PER_BAR else [4,4,4,4]

            idx_in_bar = 0
            for seg in segments:
                dur = max(1, seg)
                do_rest = (CONFIG["chords"]["allow_rests"] and random.random() < CONFIG["chords"]["rest_prob"])
                anticipate = (not do_rest) and random.random() < CONFIG["chords"]["anticipation_prob"] and dur > 2
                start_offset = -1 if anticipate else 0

                start_step = step_ptr + max(0, idx_in_bar + start_offset)
                end_step = min(step_ptr + idx_in_bar + dur, step_ptr + STEPS_PER_BAR)

                if not do_rest:
                    for s in range(start_step, end_step):
                        pattern[s] = voicing[:]
                    for s in range(start_step, end_step):
                        ARRANGER["chord_roots_16ths"][s] = bass_root

                idx_in_bar += dur
            step_ptr += STEPS_PER_BAR

        print_loop_summary(role, pattern); return pattern

    return [None] * STEPS_PER_BAR

# =========================
# MIDI clock
# =========================
def send_midi_clock(port, stop_flag):
    interval = 60 / (BPM * 24)
    while not stop_flag[0]:
        safe_send(port, mido.Message('clock'))
        time.sleep(interval)

# =========================
# Main
# =========================
def main():
    ports = mido.get_output_names()
    pisound_ports = [p for p in ports if 'pisound' in p.lower()]

    if not pisound_ports:
        log("❌ No Pisound MIDI output port found.")
        sys.stdout.write("Available ports:\n")
        for p in ports: sys.stdout.write(f" - {p}\n")
        sys.stdout.flush()
        return

    target_port = pisound_ports[0]
    log(f"✅ Auto-selected Pisound port: {target_port}")

    with mido.open_output(target_port) as port:
        stop_flag = [False]
        muted = {role: (role in ['chords']) for role in CHANNELS}
        drum_muted = {part: (part in ['toms','rimshot','cymbals']) for part in DRUM_PARTS}

        patterns = {}
        scale, scale_name = choose_scale()
        for role in CHANNELS:
            patterns[role] = generate_pattern(scale, role, scale_name)

        safe_send(port, mido.Message('start'))
        clock_thread = threading.Thread(target=send_midi_clock, args=(port, stop_flag), daemon=True)
        loop_thread = threading.Thread(target=play_loop_forever, args=(port, patterns, muted, drum_muted, stop_flag), daemon=True)
        clock_thread.start(); loop_thread.start()

        sys.stdout.write("\n")
        sys.stdout.flush()
        log("🎧 Controls:")
        log("  [Enter] → New scale + regenerate all + randomize programs + randomize mutes (drum parts individually)")
        log("  [1–4] → Toggle mute: 1=Lead  2=Bass  3=Chords  4=Drums")
        log("  [q–u] → Toggle drum mute: q=Kick w=Snare e=Toms r=Rim t=Clap y=Hats u=Cymbals")
        log("  [Q/W/E/R/T/Y/U] → FREE randomize that drum part (ignores normal rules)")
        log("  [a/s/d/f] → Regenerate: a=Lead  s=Bass  d=Chords  f=Drums")
        log("  [↑/↓] → Lead octave ±1  |  [→] add lead notes  |  [←] remove lead notes")
        log("  [Backspace or Forward Delete] → Quit   |   [Esc] → ignored")

        fd, old_settings = init_terminal()
        try:
            while True:
                kind, val = read_key_event(fd)

                if kind == 'CHAR':
                    key = val
                    key_lower = key.lower()

                    if key in ('\r', '\n'):
                        # New scale + regenerate all
                        scale, scale_name = choose_scale()
                        with state_lock:
                            for role in CHANNELS:
                                patterns[role] = generate_pattern(scale, role, scale_name)
                        # Randomize bank/programs for each instrument
                        # Lead: Bank 0–3, Program 0–52
                        bank = random.randint(0, 3); program = random.randint(0, 52)
                        safe_send(port, mido.Message('control_change', control=0, value=bank, channel=CHANNELS['lead']))
                        safe_send(port, mido.Message('program_change', program=program, channel=CHANNELS['lead']))
                        log(f"🔹 LEAD → Bank {bank}, Program {program}")
                        # Bass: Program 0–100
                        program = random.randint(0, 100)
                        safe_send(port, mido.Message('program_change', program=program, channel=CHANNELS['bass']))
                        log(f"🎸 BASS → Program {program}")
                        # Chords: Bank 0–1, Program 0–127
                        bank = random.randint(0, 1); program = random.randint(0, 127)
                        safe_send(port, mido.Message('control_change', control=0, value=bank, channel=CHANNELS['chords']))
                        safe_send(port, mido.Message('program_change', program=program, channel=CHANNELS['chords']))
                        log(f"🎹 CHORDS → Bank {bank}, Program {program}")
                        # Drums: Bank 0, Program 0–127
                        bank = 0; program = random.randint(0, 127)
                        safe_send(port, mido.Message('control_change', control=0, value=bank, channel=CHANNELS['drum']))
                        time.sleep(0.05)
                        safe_send(port, mido.Message('program_change', program=program, channel=CHANNELS['drum']))
                        log(f"🥁 DRUMS → Bank {bank}, Program {program + 1}")
                        # Randomize mutes: Lead/Bass/Chords as whole instruments
                        with state_lock:
                            for role in ('lead','bass','chords'):
                                new_state = random.choice([True, False])
                                muted[role] = new_state
                                if new_state:
                                    safe_send(port, mido.Message('control_change', control=123, value=0, channel=CHANNELS[role]))
                                log(f"🔇 {role.upper()} {'MUTED' if new_state else 'UNMUTED'}")
                            # Drums: randomize each part individually (do NOT toggle whole drum channel)
                            for part in DRUM_PARTS:
                                drum_muted[part] = random.choice([True, False])
                                log(f"🥁 {part.upper()} {'MUTED' if drum_muted[part] else 'UNMUTED'}")

                    elif key_lower in '1234':
                        key_map = {'1':'lead','2':'bass','3':'chords','4':'drum'}
                        role = key_map[key_lower]
                        with state_lock:
                            muted[role] = not muted[role]
                        log(f"🔇 {role.upper()} {'MUTED' if muted[role] else 'UNMUTED'}")
                        if muted[role]:
                            safe_send(port, mido.Message('control_change', control=123, value=0, channel=CHANNELS[role]))

                    elif key_lower in 'qwertyu' and key.islower():
                        drum_key_map = {'q':'kick','w':'snare','e':'toms','r':'rimshot','t':'clap','y':'hats','u':'cymbals'}
                        part = drum_key_map[key_lower]
                        with state_lock:
                            drum_muted[part] = not drum_muted[part]
                        log(f"🥁 {part.upper()} {'MUTED' if drum_muted[part] else 'UNMUTED'}")

                    elif key in 'QWERTYU':
                        part = {'Q':'kick','W':'snare','E':'toms','R':'rimshot','T':'clap','Y':'hats','U':'cymbals'}[key]
                        with state_lock:
                            drum_pat = patterns['drum'][:] if isinstance(patterns.get('drum'), list) else [None]*STEPS_PER_BAR
                            drum_randomize_part_free(drum_pat, part)
                            drum_cleanup(drum_pat)
                            patterns['drum'] = drum_pat
                        log(f"🎲 FREE-randomized DRUM part: {part.upper()}")
                        print_loop_summary('drum', drum_pat)

                    elif key_lower in 'asdf':
                        key_map = {'a':'lead','s':'bass','d':'chords','f':'drum'}
                        role = key_map[key_lower]
                        new_pat = generate_pattern(scale, role, scale_name)
                        with state_lock:
                            patterns[role] = new_pat
                        log(f"🎲 Regenerated {role.upper()} loop")

                    elif key_lower in 'jkl;':
                        if key_lower == 'j':
                            channel = CHANNELS['lead']
                            program = random.randint(0, 52); bank = random.randint(0, 3)
                            safe_send(port, mido.Message('control_change', control=0, value=bank, channel=channel))
                            safe_send(port, mido.Message('program_change', program=program, channel=channel))
                            log(f"🔹 LEAD → Bank {bank}, Program {program}")
                        elif key_lower == 'k':
                            channel = CHANNELS['bass']
                            program = random.randint(0, 100)
                            safe_send(port, mido.Message('program_change', program=program, channel=channel))
                            log(f"🎸 BASS → Program {program}")
                        elif key_lower == 'l':
                            channel = CHANNELS['chords']
                            program = random.randint(0, 127); bank = random.randint(0, 1)
                            safe_send(port, mido.Message('control_change', control=0, value=bank, channel=channel))
                            safe_send(port, mido.Message('program_change', program=program, channel=channel))
                            log(f"🎹 CHORDS → Bank {bank}, Program {program}")
                        elif key_lower == ';':
                            channel = CHANNELS['drum']
                            program = random.randint(0, 127); bank = 0
                            safe_send(port, mido.Message('control_change', control=0, value=bank, channel=channel))
                            time.sleep(0.05)
                            safe_send(port, mido.Message('program_change', program=program, channel=channel))
                            log(f"🥁 DRUMS → Bank {bank}, Program {program + 1}")

                elif kind == 'KEY_UP':
                    lead_octave_shift[0] += 12
                    log(f"🔼 Lead octave +1 (shift = {lead_octave_shift[0]})")

                elif kind == 'KEY_DOWN':
                    lead_octave_shift[0] -= 12
                    log(f"🔽 Lead octave -1 (shift = {lead_octave_shift[0]})")

                elif kind == 'KEY_RIGHT':
                    with state_lock:
                        pat = patterns.get('lead')
                        lead_add_notes_inplace(pat, scale, count=CONFIG["lead"]["edit_count"])
                        print_loop_summary('lead', pat)
                    log("➡️  Added notes to LEAD")

                elif kind == 'KEY_LEFT':
                    with state_lock:
                        pat = patterns.get('lead')
                        lead_remove_notes_inplace(pat, count=CONFIG["lead"]["edit_count"])
                        print_loop_summary('lead', pat)
                    log("⬅️  Removed notes from LEAD")

                elif kind in ('KEY_DELETE', 'KEY_BACKSPACE'):
                    stop_flag[0] = True
                    safe_send(port, mido.Message('stop'))
                    break

                else:
                    # ESC_OTHER -> ignore
                    pass

        except KeyboardInterrupt:
            log("🛑 Ctrl+C detected.")
            stop_flag[0] = True
            safe_send(port, mido.Message('stop'))
        finally:
            restore_terminal(fd, old_settings)

        clock_thread.join()
        loop_thread.join()
        stop_all_notes(port)
        log("👋 Goodbye!")

if __name__ == "__main__":
    main()
