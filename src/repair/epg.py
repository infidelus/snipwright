"""The broadcaster's own "now and next" (DVB EIT present/following).

Item 1ac.  A recording's tail is the end of its programme followed by
continuity and the next programme - and the next programme carries the
channel's logo, so the detector, which reads the logo, sees "programme" and
stops trimming.  Across the corpus it found the programme's end within a few
seconds on most recordings and then left 400-600 s uncut after it.

The recording says where the next programme begins, in its own words.  A
DVB transport stream carries the EPG's present/following table (EIT p/f,
PID 0x12, table 0x4E): which programme is on now, and which is next.  When
the broadcaster switches "now" from this programme to the next one, what
follows is, by the broadcaster's own account, not this programme.  Measured
over 26 corpus recordings that carry it, that switch came AFTER the user's
corrected programme end on every one - from +1 s to +410 s, median +163 s:
broadcasters switch on the schedule, and programmes run a little short of
their slot.  So it is a safe outer limit for the programme, never inside it.

Not every recorder keeps the table.  Tvheadend does; the corpus's other
recorder (broadcast service numbers, no service name, SCTE-35 streams)
records none, and those recordings come out of this with nothing - which
leaves detection exactly as it was.

Reading it costs one pass over the file with numpy and no decoding: only the
EIT PID's packets are reassembled, and only sections of table 0x4E for this
recording's service are CRC-checked and parsed, which is what keeps it quick
(the first measuring script checked every EIT section, schedule tables and
all - 650,000 of them in a 700 MB file).
"""

import os
import re

import numpy as np

_CHUNK = 188 * 400_000

# Video stream types in a PMT: MPEG-2, MPEG-2 (11172), H.264, HEVC.
_VIDEO_TYPES = (0x01, 0x02, 0x1B, 0x24)


def _payload(row):
    afc = (row[3] >> 4) & 3
    p = 4
    if afc & 2:
        p = 5 + row[4]
    return bytes(row[p:188]) if afc & 1 and p < 188 else b""


def _crc32_mpeg(data):
    crc = 0xFFFFFFFF
    for b in data:
        crc ^= b << 24
        for _ in range(8):
            crc = (((crc << 1) ^ 0x04C11DB7) if crc & 0x80000000
                   else (crc << 1)) & 0xFFFFFFFF
    return crc


def _bcd(b):
    return (b >> 4) * 10 + (b & 0xF)


# Packet sizes a recording may use: plain DVB 188, Blu-ray recorders'
# 192 (a 4-byte timestamp before each packet) and 204 (16 bytes of error
# correction after it).  Gloster's Panasonic recording (2026-11-10) was 192
# and gave this reader nothing at all - no EPG, no cues - though it saved
# fine once the teletext reader learned the same thing.  Each 188-byte
# packet is read from its own sync byte whatever the size.
_PACKET_SIZES = (188, 192, 204)


def _layout(fh):
    """(offset of the first sync byte, packet size) from the file's start."""
    head = fh.read(204 * 2000)
    for size in _PACKET_SIZES:
        for o in range(min(size, len(head))):
            if all(head[o + k * size:o + k * size + 1] == b"\x47"
                   for k in range(8)):
                return o, size
    return max(head.find(b"\x47"), 0), 188


# SCTE-35 splice information, stream type 0x86 in a PMT.
_SCTE35_TYPE = 0x86


def _programme_pids(path, off, size=188):
    """(service_id, video_pid, scte35_pid) from the first PAT and its PMT,
    or Nones.

    Read BEFORE the main pass on purpose: learning them during it meant the
    first block of the file - about ten minutes of a recording - took no
    timestamps, and every time came out that much early.
    """
    service = pmt_pid = None
    with open(path, "rb") as fh:
        fh.seek(off)
        for _ in range(200):
            raw = fh.read(size * 10000)
            if len(raw) < 188:
                break
            for k in range(0, len(raw) - 187, size):
                row = raw[k:k + 188]
                if row[0] != 0x47 or not row[1] & 0x40:
                    continue
                pid = ((row[1] & 0x1F) << 8) | row[2]
                pl = _payload(row)
                if not pl or 1 + pl[0] >= len(pl):
                    continue
                s = pl[1 + pl[0]:]
                if len(s) < 13:
                    continue
                if pid == 0 and service is None:
                    end = 3 + (((s[1] & 0xF) << 8) | s[2]) - 4
                    for j in range(8, min(end, len(s) - 3), 4):
                        prog = s[j] << 8 | s[j + 1]
                        if prog:
                            service = prog
                            pmt_pid = ((s[j + 2] & 0x1F) << 8) | s[j + 3]
                            break
                elif pmt_pid is not None and pid == pmt_pid:
                    end = 3 + (((s[1] & 0xF) << 8) | s[2]) - 4
                    j = 12 + (((s[10] & 0xF) << 8) | s[11])
                    vpid = scte = None
                    while j + 4 < min(end, len(s)):
                        ep = ((s[j + 1] & 0x1F) << 8) | s[j + 2]
                        if s[j] in _VIDEO_TYPES and vpid is None:
                            vpid = ep
                        elif s[j] == _SCTE35_TYPE and scte is None:
                            scte = ep
                        j += 5 + (((s[j + 3] & 0xF) << 8) | s[j + 4])
                    if vpid is not None:
                        return service, vpid, scte
    return service, None, None


def present_events(path, cancel_cb=None):
    """Each change of the EPG's "now" event - see broadcast_cues()."""
    return broadcast_cues(path, cancel_cb)[0]


def has_present_following(path, limit=64 * 1024 * 1024):
    """Whether the recording carries an EIT "now" table at all - read from
    its first `limit` bytes, which hold many repeats of it if it is there.

    For learning (see chalkline.TAIL_MIN_SEEN), which only wants to know
    whether this recording's end padding is one the EPG could have trimmed;
    reading the whole file for that would cost every save seconds.
    """
    try:
        with open(path, "rb") as fh:
            off, size = _layout(fh)
            fh.seek(off)
            raw = fh.read(limit)
    except OSError:
        return False
    n = len(raw) // size
    if n == 0:
        return False
    a = np.frombuffer(raw[:n * size], dtype=np.uint8).reshape(n, size)[:, :188]
    a = a[a[:, 0] == 0x47]
    pid = ((a[:, 1].astype(np.int32) & 0x1F) << 8) | a[:, 2]
    for i in np.where((pid == 0x12) & ((a[:, 1] & 0x40) != 0))[0]:
        pl = _payload(a[i])
        if pl and 1 + pl[0] < len(pl) and pl[1 + pl[0]] == 0x4E:
            return True
    return False


_CUE_CACHE = {}


def broadcast_cues(path, cancel_cb=None):
    """(EPG changes, SCTE-35 slots) from one pass over the file.

    EPG changes: each change of the EPG's "now" event, as (seconds,
    event_id, duration).

    SCTE-35 slots (2.16.0): the advert slots the broadcaster announces for
    replacement - each splice_insert "out of network" with a duration, as
    (start, end) seconds.  Found in the Jellyfin recordings of Channel 4 HD
    and ITV2 (2026-11-09) and in five corpus recordings; Tvheadend drops the
    stream (it is not among the streams it recognises).  A slot is always
    inside a break, but a break is wider than its slots: the channel's own
    idents and trailers at either end are not sold.

    Both are computed together because reading the file is the cost, and
    cached for the last few files so a second caller pays nothing.

    Seconds are from the recording's FIRST VIDEO FRAME, read from the video's
    own timestamps.  Empty when the recording carries no EIT (or no SCTE-35),
    no PAT/PMT the reader understands, or no video timestamps - in every such
    case the caller simply has nothing to go on.
    """
    try:
        st = os.stat(path)
        ckey = (path, st.st_size, st.st_mtime_ns)
    except OSError:
        return [], []
    if ckey in _CUE_CACHE:
        return _CUE_CACHE[ckey]
    result = _read_cues(path, cancel_cb)
    if result is not None:
        if len(_CUE_CACHE) > 4:
            _CUE_CACHE.clear()
        _CUE_CACHE[ckey] = result
        return result
    return [], []


def _read_cues(path, cancel_cb):
    """broadcast_cues() without the cache; None when cancelled."""
    try:
        with open(path, "rb") as fh:
            off, size = _layout(fh)
        service, vpid, scte_pid = _programme_pids(path, off, size)
    except OSError:
        return [], []
    if vpid is None:
        return [], []

    marks_i, marks_pts = [], []
    sections = []                      # (packet index, section bytes)
    buf = None                         # EIT section being reassembled
    buf_at = 0
    splices = []                       # SCTE-35 sections
    sbuf = None
    idx0 = 0
    with open(path, "rb") as fh:
        fh.seek(off)
        while True:
            if cancel_cb is not None and cancel_cb():
                return None
            at = fh.tell()
            raw = fh.read(_CHUNK // 188 * size)
            if len(raw) < 188:
                break
            n = len(raw) // size
            a = np.frombuffer(raw[:n * size], dtype=np.uint8).reshape(
                n, size)[:, :188]
            sync = a[:, 0] == 0x47
            if not sync.all():
                # A damaged packet: keep what came before it and re-find the
                # sync pattern - without this the reader lost alignment and
                # silently stopped part-way through the file.
                bad = int(np.argmin(sync))
                a = a[:bad]
                k = bad * size + 1
                while k + size < len(raw) and not (raw[k] == 0x47
                                                   and raw[k + size] == 0x47):
                    k += 1
                fh.seek(at + k)
                n = bad
            pid = ((a[:, 1].astype(np.int32) & 0x1F) << 8) | a[:, 2]
            pusi = (a[:, 1] & 0x40) != 0
            # Video timestamps, about one a second, to place a packet in time.
            for i in np.where((pid == vpid) & pusi)[0][::25]:
                pl = _payload(a[i])
                if (len(pl) > 14 and pl[:3] == b"\x00\x00\x01"
                        and pl[7] & 0x80):
                    q = pl[9:14]
                    marks_i.append(idx0 + int(i))
                    marks_pts.append(((q[0] >> 1) & 7) << 30 | q[1] << 22
                                     | (q[2] >> 1) << 15 | q[3] << 7
                                     | q[4] >> 1)
            for i in np.where(pid == 0x12)[0]:
                pl = _payload(a[i])
                if not pl:
                    continue
                if pusi[i]:
                    ptr = pl[0]
                    if buf is not None:
                        buf += pl[1:1 + ptr]
                        sections.append((buf_at, bytes(buf)))
                        buf = None
                    rest = pl[1 + ptr:]
                    # Only table 0x4E (present/following, this transport) is
                    # worth reassembling; the schedule tables that make up
                    # nearly all EIT traffic are skipped at the first byte.
                    if rest and rest[0] == 0x4E:
                        buf = bytearray(rest)
                        buf_at = idx0 + int(i)
                elif buf is not None:
                    buf += pl
            if scte_pid is not None:
                for i in np.where(pid == scte_pid)[0]:
                    pl = _payload(a[i])
                    if not pl:
                        continue
                    if pusi[i]:
                        if sbuf is not None:
                            splices.append(bytes(sbuf))
                        rest = pl[1 + pl[0]:]
                        sbuf = bytearray(rest) if rest[:1] == b"\xfc" else None
                    elif sbuf is not None:
                        sbuf += pl
            idx0 += n
    if sbuf is not None:
        splices.append(bytes(sbuf))
    if len(marks_i) < 2:
        return [], []

    pts = np.unwrap(np.array(marks_pts, dtype=np.float64), period=2 ** 33)
    secs = (pts - pts.min()) / 90000.0
    pos = np.array(marks_i, dtype=np.float64)

    changes, last = [], None
    for i, raw in sections:
        if len(raw) < 3:
            continue
        ln = (((raw[1] & 0x0F) << 8) | raw[2]) + 3
        sec = raw[:ln]
        if len(sec) < ln or sec[0] != 0x4E or len(sec) < 30:
            continue
        sid = sec[3] << 8 | sec[4]
        if (service and sid != service) or sec[6] != 0:   # section 0 = "now"
            continue
        if _crc32_mpeg(sec) != 0:
            continue
        j = 14
        eid = sec[j] << 8 | sec[j + 1]
        dur = (_bcd(sec[j + 7]) * 3600 + _bcd(sec[j + 8]) * 60
               + _bcd(sec[j + 9]))
        key = (eid, bytes(sec[j + 2:j + 7]), dur)
        if key != last:
            t = float(np.interp(i, pos, secs))
            changes.append((t, eid, dur))
            last = key
    return changes, _splice_slots(splices, float(pts.min()))


def _splice_slots(sections, first_pts):
    """(start, end) seconds of each announced advert slot.

    Only splice_insert (command 5), "out of network", with a splice time and
    a duration - the shape every cue found so far has.  A repeated message
    for the same event counts once; a cancel removes it.  Anything the
    parser cannot account for is skipped rather than guessed at.
    """
    events = {}
    for sec in sections:
        if len(sec) < 15 or sec[0] != 0xFC:
            continue
        ln = (((sec[1] & 0x0F) << 8) | sec[2]) + 3
        sec = sec[:ln]
        if len(sec) < ln or _crc32_mpeg(sec) != 0:
            continue
        if sec[3] & 0x80:            # encrypted: unreadable
            continue
        adj = ((sec[4] & 1) << 32) | int.from_bytes(sec[5:9], "big")
        if sec[13] != 5:
            continue
        j = 14
        eid = int.from_bytes(sec[j:j + 4], "big")
        j += 4
        if sec[j] & 0x80:            # splice_event_cancel_indicator
            events.pop(eid, None)
            continue
        j += 1
        flags = sec[j]
        j += 1
        out_net = flags >> 7 & 1
        program = flags >> 6 & 1
        has_dur = flags >> 5 & 1
        immediate = flags >> 4 & 1
        if not (out_net and program and has_dur) or immediate:
            continue
        if not sec[j] & 0x80:        # no splice time given
            continue
        at = ((sec[j] & 1) << 32) | int.from_bytes(sec[j + 1:j + 5], "big")
        j += 5
        dur = (((sec[j] & 1) << 32) | int.from_bytes(sec[j + 1:j + 5],
                                                     "big")) / 90000.0
        start = (((at + adj) - first_pts) % 2 ** 33) / 90000.0
        if 0 < dur <= 600:
            events[eid] = (round(start, 3), round(start + dur, 3))
    return sorted(set(events.values()))


def programme_switch_out(changes, duration):
    """When the recording's programme gives way to the next, or None.

    The programme is the event that is "now" for the longest stretch of the
    recording - which needs nothing from the user's corrections, and picked
    the same event as the corrections did on all 26 corpus recordings.  The
    answer is the first later sighting of a DIFFERENT event.
    """
    spans = []
    for k, (t, eid, _d) in enumerate(changes):
        nxt = next((c[0] for c in changes[k + 1:] if c[1] != eid), duration)
        spans.append((nxt - t, k))
    if not spans:
        return None
    k = max(spans)[1]
    eid = changes[k][1]
    return next((c[0] for c in changes[k + 1:] if c[1] != eid), None)


def programme_switch_in(changes, duration):
    """When the recording's programme became "now", or None.

    The same programme as programme_switch_out() picks.  None when it was
    already "now" as the recording began, which leaves no lead-in to find.
    """
    spans = []
    for k, (t, eid, _d) in enumerate(changes):
        nxt = next((c[0] for c in changes[k + 1:] if c[1] != eid), duration)
        spans.append((nxt - t, k))
    if not spans:
        return None
    k = max(spans)[1]
    return changes[k][0] if k > 0 else None


# The EPG's switch into the programme against the corrected start, on the 25
# recordings carrying one (dev/scripts/epg-start.py, dev/logs/epg-start.txt):
# median 18 s early, as much as 40 s early, and on six late - e4 by 11.4 s,
# More 4 and Film4 by 6-9 s.  So a lead-in stops
# EPG_HEAD_MARGIN short of the switch, which cuts no programme on any of them
# at the cost of keeping up to 52 s of padding.  Only where nothing else
# placed a lead-in: the techniques that found one are far closer than this.
EPG_HEAD_MARGIN = 12.0
# A lead-in shorter than this is not worth a cut.
EPG_HEAD_MIN = 20.0
# A break starting this early is already the lead-in - MARKER_HEAD_REACH.
EPG_HEAD_REACH = 360.0


def epg_head(breaks, switch_in):
    """Add a lead-in up to the EPG's switch into the programme, if none.

    Returns (breaks, end of the lead-in or None).  Never touches a break,
    and adds nothing that would reach one.
    """
    if switch_in is None:
        return breaks, None
    edge = switch_in - EPG_HEAD_MARGIN
    if edge < EPG_HEAD_MIN:
        return breaks, None
    if any(a <= EPG_HEAD_REACH or a <= edge for a, _b in breaks):
        return breaks, None
    return sorted(list(breaks) + [(0.0, edge)]), edge


# How close a detected break must come to the trim before it is joined to
# it.  Measured on run 43's breaks against the corrections: 10 s joined every
# break that belonged to the tail and cut no programme anywhere; 30 s cut
# 10 s of programme on more4-2, where a genuine break sits 30 s from the end.
EPG_TAIL_JOIN = 10.0

# A switch this close to the end leaves nothing worth trimming.
EPG_TAIL_MIN = 2.0


def epg_tail(breaks, switch_out, duration):
    """Trim from the EPG switch to the end, joined to breaks that reach it.

    Returns (breaks, info) where info is None when nothing changed, else
    (trim_start, switch_out, seconds_added).  Never moves the start of a
    break that already exists, and never starts a trim before the switch
    except by joining a break detection found - so it can only remove what
    the broadcaster says is not this programme, plus material detection
    already removes.
    """
    if switch_out is None or not duration:
        return breaks, None
    if switch_out >= duration - EPG_TAIL_MIN:
        return breaks, None
    start = switch_out
    for _ in range(len(breaks) + 1):
        moved = False
        for a, b in breaks:
            if a < start and b >= start - EPG_TAIL_JOIN:
                start, moved = a, True
        if not moved:
            break
    # Once the join has settled, every break starting before the trim ends
    # more than EPG_TAIL_JOIN before it; every other break is inside it.
    kept = [(a, b) for a, b in breaks if a < start]
    result = sorted(kept + [(start, duration)])
    added = (duration - start) - sum(min(b, duration) - max(a, start)
                                     for a, b in breaks if b > start)
    if added <= 0.5:
        return breaks, None
    return result, (start, switch_out, added)


# A recording can run past its EPG slot.  On LEGEND (2026-10-14) the "now"
# event switched to the next programme 94 s before the episode ended - its
# final scene and the end credits were still to come - so trimming from the
# switch cut them.  Every one of the 26 corpus recordings measured before
# had switched AFTER the end; LEGEND had never been measured, because the
# corpus's LEGEND recording came from a recorder that keeps no EPG.
#
# What showed the real end was the channel's logo: present, if patchily,
# through the overrun and the credits, then gone for the promos and ident
# that follow the programme.  So the trim waits for the first sustained
# logo absence after the switch, when one begins soon enough.  Simulated
# over the census's per-frame logo tracks and the corpus's EPG events (18
# recordings with both, plus the LEGEND one): 30 s rescued LEGEND to within
# 0.2 s and left 4 s more tail in, on one recording, across the rest; 20 s
# also rescued it but left 53 s; 10 s did not rescue it.  The window was
# flat from 120 to 300 s.  It can only move the trim LATER, never earlier.
EPG_LOGO_GAP = 30.0
EPG_LOGO_WINDOW = 180.0


# The logo is judged present at the switch on the first EPG_LOGO_LEAD
# seconds after it, and a present reading of EPG_LOGO_BLIP seconds or less
# inside an absence does not end it - both for a faint logo read through its
# brightness, which flickers.  On S02E18 of a LEGEND series the logo reads
# absent on the switch frame itself and goes for good 117 s later with two
# one-frame returns in the first ten seconds of its absence; without these
# the overrun check saw neither.
EPG_LOGO_LEAD = 5.0
EPG_LOGO_BLIP = 2.0
# ...and only a STEADY logo counts as the programme running on: present in
# at least this share of the time between the switch and the absence that
# ends it.  An overrunning programme shows its logo throughout (0.72-0.99
# on the LEGEND recordings it rescues); continuity between programmes
# flickers it on and off.  Without this, the bridging above moved a More 4
# recording's trim 102 s later, through promotions where the logo read
# present half the time (0.50) - corpus run 51, 2026-10-15.
EPG_LOGO_STEADY = 0.6


def logo_confirmed_switch(switch, present, times, gap=EPG_LOGO_GAP,
                          window=EPG_LOGO_WINDOW):
    """The switch, moved to the first sustained logo absence after it.

    `present` is the persistent logo mask's per-frame reading, `times` its
    timestamps, both on the same clock as `switch`.  Returns `switch` itself
    when there is no such absence within `window` seconds - including when
    the logo stays continuously absent across the switch, which is the
    ordinary case of a programme that ended earlier.
    """
    import numpy as np
    present = np.asarray(present, dtype=bool)
    times = np.asarray(times, dtype=float)
    if switch is None or len(present) == 0:
        return switch
    after = times >= switch
    if not after.any():
        return switch
    first = int(np.argmax(after))
    step = float(times[1] - times[0]) if len(times) > 1 else 0.5
    # The switch frame itself, or most of the first few seconds: a faint
    # logo read through its brightness flickers, and one dark frame landing
    # on the switch must not decide it (S02E18 of a LEGEND series,
    # 2026-10-14).  The switch frame alone is kept as enough, because that
    # is what found S02E17's overrun, where the logo went a moment after.
    lead = present[first:first + max(1, int(round(EPG_LOGO_LEAD / step)))]
    if not present[first] and lead.mean() < 0.5:
        # Already no logo at the switch: nothing is overrunning it.
        return switch
    need = max(1, int(round(gap / step)))
    blip = max(1, int(round(EPG_LOGO_BLIP / step)))
    run = 0          # absent frames so far, blips bridged
    pres = 0         # present frames in a row
    for i in range(first, len(present)):
        if times[i] - switch > window + gap:
            break
        if present[i]:
            pres += 1
            if pres > blip:
                run = 0
            continue
        if run:
            run += pres          # a blip inside an absence: bridge it
        pres = 0
        run += 1
        if run >= need:
            start = times[i - run + 1]
            if start - switch > window:
                return switch
            held = present[first:i - run + 1]
            if len(held) and held.mean() < EPG_LOGO_STEADY:
                return switch
            return float(start)
    return switch


# --- Programme title and description (2.19.0) -----------------------------
#
# The same present/following table also names the programme: its short event
# descriptor (tag 0x4D) carries a title and a short description - about 250
# characters at most, often with the series and episode in the text.  A save
# writes them into the .mkv or .mp4 so a player shows what the programme is.
#
# Surveyed on 2026-12-08 over the 37 corpus recordings: 9 carry no EIT at all
# (the recorder kept none), 25 carry plain text, and 3 carry the compressed
# UK encoding - one of the two BBC One recordings, BBC Three and Channel 4,
# varying from programme to programme even on one channel.  That encoding
# (a string beginning 0x1F) needs the broadcasters' decoding tables, whose
# well-known open copies come from GPL projects; Snipwright is MIT-licensed,
# so until that is looked into such text is reported and not written.

_DETAILS_WINDOW = 24 * 1024 * 1024      # read either side of the chosen point
_DETAILS_HEAD = 64 * 1024 * 1024        # the first part, as a fallback

# ISO/IEC 6937 - the DVB default character table when a string names none.
# Its printable ASCII is ASCII; above that, 0xC1-0xCF are accents that come
# BEFORE the letter they sit on, and a few code points differ from Latin-1.
_6937_ACCENTS = {
    0xC1: "̀", 0xC2: "́", 0xC3: "̂", 0xC4: "̃",
    0xC5: "̄", 0xC6: "̆", 0xC7: "̇", 0xC8: "̈",
    0xCA: "̊", 0xCB: "̧", 0xCD: "̋", 0xCE: "̨",
    0xCF: "̌",
}
_6937_SINGLE = {
    0xA4: "$", 0xA6: "#", 0xA8: "¤", 0xA9: "‘", 0xAA: "“",
    0xAC: "←", 0xAD: "↑", 0xAE: "→", 0xAF: "↓",
    0xB4: "×", 0xB8: "÷", 0xB9: "’", 0xBA: "”",
    0xD0: "―", 0xD4: "™", 0xD5: "♪", 0xE0: "Ω",
    0xE1: "Æ", 0xE2: "Đ", 0xE3: "ª", 0xE4: "Ħ",
    0xE6: "Ĳ", 0xE7: "Ŀ", 0xE8: "Ł", 0xE9: "Ø",
    0xEA: "Œ", 0xEB: "º", 0xEC: "Þ", 0xED: "Ŧ",
    0xEE: "Ŋ", 0xEF: "ŉ", 0xF0: "ĸ", 0xF1: "æ",
    0xF2: "đ", 0xF3: "ð", 0xF4: "ħ", 0xF5: "ı",
    0xF6: "ĳ", 0xF7: "ŀ", 0xF8: "ł", 0xF9: "ø",
    0xFA: "œ", 0xFB: "ß", 0xFC: "þ", 0xFD: "ŧ",
    0xFE: "ŋ", 0xFF: "­",
}
# Single-byte tables a string can name with its first byte (EN 300 468
# annex A): 0x01-0x0B are ISO 8859-5 to 8859-15.
_DVB_TABLES = {1: "iso8859_5", 2: "iso8859_6", 3: "iso8859_7",
               4: "iso8859_8", 5: "iso8859_9", 6: "iso8859_10",
               7: "iso8859_11", 9: "iso8859_13", 10: "iso8859_14",
               11: "iso8859_15"}


# "New: Van Der Valk" - the guide's way of flagging a new episode or series
# for the schedule, not part of the programme's name, so a saved file's
# title drops it (on request).  Only at the very start, and only
# when something is left after it.
_NEW_PREFIX = re.compile(r"^\s*new(?:\s+series)?\s*:\s*", re.IGNORECASE)


def tidy_title(title):
    """The title without a leading "New:" or "New series:"."""
    rest = _NEW_PREFIX.sub("", title or "", count=1)
    return rest if rest.strip() else (title or "")


class CompressedText(Exception):
    """The string uses the compressed UK encoding, which is not read yet."""


def _decode_6937(b):
    import unicodedata
    out, accent = [], None
    for c in b:
        if c in _6937_ACCENTS:
            accent = _6937_ACCENTS[c]
            continue
        if c < 0x80:
            ch = chr(c)
        elif c in _6937_SINGLE:
            ch = _6937_SINGLE[c]
        elif 0xA0 <= c <= 0xFF:
            ch = bytes([c]).decode("latin-1")
        else:
            continue
        if accent:
            ch = unicodedata.normalize("NFC", ch + accent)
            accent = None
        out.append(ch)
    return "".join(out)


def dvb_text(b):
    """A DVB string as text.  Raises CompressedText for the 0x1F encoding.

    The control codes in 0x80-0x9F mark emphasis on and off (0x86, 0x87) and
    a line break (0x8A); the first two are dropped and the last becomes a
    space, since a title or description is written on one line.
    """
    if not b:
        return ""
    first = b[0]
    if first == 0x1F:
        raise CompressedText()
    if first >= 0x20:
        text = _decode_6937(bytes(x for x in b if not 0x80 <= x <= 0x9F
                                  or x == 0x8A).replace(b"\x8a", b" "))
    elif first == 0x10 and len(b) >= 3:
        part = (b[1] << 8) | b[2]
        try:
            text = b[3:].decode("iso8859_%d" % part, "replace")
        except LookupError:
            text = b[3:].decode("latin-1", "replace")
    elif first == 0x15:
        text = b[1:].decode("utf-8", "replace")
    elif first == 0x11:
        text = b[1:].decode("utf-16-be", "replace")
    elif first in _DVB_TABLES:
        text = b[1:].decode(_DVB_TABLES[first], "replace")
    else:
        text = b[1:].decode("latin-1", "replace")
    text = "".join(" " if ch in "\x8a\n\r" else ch for ch in text
                   if ch == "\x8a" or not ("\x80" <= ch <= "\x9f"))
    return " ".join(text.split())


def _now_event_in(path, off, size, service, start, length):
    """The short event descriptor of the first "now" section found in the
    byte range, as (title bytes, text bytes), or None."""
    with open(path, "rb") as fh:
        start = off + (max(0, start - off) // size) * size
        fh.seek(start)
        raw = fh.read(length)
    buf = None
    k = 0
    # The range may not start on a packet; find the sync pattern first.
    while k + size * 2 < len(raw) and not (raw[k] == 0x47
                                            and raw[k + size] == 0x47):
        k += 1
    while k + 188 <= len(raw):
        row = raw[k:k + 188]
        k += size
        if row[0] != 0x47 or ((row[1] & 0x1F) << 8 | row[2]) != 0x12:
            continue
        pl = _payload(row)
        if not pl:
            continue
        if row[1] & 0x40:
            ptr = pl[0]
            done = None
            if buf is not None:
                buf += pl[1:1 + ptr]
                done = bytes(buf)
            rest = pl[1 + ptr:]
            buf = bytearray(rest) if rest and rest[0] == 0x4E else None
            if done is None:
                continue
            sec = done
        else:
            if buf is not None:
                buf += pl
            continue
        if len(sec) < 3:
            continue
        ln = (((sec[1] & 0x0F) << 8) | sec[2]) + 3
        sec = sec[:ln]
        if len(sec) < ln or len(sec) < 30 or sec[0] != 0x4E:
            continue
        sid = sec[3] << 8 | sec[4]
        if (service and sid != service) or sec[6] != 0:
            continue
        if _crc32_mpeg(sec) != 0:
            continue
        j = 14
        dlen = ((sec[j + 10] & 0x0F) << 8) | sec[j + 11]
        d = sec[j + 12:j + 12 + dlen]
        q = 0
        while q + 2 <= len(d):
            tag, ln_d = d[q], d[q + 1]
            body = d[q + 2:q + 2 + ln_d]
            if tag == 0x4D and len(body) >= 5:
                nl = body[3]
                title = body[4:4 + nl]
                tl = body[4 + nl] if 4 + nl < len(body) else 0
                return title, body[5 + nl:5 + nl + tl]
            q += 2 + ln_d
    return None


def programme_details(path, fraction=0.5):
    """(title, description, reason) for the programme on at `fraction` of
    the way through the recording.

    Read where the programme is - the middle of what the user keeps - and
    not from the start, which is padding that usually still belongs to the
    programme before.  The byte position stands in for the time, which is
    close enough so far from a programme change.  `reason` is None when a
    title was found, and otherwise says why there is nothing, in English for
    the log.  Never raises.
    """
    try:
        with open(path, "rb") as fh:
            off, size = _layout(fh)
        service, _vpid, _scte = _programme_pids(path, off, size)
        total = os.path.getsize(path)
        mid = int(total * min(max(fraction, 0.0), 1.0))
        found = _now_event_in(path, off, size, service,
                              max(off, mid - _DETAILS_WINDOW // 2),
                              _DETAILS_WINDOW)
        if found is None:
            # Nothing near the middle: try the start before giving up, so a
            # recording whose table is sparse still gets its details.
            found = _now_event_in(path, off, size, service, off,
                                  _DETAILS_HEAD)
        if found is None:
            return None, None, "the recording carries no programme guide"
        raw_title, raw_text = found
        try:
            title = dvb_text(raw_title)
        except CompressedText:
            return None, None, ("the programme guide's text is compressed, "
                                "which Snipwright does not read yet")
        try:
            description = dvb_text(raw_text)
        except CompressedText:
            description = None
        title = tidy_title(title)
        if not title:
            return None, None, "the programme guide gives no title"
        return title, description or None, None
    except Exception as exc:
        return None, None, "the programme guide could not be read (%s)" % exc
