#!/usr/bin/env python3
"""Chalkline - the native advert detector for Snipwright.

Named for the tool a wright snaps across timber to mark where the cut goes.
That is what this does: it marks where the breaks are, it does not cut
anything.

The aim is a detector that needs no compilation, no per-channel configuration
and no tuning by the user, and which fails by finding nothing rather than by
inventing breaks.  A missed break costs the user a manual pass; an invented
break silently removes programme, which is unrecoverable once exported.

DESIGN
------
Two techniques each propose a *bracket* around a suspected break, and the
instant signals then place the edges precisely inside that bracket.

  Logo      A break is a stretch with no channel logo.  Measured against the
            hand-corrected corpus, the logo-off region reliably contains the
            true break with margin at both ends: 6.5 to 11.6 seconds early at
            the start, 6.0 to 16.0 seconds late at the end.  The overshoot is
            near-constant within a recording (5USA: -11.30, -11.59, -11.36;
            Legend: -8.46, -8.40, -8.09), so the logo is an excellent bracket
            but a poor edge.

  Aspect    A break is a stretch whose picture shape differs from the
            programme's.  Where it applies this is the most accurate signal
            available - start errors of -0.36s three times running on ITV4 and
            -0.90s three times on Sky Mix, which is better than Comskip's own
            output on the same files.

Neither is sufficient alone and neither is a property of the channel:

    5USA     logo only        adverts and programme are both 16:9
    ITV4     both             aspect is the more accurate
    Legend   both             aspect is the more accurate
    Sky Mix  aspect only      no logo Comskip or this detector can find
    U&Dave   logo only
    BBC One  neither          correctly reports nothing

This is why per-channel profiles are the wrong answer.  Sky Mix alone needs
aspect for a 4:3 archive programme and the logo for a 16:9 one, so a "Sky Mix
profile" would be wrong half the time.  The techniques are tried per recording
and whichever fits wins.

A third technique exists purely as a fallback, for a recording neither of
these can say anything about - Grimm, 16:9 throughout with no logo either
technique can find.  It brackets from the density of black/silence/scene
coincidence events inside a candidate span rather than from a picture
property, and it is engaged only when shape and logo both propose nothing at
all, so it can never compete with or distort a recording either of them
already handles.  Checked against the corpus: BBC One and a second
no-advertising recording (BBC Three) both stay silent, and the other four
corpus recordings cannot be reached by this at all since shape or logo
already proposes brackets on every one of them.  See coincidence_brackets()
for the reasoning.

A fourth technique, sample aspect ratio, is not a fallback at all: it is
tried on every recording, the same as shape and logo, because the case it
exists for is different in kind - a recording where the existing
techniques already propose brackets, just wrong ones.  Some broadcasters
change a recording's declared pixel aspect ratio between programme and
advert without changing the decoded picture at all, which shape cannot see
by construction: the analysis frames are decoded at a fixed size that
discards source SAR before shape_track() ever runs.  Single-recording
validation only, prototyped and not yet checked against the rest of the
corpus - see sar_brackets() and CLAUDE.md, "Measured: SAR change...".

A fifth technique, programme anchors, does not propose break brackets at
all - it proposes the opposite, and derives breaks from the gaps.  Every
other technique here assembles a break directly from whatever evidence it
finds and, where more than one candidate overlaps, `build_breaks()` picks
the single highest-evidence one and discards the rest - which fails when a
real break's own evidence arrives in more than one piece, since an advert
break's content is heterogeneous (several different adverts, no signal
consistent throughout all of them) and easily fragments.  This is Comskip's
own strategy, not one invented here - see CLAUDE.md, "Comskip comparison" -
adapted to this file's own shape signal: find long, confident runs where
the picture matches the programme's own dominant shape, and report every
gap between two consecutive runs as one whole break, however fragmented the
evidence inside that gap would otherwise look.  A film's aspect ratio is
consistent throughout, which makes confident programme a genuinely easier
thing to anchor on than the heterogeneous content sitting in between.
Validated across all four ITV1 films in the corpus - see anchor_gaps().

MEMORY
------
The analysis frames are held as uint8 in a disk-backed memmap and reduced in
chunks.  An earlier version converted the whole array to float32 and took two
int16 gradient copies of it, which is over 1.5GB on an hour of video and hung
the machine it was running on.  Nothing here may hold more than one chunk in
float at a time.
"""

import argparse
import base64
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import time

# main.py and watcher.py have done this already (utils/blas_threads.py says
# why).  Here for when this file is run as a script, so that a corpus run
# measures the same arithmetic as the application.
os.environ["OPENBLAS_NUM_THREADS"] = "1"
import numpy as np

# Run as a script - the corpus harness, the command line - src/ is not on
# the path, so put it there before importing the project's own modules (the
# same arrangement the functions below make for theirs).  Without it the
# script stopped at this import and the corpus run scored nothing.
_SRC_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)
from utils.proc import run_quick  # noqa: E402

# ---------------------------------------------------------------------------
# Constants, all measured rather than assumed
# ---------------------------------------------------------------------------

# Analysis frames.  Two per second is enough to place a bracket to within half
# a second, which is finer than the edge refinement that follows it.
FPS = 2.0
GW, GH = 160, 90
# Edge-card frames (item 1u): the whole picture, in colour, this small.  An
# ident is a full-screen card, so its layout at this size is its fingerprint;
# 432 bytes a frame, under 10 MB for a three-hour recording.
CARD_W, CARD_H = 16, 9

# Break length bounds, measured across the thirteen hand-corrected breaks in
# the corpus.  They run from 100s (U&Dave) to 342s (5USA).
#
# The figure inherited from the first prototype was "two to four minutes",
# encoded as a 120-240s preference with a 360s ceiling, which peaked below
# almost every real break and could not represent 5USA's 342s break at all.
# A later correction to 180-360s was also wrong: it was derived without
# U&Dave's 100s break and penalised it nearly as hard as the original.
MIN_BREAK = 75.0
MAX_BREAK = 420.0

# The most of a recording a single boundary-exempt bracket may swallow.
#
# A bracket touching the recording's own start or end is exempt from
# MAX_BREAK, because the PVR's padding legitimately runs to ten minutes and
# a genuine change of content at the end has nothing on the far side to have
# overshot into.  That exemption is right and stays - but it was UNBOUNDED,
# and on 5star the corner search proposed "logo absent from 0.00 to 1995.00"
# on a 2581s recording.  It touched time zero, so the ceiling did not apply,
# and the detector reported one 33-minute break that removed all 25.2 minutes
# of programme and kept nothing but tail padding.  Its sibling bracket, the
# same span starting at 295s, was correctly dropped as "over 420s and not at
# an edge" - the exemption was the only thing that let the bad one through.
#
# score() called that detection "found 1/1, false 0": the giant bracket
# overlapped the one real advert, and nothing survived to count as a false
# positive.  A detector that deletes the programme must not be able to report
# a clean sheet, which is why this is a hard floor on the OUTPUT rather than
# another piece of evidence to be weighed.
#
# 0.50 sits in a wide flat band, not on a tuned edge.  Across the ten
# boundary-exempt brackets in run 21 the nine legitimate ones take 5.4% to
# 31.8% of their recording and the 5star one takes 77.0%; any threshold
# between roughly 35% and 70% gives the same answer on all ten.  A figure
# chosen inside a gap that wide is not carrying the result - see
# MASK_POLARITY_MIN for the same reasoning.
#
# This is a guard against catastrophe, not a tuned parameter.  It treats the
# symptom: the root cause on 5star is the corner search preferring a corner
# the logo is on 31.5% of the time to one it is on 71.4% of the time, which
# is a separate question and still open.
MAX_BOUNDARY_SHARE = 0.50

# The floor a break may reach when a remembered logo mask proposed it.
#
# MIN_BREAK is the length below which a bracket is not believed at all, and
# it is set where it is because the corpus contains nothing shorter than
# 100s.  U&Dave's Parks and Recreation runs 40-second breaks, which the
# corpus never contained and which MIN_BREAK therefore discards - the logo
# pass proposed five brackets on one recording and only two survived.
#
# Lowering MIN_BREAK itself would widen every technique's exposure to brief
# logo dropouts mid-programme, and would break sar_brackets()'s coarse sweep,
# which is only safe because nothing shorter than MIN_BREAK can produce a
# bracket (see the 60s sweep there).  So the lower floor applies ONLY to a
# bracket proposed by a remembered *persistent* mask - evidence that had to
# be learned from an edit the user corrected by hand, for this channel
# specifically - and only when both refined edges carry evidence, rather than
# the one end MIN_BREAK-length breaks need.  Every other technique, and every
# channel with no mask, is untouched.
MIN_BREAK_STRONG = 35.0

# Thresholds for the instant signals.  The ffmpeg defaults are far too loose
# on real broadcast material - the default blackdetect called 38% of the 5USA
# recording black.
BLACK_PIC = 0.98
BLACK_PIX = 0.10
BLACK_D = 0.04
SILENCE_DB = -45
SILENCE_D = 0.15
SCENE_TH = 0.40

# A column or row of the analysis frame counts as a black bar below this.
BAR_LEVEL = 24
# Frames over which a bar must persist to count as a bar rather than a dark
# scene.  Twenty-one analysis frames is about ten seconds.
SHAPE_WINDOW = 21
# The share of the recording the upper of a pair of shape buckets must hold
# before it counts as part of the programme's size (see shape_regions).
SHAPE_PAIR_MIN = 0.02
# Gradient magnitude above which an analysis pixel counts as an edge.
EDGE_LEVEL = 18
# Correlation above which two pixels are taken to belong to the same object.
CLUSTER_CORR = 0.6
# A logo is two-dimensional.  A cluster thinner than this, or this much longer
# than it is tall, is a bar edge rather than a logo: on a letterboxed BBC Three
# recording all four corners produced clusters exactly one pixel high - 57x1,
# 57x1, 27x1, 25x1 - as the letterbox boundary appeared and disappeared
# between the programme and the trailers either side of it.  Tracking that as
# a logo produced a break overlapping 219 seconds of the episode on a channel
# that carries no advertising at all.
MIN_CLUSTER_THICKNESS = 2
MAX_CLUSTER_ELONGATION = 10.0
# Persistence levels at which logo brackets are proposed, and how many of
# them must agree before a bracket is believed.  See logo_brackets().
LOGO_LEVELS = (12.0, 20.0, 28.0, 40.0)

# The on-fraction at or above which a corner is a plausible PERSISTENT logo.
#
# A channel DOG is on through the programme and off through the breaks, and
# the programme is most of a recording - so a real persistent logo reads as
# on for roughly two thirds to three quarters of it.
#
# A corner on for only a third is not a logo dropping through breaks.  On
# 5star it was a QR CODE, sitting bottom-right through the 10.6-minute
# infomercial that follows the programme.  The user spotted it in the
# recording; the arithmetic confirms it exactly.  The QR code is present for
# the trailing infomercial and absent for the programme, so the corner
# search - which assumes what it tracks is ON during programme and OFF
# during breaks - read it precisely backwards.  Its "logo absent" bracket,
# 0.00 to 1995.00, is the programme itself: the programme ends at 1943.28,
# a difference of 52 seconds.  Cutting that "break" removed the show.
#
# So the failure is not a marginal logo but an INVERTED one, and the
# on-fraction is what tells them apart: a real DOG is on for the programme,
# an advert's artwork is on for the advert.  Expect more of these - a QR
# code in the corner of an advert is now routine, and nothing about this is
# specific to 5star or to Channel 5.
#
# Used to TIER the corner candidates, not to filter them and not to rank
# within a tier.  Evidence still decides between corners of the same tier,
# because evidence is what separates a logo from picture detail and cluster
# size is known not to - see logo_track() and the Parks and Recreation
# recording, where a 234px cluster of ordinary picture detail beat the real
# 58px logo on size alone.  Nothing here reinstates size as a criterion,
# which matters doubly now: the 5star QR code formed a 157px cluster, the
# largest in the corpus, and the real 5STAR logo only 76px.
#
# 0.50 sits in a wide flat band.  Across the twelve corners chosen over the
# 30-recording corpus, the eleven that produced usable results are on for
# 62.9% to 75.3% of their recording; the one that did not is 5star's BR at
# 31.5%.  Any threshold between roughly 35% and 62% tiers all thirty
# identically, so this figure is not carrying the result.
#
# This is deliberately NOT the 0.30 floor in logo_track(), which answers a
# different question - whether a corner is modulated enough to bracket a
# break at all - and would remove candidates rather than rank them.  A
# recording whose only viable corner sits below this line still uses it.
LOGO_PERSISTENT_ON = 0.50
MIN_LEVEL_SUPPORT = 3
# A bracket only SOME persistence levels agree on must show more than a
# bare silence at one of its edges to be kept mid-programme (see
# build_breaks).  Measured on run 82t (2026-12-11, dev/scripts/
# evidence-census.py): every break in the corpus's final results that
# fewer than all four levels supported was false - tptv3 1467-1708 (a
# thin logo over busy old film read absent half the time) and Great!
# Action 1583-1696 mid-programme, tptv3 0-76 at the start - while all 128
# real ones had all four.  A bare silence (0.60, no black, no scene
# change) is common in programme: old film has hundreds.
PARTIAL_SUPPORT_EVIDENCE = 0.60

# A short break needs more than silences.  Old film is full of bare
# silences (tptv3: 417 silences against 11 blacks), so a logo that drops
# out for a minute over a busy scene finds one at each end almost
# anywhere.  Real breaks whose edges show nothing better than a silence
# were all 119-290 s long across the last thirty corpus runs; every
# false break of that kind was 67-82 s (tptv3 665-733 and 2201-2268,
# tptv-2 1610-1689, Great! Action 1583-1665).  Real short breaks carry a
# black between adverts.  Mid-programme only (2026-12-13).
SHORT_WEAK_BREAK = 100.0

# Fewest coincident pixels that can be a logo.  Measured: Sky Mix formed
# clusters of 18-38 pixels and BBC One, which carries no logo, only 3-6.
MIN_CLUSTER = 10

# Evidence forfeited per second of distance from the bracket edge.
EDGE_DISTANCE_COST = 0.04

# Where learned channel logos are remembered between recordings.
#
# Renamed from ad-logos.json when the detector became Chalkline.  The old file
# is not migrated: a mask is keyed on the channel and cheap to relearn from
# the next edit the user makes on that channel, so carrying stale entries
# across a rename buys nothing.
LOGO_STORE = os.path.expanduser("~/.config/snipwright/chalkline-logos.json")

# How much of a recording a corner must be on for its brackets to be worth
# anything.  Below the floor it is not bracketing breaks - it is on only
# during them, or it is picture detail - and above the ceiling it never goes
# off at all.  Unchanged since 2.6.x; named here so a measurement can widen
# the gate without touching detection (see dev/scripts/corner-evidence.py).
CORNER_ON_MIN = 0.30
CORNER_ON_MAX = 0.97

# Mask contrast above which the logo counts as present in a frame.
MASK_ON = 0.30

# How close to the recording's end a shape or SAR bracket must reach before
# it is taken as saying "the programme is over from here".  Twenty seconds
# covers the last frames the measurement does not reach.
TAIL_SWEEP_END = 20.0

# How far a break's start may sit from such a bracket's start and still be
# the same junction.  The two are measuring the same moment by different
# means - the logo going off, and the picture's shape changing - and over
# run 33 they agree to within 11s wherever both exist.
TAIL_SWEEP_NEAR = 30.0


def sweep_tail(breaks, shape_br, sar_br, duration):
    """Carry the last break through to the end of the recording.

    Item 1e.  A tail runs: programme, an advert break with the logo off, then
    continuity or the next programme with the logo back ON.  The detector
    cuts the advert break and stops there, because from then on the logo says
    "programme" - which leaves seven to ten minutes of continuity on the end
    of a trimmed recording, the user-visible half of item 1e.

    The logo finds the junction accurately (within a few seconds on 11 of the
    16 corpus recordings measured), so its START is kept exactly as it is.
    What the logo cannot say is that everything AFTER the break is continuity
    too.  A shape or SAR bracket that begins at that same junction and runs
    to the end of the recording does say it: the picture's shape changed when
    the programme ended and never changed back.

    So where such a bracket exists, the last break is extended to the end of
    the recording.  Where it does not, nothing happens - 5usa, legend,
    more4-2, tptv-2, tptv3 and the U&Dave recordings keep exactly the tails
    they have.

    Deliberately NOT taken from the bracket's own start: on more4 the shape
    changes 33s BEFORE the programme ends, and trimming from there would cut
    programme - the one direction that matters.

    The sweep starts at the FIRST break of the tail, not the last.  A tail is
    often cut in pieces - itv1-4's is 9237-9304 and 9334-9557 - and the last
    piece begins 102s after the junction, so matching on it would miss the
    very fragmentation this exists to close.  The pieces are absorbed into
    the one trim that runs to the end.
    """
    if not breaks or not duration:
        return breaks, None
    breaks = sorted(breaks)
    if breaks[-1][1] >= duration - TAIL_SWEEP_END:
        return breaks, None
    for lo, hi in list(shape_br or []) + list(sar_br or []):
        if hi < duration - TAIL_SWEEP_END:
            continue
        at = next((i for i, (a, _b) in enumerate(breaks)
                   if abs(a - lo) <= TAIL_SWEEP_NEAR), None)
        if at is None:
            continue
        gained = duration - breaks[-1][1]
        swept = breaks[:at] + [(breaks[at][0], duration)]
        return swept, (lo, hi, gained)
    return breaks, None


# Least share of a recording a remembered mask must read the logo in before
# it is used on that recording at all.
#
# A mask can simply fail to fit a recording - the channel changed its logo,
# the picture is framed differently, or two different pictures were joined
# under one name in the Remembered Logos dialog.  It then reads "absent"
# almost throughout, contributes nothing, and silently switches off both
# agreement checks (MASK_AGREE_ON, MASK_SELF_AGREE_ON) because it has no
# marks to agree with.  detect() used such a mask regardless.
#
# Measured over runs 31 and 32 (every mask, old and new, on every recording
# of its channel), as the share of the recording its marks cover: the masks
# that do not fit read 1.4% and 2.7% (Sky Mix, both masks, both recordings),
# 2.0% (ITV1 HD's 5px mask on the ITV1 SD recording) and 7.4% (Channel 4 HD
# on channel4-2).  Every mask that fits reads 44.6% or more - the lowest is
# More 4 on more4-2 - and most read 58-88%.  25% sits in the middle of a
# 37-point gap.  A skipped mask leaves the recording detected exactly as if
# its channel had no mask; the corner search runs either way.
MASK_FIT_MIN = 0.25

# Require the mask to be BRIGHTER than the ring around it before the logo
# counts as present, not merely edgier.
#
# edge_chunk() returns a boolean - (gx + gy) > EDGE_LEVEL - so every technique
# built on it sees "is there an edge here" and never which way the brightness
# goes.  That is blind to the one property separating U&Dave's DOG from the
# Rotorazer infomercial that defeats it: the DOG is white text on dark
# panelling, the advert is dark green text on white.  Measured on u&dave2 and
# u&dave3: programme frames are brighter than their surround 99.7% and 99.6%
# of the time, infomercial frames 0.5% of the time in both, with roughly 65
# luminance levels between the two means.  See "the remaining U&Dave defects"
# in CHALKLINE.md.
#
# ASSUMES A LIGHT LOGO.  Broadcast DOGs are overwhelmingly white or light and
# semi-transparent, but nothing guarantees it, and a channel whose logo is
# darker than its background would have its programme turned into break
# candidates - the unrecoverable direction.  Storing the polarity per mask at
# learn time is the correct fix and needs every mask relearned.
#
# SHIPPED OFF, deliberately, and differently from the tree this came from.
# The measurement that decides it is `--polarity-ab`, which derives the gated
# and ungated brackets from one decode and scores both; until that has been
# read against the whole corpus this stays off, so an ordinary detection run
# behaves exactly as the released version does.  A channel REGRESSING under
# the gate is the signal that polarity must be stored per mask instead.
MASK_POLARITY_GATE = False
# Luminance levels the mask must exceed its ring by.  Zero, deliberately: the
# measured separation is a sign flip with a ~65-level gap, and the brackets
# were identical anywhere from -8 to +4, so this constant is not carrying the
# result.  A figure chosen to sit inside a wide flat band is not the kind of
# invented constant that has cost this file three rounds.
MASK_POLARITY_MIN = 0.0

# A short "logo present" reading whose SURROUND is busy is an advert's own
# artwork, not the channel's logo.
#
# Found on ITV2 (2026-10-10): a MrQ advert puts a white "MrQ" wordmark
# top-left, over ITV2's mask.  mask_track() - mask minus ring - read present
# for 30 s and split a real break in two, keeping 30 s of adverts as
# programme.  The wordmark lights the mask almost as well as the logo does
# (0.87 against 1.00), so the contrast cannot tell them apart, and per-pixel
# template correlation was already measured and killed for the same reason
# (the U&Dave Rotorazer case below).  What differs is the ring: a DOG sits
# on its own, so the ring around the mask is close to unlit in programme
# (median 0.023 on that recording), while lettering spills into it (0.30).
#
# Per RUN, never per frame - busy programme pushes the ring to 0.18-0.30 at
# p90 on that same recording - and RELATIVE to the recording's own ring,
# never absolute.  dev/scripts/mask-ring-census.py listed every presence run
# on 36 corpus recordings plus that one (dev/logs/mask-ring-census.txt), and
# an absolute threshold is dead on that data: many channels' programme rings
# are busy all the time (Channel 4 HD 0.37, ITV1 0.22), and at every
# absolute value from 0.25 to 0.50 dropping busy runs put more programme
# into the absent spans than adverts.  Relative to the recording's median,
# simulated on the run boundaries:
#
#   ratio 3   programme +363s  adverts +1443s   (u&drama +129s programme)
#   ratio 5   programme  +48s  adverts  +725s
#   ratio 8   programme  +31s  adverts  +580s   every new span a true break
#   ratio 10  programme  +16s  adverts  +537s
#
# At 8 the "programme" seconds are the existing few-second edge offsets of
# breaks that were already absent there (5action, audioissuec4), not new
# spans; every span it creates or joins lies on a corrected break - on
# 5action, audioissuec4, 5usa and the ITV2 recording.  The run-length limit
# and the floor change nothing anywhere from 35 to 60 s and 0.05 to 0.10;
# both sit inside those flat bands.  The floor exists because a recording
# whose ring is almost never lit (5action, 0.009) would otherwise drop runs
# on noise.
#
# Purely subtractive on presence, which for a persistent mask means MORE
# absence - the direction that can eat programme, so this is the kind of
# change the corpus scoring has to confirm, not this simulation alone.
MASK_RING_RATIO = 8.0
MASK_RING_FLOOR = 0.10
MASK_RING_RUN_MAX = 60.0
# ...but on a channel whose logo sits over busy programme the ratio limit is
# out of reach: on Great! Action the median ring over present frames is
# ~0.17-0.21, so 8 x that is 1.4-1.7 on a measure that tops out at 1, and an
# advert's corner artwork (ring ~0.43, mask fill ~0.75) split its breaks
# untouched (2026-10-16).  So a run is also dropped when its ring is over
# MASK_RING_CAP absolute AND over MASK_RING_CAP_RATIO x the median - a
# lower ceiling that only matters where the ratio limit cannot be reached.
# Measured over 32 recordings (dev/scripts/ring-ratio-census.py).
MASK_RING_CAP = 0.40
# A mask bracket covering corner brackets with a gap of more than this
# between them is offered as a candidate too - see _assemble().
MASK_BRIDGE_GAP = 10.0
MASK_RING_CAP_RATIO = 2.0

# How much more often a pixel must be an edge just after a segment starts
# than during the rest of the programme before it is taken to be logo.
MASK_LEARN = 0.35
# A logo is a compact blob.  Its bounding box may span no more than this
# fraction of the picture, and must be at least this densely filled.
MASK_MAX_SPAN = 0.25
MASK_MIN_FILL = 0.25
# Fewest pixels a mask may have, and how decisive it must be at that size.
#
# Not MIN_CLUSTER: that governs the correlation clustering, which is a
# different measurement with different statistics, and borrowing its figure
# here threw away a real logo.  ITV's is small enough that only five pixels of
# a 160x90 analysis frame clear the learning threshold - but they clear it at
# +0.87 contrast, the most decisive of any channel measured, which is far
# better evidence than ten pixels scraping past at +0.36.  Small masks are
# allowed, on condition that they are emphatic.
MIN_MASK_PIXELS = 4

# How much of a corner bracket the remembered mask may call "logo present"
# before the bracket is discarded, and how close to either end of the
# recording a bracket must be to escape the test.
#
# The corner search is generic - find something that stays in a corner - while
# a remembered mask was learned from this channel from the user's own
# corrected edit.  Where they disagree, the mask is the better witness.
#
# 0.60 sits in the gap the corpus actually measured, and the gap is NARROW:
#
#   more4  15-243   54%  CORRECT (head padding) - must survive
#   tptv   512-550  67%  false positive        - must go
#   tptv   1158-1262 71%  false positive        - must go
#   legend 705-834  71%  false positive        - must go
#   tptv   1412-1523 85%  false positive        - must go
#
# Thirteen points between the highest correct reading and the lowest wrong
# one, on one recording each side, so this is NOT a wide flat band like
# MAX_BOUNDARY_SHARE.  The boundary exemption is doing real work rather than
# being belt-and-braces: more4's is head padding, where the channel logo
# genuinely is present through the continuity before the programme starts.
# If a future corpus narrows the gap further, prefer widening the exemption
# over moving this number.  Measured over run 30, the corner data has no
# cleaner line lower down: on u&dave3 a genuine advert's corner bracket reads
# 42% and its sibling 55%, against a false one on tptv3 at 45%.
MASK_AGREE_ON = 0.60

# The same test applied to the remembered mask's OWN brackets.
#
# A mask bracket is a stretch where "absent" readings recur at least every 8
# seconds (runs_of's merge_gap); the marks are stretches where "present"
# readings recur at least every 4.  A logo that is really there but keeps
# dropping under the threshold against a busy background - TPTV's thin
# line-art logo against period wallpaper - satisfies BOTH, so it reads as a
# break and as present at once.  Checked with the real functions: a logo lost
# for one sample every 5 seconds becomes a 115-second bracket 100% covered by
# its own marks, while real breaks - including one with seven bursts of
# advert artwork in the corner - read 0-10%.
#
# Measured over run 30, every mask bracket that became a GENUINE advert read
# 29% or less; the three that became false breaks read 56% (tptv 1199), 70%
# (legend 706) and 74% (tptv 512).  0.50 sits in that gap with room either
# side, which the corner figure above does not have.
MASK_SELF_AGREE_ON = 0.50

# How close to either end of the recording a bracket may be and escape both
# tests.  Padding is where the channel logo is legitimately present inside a
# correct cut (continuity either side of the programme): more4's head trim
# starts at frame 0, and tptv-2's tail trim at 4506-4645 ends 36 seconds short
# of the end, 77% covered, entirely inside the user's own tail cut.  Five
# seconds exempted the first and not the second.  Sixty exempts both, and in
# run 30 no bracket either rule dropped lies within 60 seconds of an end, so
# the wider figure changes nothing the corner rule had measured.
MASK_AGREE_EDGE = 60.0

# A corner bracket whose last (or first) stretch the remembered mask reads as
# continuously "logo present" for at least this long is trimmed back to where
# the mask sees the logo return - see mask_trims().  On a LEGEND Dukes of
# Hazzard episode the corner had 2017-2304.5 and 2017-2424.5, tied on support
# and evidence, and the longer won by the sort's accident (CHALKLINE.md, "an
# exact-tie bug"); the mask had the logo back from 2305.0 to 2435.0, so the
# extra 120 s were programme and 103 s of it were cut (2026-10-18).
MASK_TRIM_RUN = 60.0
# A mid-recording bracket's START moves on less: the mask holding the logo
# for this long past where the bracket begins is programme still running.
# On the same LEGEND episode the corner lost the faint logo over sunlit
# scenes at 2064 while the mask read it until 2114, 50 s in, and the break
# was cut 37 s early (2026-10-28).  Only the start - the head padding's end
# keeps MASK_TRIM_RUN, which the 5action and e4 measurements rest on.
MASK_TRIM_START_RUN = 30.0
#
# The trimmed reading is offered BESIDE the original, and replaces it only
# if build_breaks() admits it as a break in its own right (prefer_trimmed).
# Replacing it outright lost a whole break on 5action: the trimmed 3662-3737
# refined to 68 s, under MIN_BREAK, so the tail was taken from the EPG switch
# and 43 s of padding kept (corpus run 59b, 2026-10-21).  Requiring another
# candidate to agree with the trim instead (run 60) did not help 5action -
# one did - and lost e4's 52 s head gain.
SMALL_MASK_CONTRAST = 0.60

# How far either side of the programme the junction is looked for, when a
# channel has no advert breaks to contrast against.
JUNCTION_WINDOW = 90.0

# Constants for the fallback coincidence technique - see
# coincidence_brackets().  Measured on Grimm; checked afterwards against the
# corpus (BBC One and a second no-advertising recording both stay silent).
#
# "Strong" means a black interval with a silence overlapping it.
# coincidences() scores that 2.0, or 2.5 if a scene change agrees too; 1.9
# catches both and excludes every weaker, single-signal event.
COINCIDENCE_STRONG = 1.9
# Interior evidence density - weighted score per second, strictly between a
# candidate bracket's two edges - a bracket must clear.  On Grimm the three
# real breaks scored 0.076-0.107 and every other candidate a naive pairing
# produces scored 0.063 or below.  0.07 sits in that gap, biased
# toward the real breaks' side of it: a missed break costs a manual pass, an
# invented one costs programme material that cannot be recovered.
COINCIDENCE_DENSITY = 0.07

# How near the end of the file a cut has to reach to count as recording
# padding rather than an advert break.  The PVRs pad by about three minutes at
# the start and ten at the end.
PADDING_TOLERANCE = 5.0


# ---------------------------------------------------------------------------
# Progress reporting
# ---------------------------------------------------------------------------
#
# video_signals() and audio_signals() decode a recording once between
# them, and used to print nothing until they finished.  On an HD file that is
# a genuinely long silent gap - long enough that a real run was mistaken for
# a hang and nearly stopped.  ffmpeg's own "-progress" reports periodic
# key=value blocks as it runs; the helpers below turn that into a plain
# "how far through" line, printed unconditionally rather than only in
# verbose mode, because whether the tool is stuck is not a diagnostic
# question - it is the reason this exists.

def _fmt_hms(seconds):
    seconds = max(0, int(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


class ChalklineError(Exception):
    """Detection failed.  Mirrors ComskipError so callers handle both alike."""


class ChalklineCancelled(ChalklineError):
    """The caller asked to stop.  Raised from inside the ffmpeg read loops."""


def _run_ffmpeg_progress(cmd, duration, label, interval=15.0,
                         progress_cb=None, cancel_cb=None, cwd=None):
    """Run an ffmpeg command, reporting progress against a known duration.

    `-progress pipe:1` gives periodic key=value blocks on stdout, distinct
    from ffmpeg's normal logging - `out_time_ms` against the known
    duration is what turns that into a percentage.  Popen rather than
    subprocess.run(), because a report printed only after the process exits
    is the same silence this exists to fix.

    stdout and stderr are merged and read as one stream, continuously,
    rather than reading stdout in the loop and deferring stderr to the end
    the way an earlier version of this function did.  That earlier version
    deadlocked for real on a recording whose decode produced enough
    repeated warnings to fill the OS pipe buffer on stderr - nothing was
    draining it while the loop waited on stdout, so the child blocked
    trying to write and the loop blocked waiting to read, forever.
    Reproduced directly with a stand-in process that writes 20,000 lines to
    stderr: the old shape hung indefinitely, needing an external `timeout`
    to kill it; reading both streams as one completed the same case in
    0.14s.  `-nostats`/`-loglevel error` on the caller's cmd reduce the
    volume but do not bound it, so they are not a fix on their own -
    genuinely messy broadcast material is exactly the case that produces
    unbounded warnings.

    Returns everything that was not a progress line, which is what
    video_signals() and audio_signals() need to parse for their
    black/scene and silence output.

    `progress_cb(percent, label)` replaces the stderr report when given, so
    the GUI can drive a progress bar off the same figures the command line
    prints.  `cancel_cb()` is polled on every line; returning True terminates
    ffmpeg and raises ChalklineCancelled.  Both default to None, which leaves
    the command-line behaviour exactly as it was.
    """
    # errors="replace": ffmpeg prints the file's title as stored, and one that
    # is not valid UTF-8 stopped detection with UnicodeDecodeError.
    proc = subprocess.Popen(
        cmd + ["-progress", "pipe:1"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        errors="replace", bufsize=1, cwd=cwd)
    start = time.monotonic()
    last = 0.0
    out_time = 0.0
    other_lines = []
    while True:
        line = proc.stdout.readline()
        if not line:
            if proc.poll() is not None:
                break
            continue
        if cancel_cb is not None and cancel_cb():
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
            raise ChalklineCancelled("Advert detection cancelled.")
        line = line.rstrip("\n")
        if line.startswith("out_time_ms="):
            try:
                out_time = int(line.split("=", 1)[1]) / 1_000_000.0
            except ValueError:
                pass
            continue
        if line.startswith("progress="):
            now = time.monotonic()
            if now - last >= interval or line == "progress=end":
                elapsed = now - start
                speed = out_time / elapsed if elapsed > 0 else 0.0
                pct = (min(100.0, 100.0 * out_time / duration)
                       if duration > 0 else 0.0)
                if progress_cb is not None:
                    progress_cb(pct, label)
                elif duration > 0:
                    print(f"    {label}: {pct:4.1f}% "
                          f"({_fmt_hms(out_time)} / {_fmt_hms(duration)}, "
                          f"{speed:.1f}x realtime)", file=sys.stderr)
                else:
                    print(f"    {label}: {_fmt_hms(out_time)} elapsed, "
                          f"{speed:.1f}x realtime", file=sys.stderr)
                last = now
            continue
        other_lines.append(line)
    proc.wait()
    return "\n".join(other_lines)


# ---------------------------------------------------------------------------
# Probing and signal extraction
# ---------------------------------------------------------------------------

def probe(video):
    """Duration and frame rate of the recording."""
    out = run_quick(
        ["ffprobe", "-hide_banner", "-loglevel", "error", "-select_streams",
         "v:0", "-show_entries", "format=duration:stream=avg_frame_rate",
         "-of", "json", video],
        capture_output=True, text=True).stdout
    try:
        info = json.loads(out)
        duration = float(info["format"]["duration"])
        rate = info["streams"][0]["avg_frame_rate"]
        num, den = (rate.split("/") + ["1"])[:2]
        fps = float(num) / float(den) if float(den) else 25.0
    except Exception:
        duration, fps = 0.0, 25.0
    return duration, fps


# ffmpeg's mpegts muxer writes "Service01" into the SDT when nothing tells it
# otherwise, so a remuxed recording carries a name that identifies no channel
# - and, worse, the SAME name for every channel.  A logo learned under it
# would be looked up for every remuxed recording regardless of what it came
# from, quietly matching Channel 4's mask against ITV.  Rejected for exactly
# the reason program_num 1 is below: it is what a remuxer writes when the real
# identity has been thrown away.
#
# Quick Stream Fix now passes the original name through (see
# repair/stream_fix.py), but files repaired before that, and anything remuxed
# by other tools, still carry it.
_GENERIC_SERVICE = re.compile(r"^service\s*0*\d+$", re.IGNORECASE)


def channel_key(video):
    """A stable identifier for the channel a recording came from.

    Neither PVR preserves the whole picture, and they lose opposite halves of
    it.  Tvheadend remuxes to a single-service stream, so it renumbers the
    program to 1 and the original service id is gone - but it writes an SDT,
    so the channel name survives.  Jellyfin writes no SDT, so the name is
    gone - but it passes the original PAT through, so the DVB service id
    survives as the program number.

    Taking whichever is present gives a key for every recording either
    produces.  A name is not needed for a key: an opaque service id is just
    as good for looking up what was learned about a channel last time, which
    is the only thing a key is for.

    Returns something like "Sky Mix" or "sid:22272", or None if the recording
    carries neither - which is the case for a file that has been through an
    encoder.
    """
    out = run_quick(
        ["ffprobe", "-hide_banner", "-loglevel", "error", "-show_programs",
         "-of", "json", video],
        capture_output=True, text=True).stdout
    try:
        programs = json.loads(out).get("programs", [])
    except Exception:
        return None
    for p in programs:
        name = (p.get("tags") or {}).get("service_name", "").strip()
        if name and not _GENERIC_SERVICE.match(name):
            return name
    for p in programs:
        num = p.get("program_num")
        # Program 1 is what a remuxer writes when it has thrown the real
        # service id away, so it identifies nothing.
        if num not in (None, 0, 1):
            return f"sid:{num}"
    return None


def main_audio_stream(video):
    """Absolute ffprobe stream index of the recording's main audio track.

    A UK broadcast .ts often carries a second audio track - audio
    description - alongside the main mix, and there is no way to be sure
    which is which just from stream index or channel count: on two files
    checked directly, both audio streams were mp2/aac_latm, stereo, tagged
    "eng", with neither carrying the generic "default" disposition ffmpeg
    exposes for other purposes.  What UK DVB streams do flag is audio
    description specifically, via the visual_impaired/descriptions
    disposition - the same signal Snipwright's own export code
    (_usable_audio_tracks() in src/export/audio_checks.py) already relies on
    to keep from losing AD tracks on export, reused here for the opposite
    reason: to avoid feeding one into a filter meant to read the main
    soundtrack.

    Deep-probed (30M/60M) for the same reason exporter.py's version is: a
    sparse AD track - mostly silence between narration - can read as
    "0 Hz, 0 channels" on a shallow probe.  Confirmed directly on a real
    BBC One recording, whose AD track reads exactly that way even with
    this deep probe; it is still correctly flagged as AD by disposition
    regardless, since that comes from the stream header, not from
    successfully parsing its audio parameters.

    Returns None - "let the caller fall back to the first audio stream" -
    if there are fewer than two audio streams, or if disposition flags
    don't cleanly single out exactly one non-AD stream.  A detector
    guessing wrong here would silently corrupt the very signal
    coincidence_brackets() and refine_edge() both depend on, for every
    recording that has more than one audio track - a worse failure than
    falling back to something simple whenever the disposition data is not
    unambiguous.
    """
    out = run_quick(
        ["ffprobe", "-hide_banner", "-loglevel", "error",
         "-analyzeduration", "30M", "-probesize", "60M",
         "-select_streams", "a",
         "-show_entries",
         "stream=index:stream_disposition=visual_impaired,descriptions",
         "-of", "default=noprint_wrappers=1", video],
        capture_output=True, text=True).stdout

    described = {}
    cur = None
    for line in out.splitlines():
        line = line.strip()
        if line.startswith("index="):
            cur = line.split("=", 1)[1]
            described.setdefault(cur, False)
        elif cur is not None and (
                line.startswith("DISPOSITION:visual_impaired=1")
                or line.startswith("DISPOSITION:descriptions=1")):
            described[cur] = True

    if len(described) < 2:
        return None
    main = [idx for idx, is_ad in described.items() if not is_ad]
    return main[0] if len(main) == 1 else None


def stream_starts(video):
    """(video_start, audio_start) in container time, or (None, None).

    Needed because the two passes no longer share an ffmpeg run, and so no
    longer share a timebase.  See video_signals().
    """
    try:
        out = run_quick(
            ["ffprobe", "-v", "error", "-show_entries",
             "stream=codec_type,start_time", "-of", "json", video],
            capture_output=True, text=True).stdout
        streams = json.loads(out).get("streams", [])
    except Exception:
        return None, None

    def first(kind):
        for s in streams:
            if s.get("codec_type") == kind:
                try:
                    return float(s.get("start_time"))
                except (TypeError, ValueError):
                    return None
        return None

    return first("video"), first("audio")


def audio_signals(video, duration, verbose=False, progress_cb=None,
                  cancel_cb=None):
    """Silences, from an audio-only pass.

    Separate from the video work on purpose, and this is the whole reason the
    decode merge finally works.  An audio output in the same ffmpeg run
    perturbs the video frames: measured on u&dave with an identical filter
    graph, no audio gives frames byte-identical to the two-pass pipeline,
    while adding an audio output gives 601 vs 602 frames and a mean
    difference of 21.09/255 with 22.9% of pixels over 30 - the same signature
    that caused the second decode-merge revert.  Five ways of suppressing it
    were tried and all failed: `-fps_mode passthrough`, `-vsync 0`,
    `-max_interleave_delta 0`, `-copyts`, and routing audio through the
    filter graph.  The coupling cannot be turned off, so the audio is simply
    kept out of the video pass.

    It costs almost nothing on its own - audio decode measured at 0.84s per
    10-minute window of itv1-3, against ~15s for the video decode it lets us
    stop doing twice.  `-vn` is explicit so no video is decoded here at all.

    Audio is mapped via main_audio_stream() rather than left to ffmpeg's own
    default-stream selection, because a UK broadcast recording can carry an
    audio-description track alongside the main mix and there is no guarantee
    which one ffmpeg would pick.  BBC One reports `audio: stream 2` and stays
    correctly silent; itv1-3 reports `audio: stream 1`.
    """
    audio_stream = main_audio_stream(video)
    audio_map = f"0:{audio_stream}" if audio_stream is not None else "0:a:0"
    if verbose and audio_stream is not None:
        print(f"  audio: stream {audio_stream} identified as the main "
              f"track (an audio-description track is also present)",
              file=sys.stderr)
    cmd = [
        "ffmpeg", "-hide_banner", "-nostats", "-i", video,
        "-map", audio_map, "-vn",
        "-af", f"silencedetect=n={SILENCE_DB}dB:d={SILENCE_D}",
        "-f", "null", "-",
    ]
    text = _run_ffmpeg_progress(cmd, duration, "audio signals",
                                progress_cb=progress_cb, cancel_cb=cancel_cb)
    starts = [float(t) for t in re.findall(
        r"silence_start: (-?[\d.]+)", text)]
    ends = [float(t) for t in re.findall(r"silence_end: (-?[\d.]+)", text)]
    return [(s, ends[i] if i < len(ends) else s)
            for i, s in enumerate(starts)]


def video_signals(video, duration, workdir, verbose=False, progress_cb=None,
                  cancel_cb=None, want_cards=False):
    """Black frames, scene changes AND the analysis frames, in one decode.

    Previously two full decodes of the same video: instant_signals() for the
    black and scene events, analysis_frames() for the 160x90 frames.  One
    decode now feeds both through a split - blackdetect and scene selection
    on one branch, fps/scale on the other.

    These events do not propose breaks - on their own they fire constantly,
    at every inter-advert gap as much as at a break edge.  They exist to
    place an edge precisely once a technique has said roughly where to look.

    THE DECODE MERGE, REVERTED TWICE BEFORE THIS.  The first attempt mapped
    audio with a bare `-map 0:a`, which maps every audio stream rather than
    one, and broke BBC One.  The second fixed that but produced analysis
    frames that were genuinely misaligned - mean 24/255, a quarter of pixels
    over 30/255 - and moved u&dave's end edge by 36.82s.  That was blamed on
    ffmpeg's fps filter choosing a different sampling phase downstream of a
    split.

    That diagnosis was wrong, and the reason it stood for so long is worth
    remembering: the merged pass was compared against analysis_frames, and
    the two differed in TWO ways at once - the split, and the presence of an
    audio output.  Only the split was suspected.  Isolating them shows the
    split is innocent and the audio output is not; see audio_signals(), which
    is why silencedetect now runs on its own.

    With audio out of the way this is byte-identical to the two-pass output
    on 15 of the 18 corpus recordings.  The three that differ - itv1-2,
    itv1-3, itv1-4 - are damaged streams, all reporting "non-existing PPS 0
    referenced" and "decode_slice_header error", and they are not
    byte-reproducible against *themselves*: running the OLD pipeline twice on
    itv1-2 gives different bytes too.  Multithreaded H.264 error concealment
    is not deterministic, and `-threads 1` makes both paths agree exactly.
    The residual difference is mean 0.00/255, against 23.91/255 for the fault
    that caused the revert, and corpus runs 16, 17 and 18 all produced
    identical scores for those three recordings while it was present.

    Scene events are written to a temp file rather than piped through stdout,
    which is where -progress reports; the two would otherwise interleave into
    one unparseable stream.

    Frames come back as a read-only memmap so nothing here is obliged to hold
    the whole recording in memory.

    With want_cards=True a third, tiny branch of the same split also writes
    EDGE-CARD frames: the whole picture in colour at CARD_W x CARD_H, at the
    same FPS, one per analysis frame - and a fourth value is returned (None
    if they could not be read).  They are what an edge card (item 1u: a
    channel's ident at the start and end of each break, Film4's red card
    being the first) is recognised from.  Colour, because the case they are
    for is a FULL-SCREEN film, which has no black bars to set a card apart;
    measured on two letterboxed Film4 films the programme came no closer than
    26-29 in colour against the ident's own 1.6-1.8, and only 19-20 in
    greyscale, where a dim even scene could pass for a grey card.  Adding the
    branch leaves frames.raw byte-identical (checked when it was added): it
    is one more output of the split, which the notes above clear, not an
    audio output, which they do not.
    """
    # The scene file goes in the workdir under a BARE filename, and ffmpeg is
    # run from there.
    #
    # Its path is embedded inside the filter graph, where ffmpeg treats ':'
    # as an option separator and '\' as an escape.  A Windows temp path is
    # C:\Users\...\addetect-scenes-x.txt, so the colon ends the option and
    # every backslash is eaten:
    #
    #   Unable to parse option value "UsersPaulTempscenes.txt"
    #   Error applying option 'mode' to filter 'metadata'
    #
    # ffmpeg then never starts, no frames are written, and video_signals()
    # returns frames=None - so on Windows Chalkline could not analyse
    # anything at all.  Reported as "no logo clear enough to remember",
    # which named the wrong thing entirely.
    #
    # Escaping the path was tried and is fiddly enough to get wrong twice;
    # a bare filename has no colon and no separator to escape, so there is
    # nothing left to get wrong.  The input path is made absolute because
    # running from the workdir would otherwise break a relative one - which
    # it did, the first time this was written.
    scene_name = "addetect-scenes.txt"
    scene_path = os.path.join(workdir, scene_name)
    path = os.path.join(workdir, "frames.raw")
    card_path = os.path.join(workdir, "cards.raw")

    # setparams before the grey scale: FFmpeg 8 compares the source's colour
    # matrix with the grey output's, and for a source labelled bt709 (some UK
    # channels are) goes through RGB to convert between them, so the
    # picture's COLOUR changes its greys - up to 34 levels on a More4
    # recording.  FFmpeg 6.1 takes the luma alone.  Labelling the frames with
    # the matrix the scaler assumes for grey makes FFmpeg 8 do the same.  It
    # changes the label, not the picture, and 6.1's output is byte-identical
    # with or without it.
    graph = (f"[0:v]split={3 if want_cards else 2}[a][b]"
             f"{'[c]' if want_cards else ''};"
             f"[a]blackdetect=d={BLACK_D}:pic_th={BLACK_PIC}:"
             f"pix_th={BLACK_PIX},"
             f"select='gt(scene,{SCENE_TH})',"
             f"metadata=print:file={scene_name}[v1];"
             f"[b]fps={FPS},setparams=colorspace=bt470bg,"
             f"scale={GW}:{GH}[v2]")
    if want_cards:
        graph += (f";[c]fps={FPS},"
                  f"scale={CARD_W}:{CARD_H}:flags=area[v3]")
    cmd = [
        "ffmpeg", "-hide_banner", "-nostats",
        "-i", os.path.abspath(video),
        "-filter_complex", graph,
        "-map", "[v1]", "-f", "null", "-",
        "-map", "[v2]", "-pix_fmt", "gray", "-f", "rawvideo",
        os.path.abspath(path),
    ]
    if want_cards:
        cmd += ["-map", "[v3]", "-pix_fmt", "rgb24", "-f", "rawvideo",
                os.path.abspath(card_path)]
    cmd.append("-y")
    if verbose:
        print("  " + " ".join(cmd[:6]) + " ...", file=sys.stderr)
    text = _run_ffmpeg_progress(cmd, duration, "video signals",
                                progress_cb=progress_cb, cancel_cb=cancel_cb,
                                cwd=workdir)

    # Put these back on the timebase the rest of the detector expects.
    #
    # ffmpeg normalises output timestamps against the EARLIEST mapped stream.
    # The old combined pass mapped video and audio together, and audio always
    # starts first in these recordings, so every black and scene event was
    # referenced to the audio stream's start.  This pass maps video alone, so
    # it references video's start instead - and a transport stream does not
    # begin both at the same PTS.
    #
    # Measured: video minus audio start is +0.468s on u&dave and +0.849s on
    # itv1-2, and those are exactly the amounts by which the refined edges
    # moved (u&dave 0.49s to 0.04s mean, itv1-2 picking up a false positive
    # as its end edges shifted from +0.39 to -0.46).  Start edges did not
    # move at all, because shape brackets are indexed off np.arange(n)/FPS -
    # frame-index time, with no timestamp in it.
    #
    # silencedetect needs no such correction: audio_signals() references the
    # audio stream's start, which is what the old combined pass used too.
    vstart, astart = stream_starts(video)
    offset = 0.0
    if vstart is not None and astart is not None and vstart > astart:
        offset = vstart - astart
        if verbose:
            print(f"  timebase: video starts {offset:.3f}s after audio, "
                  f"shifting black/scene events to match", file=sys.stderr)

    scene_text = ""
    if os.path.isfile(scene_path):
        with open(scene_path, encoding="utf-8", errors="replace") as fh:
            scene_text = fh.read()
        os.unlink(scene_path)

    text = text + scene_text
    blacks = [(float(a) + offset, float(b) + offset) for a, b in re.findall(
        r"black_start:([\d.]+) black_end:([\d.]+)", text)]
    scenes = [float(t) + offset
              for t in re.findall(r"pts_time:([\d.]+)", text)]

    frames = None
    if os.path.isfile(path):
        n = os.path.getsize(path) // (GW * GH)
        if n >= 10:
            frames = np.memmap(path, dtype=np.uint8, mode="r",
                               shape=(n, GH, GW))
    if not want_cards:
        return blacks, scenes, frames
    cards = None
    if os.path.isfile(card_path):
        n = os.path.getsize(card_path) // (CARD_W * CARD_H * 3)
        if n >= 10:
            cards = np.memmap(card_path, dtype=np.uint8, mode="r",
                              shape=(n, CARD_H, CARD_W, 3))
    return blacks, scenes, frames, cards


# ---------------------------------------------------------------------------
# Technique one: picture shape
# ---------------------------------------------------------------------------

def rolling_min(values, window=SHAPE_WINDOW):
    """Smallest value in a window centred on each sample.

    Applied to bar widths, this recovers the true bar.  A dark scene makes the
    picture itself read as black at the edges, so a single frame can claim a
    bar that is not there; but over ten seconds at least one frame will carry
    content out to the real picture edge, and the minimum finds it.
    """
    pad = window // 2
    padded = np.pad(values, pad, mode="edge")
    view = np.lib.stride_tricks.sliding_window_view(padded, window)
    return np.min(view, axis=1)


def shape_track(frames, chunk=512):
    """Per-frame width and height of the active picture, in grid units.

    Black bars are found by asking which leading and trailing rows and columns
    are dark across their whole length.  This catches pillarbox (4:3 archive
    material inside a 16:9 transmission) and letterbox alike, and it is
    measured from frames that are being decoded for the logo search anyway.

    Each bar is then passed through a rolling minimum.  Without it the
    measurement is dominated by dark scenes rather than by real bars: on a
    Sky Mix recording the programme's shape fragmented across four different
    keys, which split its share of the running time so badly that the
    *adverts* became the dominant shape and every programme segment was
    reported as a break.  With it, the programme reads as the dominant shape
    for 90-100% of its frames and the breaks for 0.0%.
    """
    n = frames.shape[0]
    left = np.zeros(n, dtype=np.int16)
    right = np.zeros(n, dtype=np.int16)
    top = np.zeros(n, dtype=np.int16)
    bottom = np.zeros(n, dtype=np.int16)
    for i in range(0, n, chunk):
        block = np.asarray(frames[i:i + chunk])
        light_col = block.max(axis=1) >= BAR_LEVEL      # frames x GW
        light_row = block.max(axis=2) >= BAR_LEVEL      # frames x GH
        for j in range(block.shape[0]):
            cs = np.flatnonzero(light_col[j])
            rs = np.flatnonzero(light_row[j])
            if len(cs):
                left[i + j], right[i + j] = cs[0], GW - 1 - cs[-1]
            else:
                left[i + j] = right[i + j] = GW // 2
            if len(rs):
                top[i + j], bottom[i + j] = rs[0], GH - 1 - rs[-1]
            else:
                top[i + j] = bottom[i + j] = GH // 2
        del block, light_col, light_row
    widths = GW - rolling_min(left) - rolling_min(right)
    heights = GH - rolling_min(top) - rolling_min(bottom)
    return widths, heights


def shape_regions(widths, heights, times, tol=6):
    """Stretches whose picture shape differs from the programme's.

    The dominant shape is whichever occupies most of the recording, which is
    the programme: adverts are a small fraction of the running time.  A run
    that differs from it is a candidate break.
    """
    n = len(widths)
    if n == 0:
        return [], None

    def mode(values):
        """The programme's size, and its share of the recording.

        The size is the commonest bucket of `tol` units - unless a pair of
        neighbouring buckets elsewhere holds more between them.  A programme
        whose size sits on a bucket boundary is otherwise split in two: on
        Sky Mix, Star Trek: Deep Space Nine measures 119-120 units wide, and
        on half its episodes the frames fell 30% into the 114 bucket and 31%
        into the 120 one - so the full-width adverts and closing tail, 38% of
        the recording, were "the programme" and no break was found at all
        (fixed in 2.21.1).  The size taken from such a pair is its upper
        bucket, so the "larger than the programme" test below does not take
        the programme's own wider frames for a change.

        Only then.  When the commonest bucket is itself one of the winning
        pair, it stands as before: the first version of this fix always took
        the upper bucket of the pair, and on itv1-2 - a letterboxed film at
        72 units high, with 2.3% of frames at 78 - that raised the threshold
        past two adverts' opening seconds and put two break ends 34 seconds
        out (corpus run 86t).
        """
        vals, counts = np.unique((values // tol) * tol, return_counts=True)
        share = dict(zip(vals.tolist(), (counts / n).tolist()))
        single = max(share, key=share.get)
        best = max(share, key=lambda v: share[v] + share.get(v + tol, 0.0))
        if single in (best, best + tol):
            return int(single), share[single]
        upper = share.get(best + tol, 0.0)
        top = best + tol if upper > SHAPE_PAIR_MIN else best
        return int(top), share[best] + upper

    dom_w, share_w = mode(widths)
    dom_h, share_h = mode(heights)
    # A recording with no settled shape at all cannot use this technique.
    if max(share_w, share_h) < 0.35:
        return [], None

    # Only a picture *larger* than the programme's counts as a change.
    #
    # The comparison has to be one-directional.  A dark scene reads as a
    # smaller picture, because the content itself stops short of the real
    # frame edge and the unlit margin is indistinguishable from a bar - on
    # Sky Mix a seventy-second dark stretch measured 90-96 units wide against
    # the programme's 114 and was bracketed as a break, putting one edge 78
    # seconds out.  Darkness can only ever shrink the measured picture, while
    # a full-frame advert inside a pillarboxed programme is always wider and a
    # 16:9 advert inside a letterboxed film is always taller.  Testing only
    # for growth keeps the real signal and discards the artefact.
    bigger = (widths > dom_w + tol) | (heights > dom_h + tol)
    return runs_of(bigger, times), (dom_w, dom_h)


# ---------------------------------------------------------------------------
# Technique two: channel logo
# ---------------------------------------------------------------------------

def edge_chunk(block):
    """Edge map of one chunk of frames, kept small deliberately.

    The int16 promotion happens per chunk and is dropped immediately.  Doing
    this to a whole recording at once is what previously exhausted memory.
    """
    a = block.astype(np.int16)
    gx = np.abs(np.diff(a, axis=2))[:, :-1, :]
    gy = np.abs(np.diff(a, axis=1))[:, :, :-1]
    return (gx + gy) > EDGE_LEVEL


def corner_boxes(eh, ew):
    """The four corner search boxes, inset from the frame edge.

    Inset because the logo can sit inside the picture rather than on the
    frame edge - on one Sky Mix recording it is 17-23% across, on others it
    sits over the pillarbox bar - and because centre-frame captions such as
    BBC One's "Now on BBC One" must stay outside the search.
    """
    bh, bw = int(eh * 0.30), int(ew * 0.36)
    i = 2
    return {
        "TL": (slice(i, i + bh), slice(i, i + bw)),
        "TR": (slice(i, i + bh), slice(ew - i - bw, ew - i)),
        "BL": (slice(eh - i - bh, eh - i), slice(i, i + bw)),
        "BR": (slice(eh - i - bh, eh - i), slice(ew - i - bw, ew - i)),
    }


def logo_track(frames, times, chunk=512, verbose=False):
    """Find the logo, and say for each frame whether it is present.

    A logo is not merely a persistent edge - a locked-off camera shot is
    persistent too.  What distinguishes a logo is that its pixels switch on
    and off *together*, because they are one object being composited over
    changing pictures.  Selecting by temporal coincidence rather than by
    persistence is what separates a real logo from picture detail: it forms
    clusters of 18-38 pixels on channels that carry one, and only 3-6 on BBC
    One, which carries none.

    Every viable corner is returned rather than just one.  Choosing between
    them here is not possible: the obvious measure is cluster size, and it is
    wrong.  On a Parks and Recreation recording the bottom-left corner formed
    a 234-pixel cluster out of ordinary picture detail while the real logo,
    top-left, was 58 pixels - so the largest cluster won, proposed a
    1460-second "break", and the recording came back with nothing found at
    all.  Which corner carries the logo is settled by the caller, on the
    evidence its brackets turn out to be supported by.
    """
    n = frames.shape[0]
    eh, ew = GH - 1, GW - 1
    boxes = corner_boxes(eh, ew)

    # Accumulate each corner's edge history as bit-packed rows, so the whole
    # recording's edge map for a corner costs about an eighth of a byte per
    # pixel per frame rather than a full byte.
    history = {c: [] for c in boxes}
    for i in range(0, n, chunk):
        e = edge_chunk(np.asarray(frames[i:i + chunk]))
        for c, (ys, xs) in boxes.items():
            history[c].append(np.packbits(
                e[:, ys, xs].reshape(e.shape[0], -1), axis=1))
        del e

    found = []
    for c, (ys, xs) in boxes.items():
        bh = ys.stop - ys.start
        bw = xs.stop - xs.start
        packed = np.concatenate(history[c], axis=0)
        npix = bh * bw
        sub = np.unpackbits(packed, axis=1)[:, :npix].astype(np.float32)
        del packed

        # A logo pixel is on for a good share of the recording but not all of
        # it, since it drops through every break.
        p = sub.mean(axis=0)
        cand = np.flatnonzero((p >= 0.05) & (p <= 0.75))
        if len(cand) < MIN_CLUSTER:
            del sub
            continue

        X = sub[:, cand]
        del sub
        Xc = X - X.mean(axis=0)
        sd = Xc.std(axis=0)
        sd[sd == 0] = 1.0
        corr = (Xc.T @ Xc) / (n * np.outer(sd, sd))
        del Xc
        seed = int(np.argmax((corr >= CLUSTER_CORR).sum(axis=1)))
        clust = np.flatnonzero(corr[seed] >= CLUSTER_CORR)
        del corr
        if len(clust) < MIN_CLUSTER:
            del X
            continue

        # Reject bar edges before they can become logos.
        cy, cx = np.divmod(cand[clust], bw)
        cw = int(cx.max() - cx.min() + 1)
        ch = int(cy.max() - cy.min() + 1)
        if min(cw, ch) < MIN_CLUSTER_THICKNESS or \
                max(cw, ch) > MAX_CLUSTER_ELONGATION * max(min(cw, ch), 1):
            if verbose:
                print(f"    corner {c}: cluster {len(clust)}px is {cw}x{ch} - "
                      f"a line, not a logo", file=sys.stderr)
            del X
            continue

        track = X[:, clust].mean(axis=1)
        del X
        on = track > 0.5
        if verbose:
            print(f"    corner {c}: cluster {len(clust)}px, "
                  f"on {100 * on.mean():.1f}%", file=sys.stderr)
        # A logo that is on almost always or almost never is not being
        # modulated by breaks and cannot bracket one.  Named constants so a
        # measurement can widen the gate without touching detection - item
        # 1g asks what the low side is throwing away, and an advert's own
        # logo, on only through the breaks, lands there.
        if not (CORNER_ON_MIN <= on.mean() <= CORNER_ON_MAX):
            continue
        found.append((c, len(clust), on))

    return found


# ---------------------------------------------------------------------------
# Turning tracks into brackets
# ---------------------------------------------------------------------------

def sustained(flag, times, min_len):
    """Drop true-runs shorter than `min_len`.

    Applied to the logo track before its gaps are taken.  A single advert
    carrying the channel's own branding lights the logo detector for a few
    seconds in the middle of a break and splits the logo-off run in two - on
    5USA a 24-second blip at 3062s cut the third break 108 seconds short, and
    Comskip's own log shows it failing on that same break the same way.  A
    genuine programme segment holds its logo for minutes, so requiring the
    logo to persist before it counts removes the blips without touching
    anything real.
    """
    out = np.array(flag, dtype=bool, copy=True)
    idx = np.flatnonzero(out)
    if len(idx) == 0:
        return out
    start = prev = idx[0]
    for i in list(idx[1:]) + [None]:
        if i is None or i != prev + 1:
            if times[prev] - times[start] < min_len:
                out[start:prev + 1] = False
            if i is not None:
                start = i
        if i is not None:
            prev = i
    return out


def mask_disagreements(brackets, marks, duration, threshold):
    """Split brackets into those the remembered mask allows and those it
    contradicts.

    `brackets` are (lo, hi, ...) tuples - anything after the first two
    values is carried through untouched - and `marks` the mask's smoothed
    "logo present" spans.  A bracket is contradicted when the marks cover
    more than `threshold` of it, unless it lies within MASK_AGREE_EDGE of
    either end of the recording, where padding legitimately carries the
    channel logo.

    Returns (kept, dropped) where dropped holds (lo, hi, fraction).  Only
    ever removes: with no marks, everything is kept.
    """
    if not marks:
        return list(brackets), []
    kept, dropped = [], []
    for br in brackets:
        lo, hi = br[0], br[1]
        span = hi - lo
        touches_edge = (lo <= MASK_AGREE_EDGE
                        or hi >= duration - MASK_AGREE_EDGE)
        if span <= 0 or touches_edge:
            kept.append(br)
            continue
        on = sum(max(0.0, min(b, hi) - max(a, lo)) for a, b in marks)
        if on / span > threshold:
            dropped.append((lo, hi, on / span))
        else:
            kept.append(br)
    return kept, dropped


def mask_trims(brackets, marks, duration, min_run=MASK_TRIM_RUN,
               min_start_run=MASK_TRIM_START_RUN):
    """Trim brackets whose end (or start) the remembered mask reads as programme.

    `marks` are the mask's smoothed "logo present" spans.  A span that starts
    inside a bracket and runs on to its end, `min_run` seconds or more of it
    inside, means the logo came back that long before the bracket says the
    break ended: the bracket's end moves to where the span starts.  The same
    for a span that covers the bracket's start, `min_start_run` seconds of
    it inside.  Within MASK_AGREE_EDGE of
    the recording's start only the bracket's end may move, and within it of
    the end not at all, for the reason mask_disagreements() gives.

    Returns (brackets, trimmed): every original bracket, plus each trimmed
    reading as an extra candidate after its original, and trimmed holding
    (lo, hi, new_lo, new_hi).  Pass `trimmed` to build_breaks() as
    prefer_trimmed, which drops an original only when its trimmed reading
    survives as a break - so a trim can never lose a break.
    """
    if not marks:
        return list(brackets), []
    out, trimmed = [], []
    slack = 2.0      # the marks are smoothed; an end may lag by a sample
    for br in brackets:
        lo, hi = br[0], br[1]
        at_head = lo <= MASK_AGREE_EDGE
        at_tail = hi >= duration - MASK_AGREE_EDGE
        if at_head and at_tail:
            out.append(br)
            continue
        new_lo, new_hi = lo, hi
        for a, b in marks:
            # The head padding's END may move: the logo back for a minute
            # or more before the bracket ends is the programme under way.
            # A LEGEND Dukes of Hazzard episode's head ran to 367 s with the
            # logo back from 266.5 and the programme starting at 281.4
            # (2026-10-21).  The edge itself is never moved, nor a start
            # near the end, where continuity carries the logo (more4).
            if (not at_tail and lo < a < hi and b >= hi - slack
                    and hi - a >= min_run):
                new_hi = min(new_hi, a)
            if (not at_head and not at_tail and lo < b < hi
                    and a <= lo + slack and b - lo >= min_start_run):
                new_lo = max(new_lo, b)
        out.append(br)
        if (new_lo, new_hi) != (lo, hi) and new_hi > new_lo:
            trimmed.append((lo, hi, new_lo, new_hi))
            out.append((new_lo, new_hi) + tuple(br[2:]))
    return out, trimmed


def logo_brackets(logo_on, times):
    """Propose break brackets from the logo track, with a support count.

    There is no single right value for how long the logo must persist before
    a stretch counts as programme, and pretending otherwise costs real
    detections.  Swept jointly against the two corpus recordings that rely on
    the logo, 5USA needs 26 to 30 seconds - below it a 24-second advert
    carrying channel branding splits its third break and cuts it 108 seconds
    short - while U&Dave needs 12 or less, because above that a genuine
    98-second stretch of flickering logo is erased, the bracket grows past
    the plausible-length ceiling and the break is lost entirely.  No value
    satisfies both, and no combination of gap-closing and persistence gave a
    clean sweep.

    So the threshold is not chosen.  Brackets are proposed at every level and
    each is scored by how many levels agree with it.  A real break is
    bracketed at all four; an artefact of over-filtering appears at only the
    highest one or two.  Requiring agreement from most of the levels keeps
    every true break in both recordings and discards every false one.
    """
    per = {}
    for level in LOGO_LEVELS:
        per[level] = runs_of(~sustained(logo_on, times, level), times)
    candidates = sorted({span for spans in per.values() for span in spans})
    out = []
    for lo, hi in candidates:
        support = sum(
            1 for level in LOGO_LEVELS
            if any(min(hi, d) - max(lo, c) > 0.5 * (hi - lo)
                   for c, d in per[level]))
        if support >= MIN_LEVEL_SUPPORT:
            out.append((lo, hi, support))
    return out


def runs_of(flag, times, min_len=MIN_BREAK, merge_gap=8.0):
    """Contiguous stretches where `flag` is true, in seconds.

    Short interruptions are bridged first.  A single advert carrying the
    channel's own branding, or one frame of the programme's shape appearing
    mid-break, must not split a break in two - that is what caused two of the
    corpus breaks to be bracketed 100 seconds short.
    """
    n = len(flag)
    if n == 0:
        return []
    idx = np.flatnonzero(flag)
    if len(idx) == 0:
        return []
    spans = []
    start = idx[0]
    prev = idx[0]
    for i in idx[1:]:
        if times[i] - times[prev] > merge_gap:
            spans.append((start, prev))
            start = i
        prev = i
    spans.append((start, prev))
    out = []
    for a, b in spans:
        t0, t1 = times[a], times[b]
        if t1 - t0 >= min_len:
            out.append((float(t0), float(t1)))
    return out


# ---------------------------------------------------------------------------
# Edge refinement
# ---------------------------------------------------------------------------

def coincidences(blacks, silences, scenes, window=0.5):
    """Instants where black, silence and a scene change occur together.

    Counted jointly rather than summed per signal.  A single black-and-silent
    frame trips all three detectors, so adding their scores independently
    triple-counts one event and makes a common inter-advert gap look like
    overwhelming evidence.
    """
    events = []
    for a, b in blacks:
        mid = (a + b) / 2.0
        score = 1.0
        if any(s <= mid + window and e >= mid - window for s, e in silences):
            score += 1.0
        if any(abs(t - mid) <= window for t in scenes):
            score += 0.5
        events.append((mid, score))
    for s, e in silences:
        mid = (s + e) / 2.0
        if any(abs(mid - m) <= window for m, _ in events):
            continue
        score = 0.6
        if any(abs(t - mid) <= window for t in scenes):
            score += 0.4
        events.append((mid, score))
    events.sort()
    return events


def refine_edge(t, events, bracket, edge, search=20.0):
    """Move a bracket edge onto the nearest strong instant evidence.

    Searching *inward* from the bracket only.  The bracket produced by either
    technique reliably overshoots - the logo drops before the break begins and
    returns after it ends - so the true edge lies inside, and a symmetric
    search would as readily move the edge further out.
    """
    lo, hi = bracket
    if edge == "start":
        window = [(m, s) for m, s in events if t - 2.0 <= m <= t + search]
    else:
        window = [(m, s) for m, s in events if t - search <= m <= t + 2.0]
    window = [(m, s) for m, s in window if lo - 2.0 <= m <= hi + 2.0]
    if not window:
        return t, 0.0
    # Trade evidence strength off against distance from the bracket edge,
    # rather than taking the strongest and using distance only to break ties.
    #
    # The bracket is a strong prior and the true edge sits near it, so an
    # event further inside needs to be substantially better to be worth
    # moving to.  A hard threshold gets this wrong: at the end of ITV4's
    # first break the true edge is a silence with no black frame, scoring
    # 0.60, while an inter-advert gap eleven seconds inside it has a full
    # black-and-silence coincidence scoring 1.00.  Ranking by strength picked
    # the gap and put the edge 10.9 seconds early; the penalty picks the
    # silence, which is 0.1 seconds from the hand-corrected boundary.
    best = max(window, key=lambda ms: ms[1] - EDGE_DISTANCE_COST * abs(ms[0] - t))
    return best[0], best[1]


def build_breaks(brackets, events, analysis_end, short_ok=(), verbose=False,
                 duration=0.0, prefer_trimmed=()):
    """Refine every bracket into a break, and choose between the overlaps.

    `short_ok` lists the raw (lo, hi) spans allowed down to
    MIN_BREAK_STRONG rather than MIN_BREAK - in practice the brackets a
    remembered persistent mask proposed.  Those also have to clear a
    stricter evidence test than the rest: both refined edges must show
    something, not just one.  See MIN_BREAK_STRONG.

    Brackets compete rather than merge.  The same break is often proposed
    several times over, by different persistence levels or by both techniques
    at once, and taking the union of overlapping proposals would always yield
    the longest and therefore the loosest answer.  Ranking them by how many
    levels support them and then by the evidence found at their refined edges
    picks the best-attested version instead.

    A bracket whose raw edge sits at (or essentially at) `analysis_end` is
    exempt from MAX_BREAK.  That ceiling exists to catch a runaway false
    candidate - picture noise misread as a change that never actually ends -
    not a genuine, permanent change in content with nothing on the far side
    of it to have overshot into.  Confirmed directly on itv1-4: the film
    ends and something else follows for the rest of the recording - what,
    is not this detector's business to know or assume, see
    programme_anchors() and anchor_gaps() for the same principle applied to
    what counts as a candidate in the first place.  shape found the
    transition correctly, refining to within 0.7s of the true end, but its
    raw bracket ran to the recording's own last analysed frame, making it
    826s long, and was discarded by the length ceiling alone - with nothing
    else to compete with it, a mask candidate 97 seconds later won instead,
    and the whole tail was kept as if it were still the film.

    `analysis_end` deliberately means the last timestamp this detector
    actually looked at (`times[-1]` in detect(), i.e. `(n-1)/FPS` for the n
    analysis frames decoded) - not the recording's probed container
    duration, which is a different number measured a different way and is
    not guaranteed to agree with it.  The first version of this fix used
    the probed duration and silently failed on the very file it was
    written for: shape's raw bracket is bounded by the analysis grid's own
    last sample, but the container duration ffprobe reports can sit more
    than a second beyond that for a real broadcast recording, so the
    at-edge check evaluated false and the fix never engaged.  Confirmed by
    running the real fix against a real corpus batch and watching it not
    change itv1-4's output at all before this was caught.  Compare against
    the same reference the brackets themselves are built from, not a
    second, independent measurement of "how long is this file".

    The 1.0s tolerance is for ordinary frame-boundary rounding, not a real
    design choice - a bracket landing meaningfully short of either edge
    should still be judged the normal way.
    """
    scored = []
    admitted = {}       # raw (lo, hi) -> its scored entries
    start_ev = {}       # raw (lo, hi) -> best evidence at its refined start
    short_ok = {(round(lo, 3), round(hi, 3)) for lo, hi in short_ok}

    # Why each bracket did not become a break.  Every `continue` below is a
    # decision the log used to swallow: a verbose run reported which
    # techniques proposed how many brackets, and then the breaks that came
    # out, with nothing in between.  Working out why a bracket vanished
    # meant inferring it from absences, which cost two rounds of guessing on
    # a U&Dave recording before the answer turned out to be visible in the
    # numbers all along.
    def note(lo, hi, support, reason):
        if verbose:
            print(f"    dropped {lo:8.2f} - {hi:8.2f} ({hi - lo:6.1f}s, "
                  f"support {support}): {reason}", file=sys.stderr)

    for lo, hi, support in brackets:
        # A bracket a remembered mask proposed may be shorter, because the
        # mask is evidence learned from this channel specifically rather
        # than inferred from the picture on the spot.
        is_short_ok = (round(lo, 3), round(hi, 3)) in short_ok
        floor = MIN_BREAK_STRONG if is_short_ok else MIN_BREAK
        if hi - lo < floor:
            note(lo, hi, support, f"shorter than {floor:.0f}s")
            continue
        at_edge = (lo <= 1.0) or \
            (analysis_end > 0 and hi >= analysis_end - 1.0)
        a, sa = refine_edge(lo, events, (lo, hi), "start")
        b, sb = refine_edge(hi, events, (lo, hi), "end")
        if b - a < floor:
            note(lo, hi, support,
                 f"refined to {b - a:.1f}s, under {floor:.0f}s")
            continue
        # The boundary exemption is bounded.  Measured against the analysed
        # span rather than the container duration, for the same reason
        # at_edge is - they are different numbers measured different ways,
        # and mixing them would make the share depend on which one happened
        # to be larger.  See MAX_BOUNDARY_SHARE.
        span = analysis_end if analysis_end > 0 else (duration or 0.0)
        if (at_edge and span > 0
                and (b - a) > MAX_BOUNDARY_SHARE * span):
            note(lo, hi, support,
                 f"refined to {b - a:.1f}s, "
                 f"{100.0 * (b - a) / span:.0f}% of the recording - a bracket "
                 f"at an edge may exceed {MAX_BREAK:.0f}s but not swallow "
                 f"the programme")
            continue
        if b - a > MAX_BREAK and not at_edge:
            note(lo, hi, support,
                 f"refined to {b - a:.1f}s, over {MAX_BREAK:.0f}s "
                 f"and not at an edge")
            continue
        # The recording's own start and end are junctions in their own
        # right: nothing precedes the first frame and nothing follows the
        # last, so an edge that sits on one needs no black or silence to
        # prove it is a boundary.  Without this, a recording that opens
        # mid-advert-break is kept in full whenever one advert cuts
        # straight into the next with no black between - measured on a
        # U&Dave recording where brackets of 161s and 193s both sat at
        # time zero and both were discarded for having no evidence, and
        # 291 seconds of adverts were kept as programme.
        #
        # Deliberately NOT counted towards the evidence score below.  This
        # decides whether a bracket is admitted, not how it ranks against
        # an overlapping one, so no existing competition is reordered and
        # a corpus score can only change by a bracket newly admitted.
        has_start = sa > 0.0 or lo <= 1.0
        has_end = sb > 0.0 or (analysis_end > 0
                               and hi >= analysis_end - 1.0)
        # A break needs evidence at at least one end, or it is a shape or
        # logo artefact rather than a junction.
        if not has_start and not has_end:
            note(lo, hi, support, "no evidence at either refined edge")
            continue
        # A short break has to do better than that: both ends must show
        # something.  A 40-second gap is short enough to be an ordinary dark
        # or quiet passage of programme, and one lucky edge is not enough to
        # tell those apart - the length itself was carrying that weight for
        # every other bracket here.
        if b - a < MIN_BREAK and not (has_start and has_end):
            note(lo, hi, support,
                 f"short break with evidence at one edge only "
                 f"(start {sa:.2f}, end {sb:.2f})")
            continue
        # Partial agreement plus nothing better than a bare silence at
        # either end is the shape of a thin logo lost over busy programme,
        # not of a break - see PARTIAL_SUPPORT_EVIDENCE.  At a recording
        # edge only the inner end can show anything (the edge itself needs
        # no evidence), so that end is the one judged: tptv3's 0-76 head
        # was kept on support 3 with nothing at 76 s.  Every real break at
        # a recording edge in the last thirty corpus runs had all four
        # levels (2026-12-13).
        if at_edge:
            inner = sb if lo <= 1.0 else sa
            weak = inner <= PARTIAL_SUPPORT_EVIDENCE + 1e-9
        else:
            weak = max(sa, sb) <= PARTIAL_SUPPORT_EVIDENCE + 1e-9
        if support < len(LOGO_LEVELS) and weak:
            note(lo, hi, support,
                 f"only {support} of {len(LOGO_LEVELS)} levels agree and "
                 f"neither edge shows more than a silence "
                 f"(start {sa:.2f}, end {sb:.2f})")
            continue
        # Short and only silences at its ends: see SHORT_WEAK_BREAK.
        if (not at_edge and b - a < SHORT_WEAK_BREAK
                and max(sa, sb) <= PARTIAL_SUPPORT_EVIDENCE + 1e-9):
            note(lo, hi, support,
                 f"under {SHORT_WEAK_BREAK:.0f}s with nothing better than a "
                 f"silence at either end (start {sa:.2f}, end {sb:.2f})")
            continue
        if verbose:
            edge = ""
            if sa <= 0.0 and has_start:
                edge = " [start at recording boundary]"
            elif sb <= 0.0 and has_end:
                edge = " [end at recording boundary]"
            print(f"    kept    {lo:8.2f} - {hi:8.2f} -> {a:8.2f} - {b:8.2f} "
                  f"({b - a:6.1f}s, support {support}, "
                  f"evidence {sa:.2f}+{sb:.2f}){edge}", file=sys.stderr)
        # Ranked by support, then evidence, then - on an exact tie - the
        # SHORTER reading.  The tie used to fall through to the start and end
        # times, so the later-ending candidate won purely by sort order: on
        # more4-2 that cut 20 s and 31 s more programme than its tied twin
        # (2026-10-24; CHALKLINE.md "an exact-tie bug").  A miss is the lesser
        # failure, so a tie goes to the reading that cuts less.
        scored.append((support, sa + sb, -(b - a), a, b))
        admitted.setdefault((round(lo, 3), round(hi, 3)), []).append(
            scored[-1])
        key = (round(lo, 3), round(hi, 3))
        start_ev[key] = max(start_ev.get(key, 0.0), sa)
    # A bracket whose mask-trimmed reading was itself admitted gives way to
    # it - see mask_trims().  Only then: a trimmed reading too short to be a
    # break leaves its original standing.
    #
    # A moved START must also land on evidence.  Inside a real break an
    # advert's corner artwork can read as the logo for the break's first
    # 50 s: on a Burn Notice episode (Great! Action) the start trim took
    # 1830 to 1880.5, where nothing marks an edge, and with the original
    # gone the break came out in two pieces with 30 s of adverts between.
    # Every start trim that helped - LEGEND's Hazzard, e4, 5action - landed
    # on black or silence (evidence 1.0-2.0); that one on 0.00 (2026-10-28).
    for lo, hi, nlo, nhi in prefer_trimmed:
        nkey = (round(nlo, 3), round(nhi, 3))
        if nlo != lo and start_ev.get(nkey, 0.0) <= 0.0:
            continue
        if nkey in admitted:
            for item in admitted.get((round(lo, 3), round(hi, 3)), []):
                if item in scored:
                    scored.remove(item)
                    if verbose:
                        print(f"    gave way {lo:8.2f} - {hi:8.2f} to its "
                              f"trimmed reading {nlo:.2f} - {nhi:.2f}",
                              file=sys.stderr)
    scored.sort(reverse=True)
    chosen = []
    for support, evidence, _neg_len, a, b in scored:
        clash = next(((c, d) for c, d in chosen
                      if min(b, d) - max(a, c) > 0), None)
        if clash is not None:
            # Not a fault - see the note above about brackets competing
            # rather than merging - but it is the outcome hardest to work
            # out from the outside, because the losing bracket leaves no
            # trace at all in the result.
            if verbose:
                print(f"    lost    {a:8.2f} - {b:8.2f} (support {support}, "
                      f"evidence {evidence:.2f}) overlaps kept "
                      f"{clash[0]:.2f} - {clash[1]:.2f}", file=sys.stderr)
            continue
        chosen.append((a, b))
    return snap_to_edges(sorted(chosen), analysis_end, duration)


# How close to the start or end of the recording a break has to land before
# it is taken to reach it.
#
# A refined edge lands on the nearest strong evidence, which for a break
# running to the end of a recording is the last black frame - and a
# broadcast recording usually carries a fraction of a second beyond that.
# The remainder is then kept as a scene, and a scene of four frames is never
# something anyone wanted: it exports as a broken fragment.  Observed on a
# U&Dave recording, where a break refined to 42:59.16 of a 43:00.03 file and
# left thirteen frames stranded behind it.
#
# Two seconds is well below the shortest real scene and well above the
# fraction of a second at issue.
EDGE_SNAP = 2.0


def snap_to_edges(breaks, analysis_end, duration=0.0):
    """Extend a break that all but reaches the start or end of the recording.

    Only ever lengthens a break, and only into a gap too short to be a scene,
    so it cannot swallow programme.  A break that genuinely stops short of
    the end by any usable amount is left exactly where it was.

    The tail is closed against `duration`, not `analysis_end`.  Those are two
    different numbers - see build_breaks() on why `analysis_end` is the last
    frame this detector looked at rather than the container's probed length -
    and the fragment being removed here lives in the gap between them.  The
    first version snapped to `analysis_end`, which on the recording it was
    written for was already exactly where the break ended, so it did nothing
    whatever and the thirteen-frame scene survived untouched.
    """
    if not breaks:
        return breaks
    out = [list(b) for b in breaks]
    if out[0][0] <= EDGE_SNAP:
        out[0][0] = 0.0
    if analysis_end > 0 and out[-1][1] >= analysis_end - EDGE_SNAP:
        out[-1][1] = max(duration, analysis_end)
    return [tuple(b) for b in out]


# ---------------------------------------------------------------------------
# Technique three: coincidence density (fallback only)
# ---------------------------------------------------------------------------

def coincidence_brackets(events):
    """Propose brackets from coincidence density alone.

    For a recording neither shape nor logo can say anything about.  Grimm is
    16:9 throughout, so the shape technique has no change to find, and no
    usable logo has been found either by the corner search or by a
    remembered mask.  Both established techniques correctly report nothing -
    but nothing is the wrong answer here, because three real breaks exist.

    What is left is the black/silence/scene coincidence events themselves.
    Pairing every "strong" one - a black interval with a silence overlapping
    it, see COINCIDENCE_STRONG - with the next in length bounds finds the
    three real breaks, but also finds spans of ordinary programme that
    happen to sit the right distance apart: 217.77-462.99, and worse,
    1099.53-1516.59 - the gap between two real breaks, which naive pairing
    reads as a candidate in its own right because it is within MIN_BREAK and
    MAX_BREAK exactly as a break would be.

    The distinction is what happens *inside* the candidate.  A real break is
    a string of separate adverts, and the join between one advert and the
    next keeps tripping the same detectors that mark the break's own edges -
    just not quite hard enough to pass the "strong" bar itself.  A stretch of
    programme rarely does this more than once or twice, dialogue pauses
    aside.  Measured on Grimm, the interior score per second is 0.076-0.107
    for the three real breaks and 0.063 or below for every false candidate a
    naive pairing produces - a clean gap.  Checked afterwards against the
    corpus: BBC One and a second no-advertising recording (BBC Three) both
    stay silent, and the other four corpus recordings cannot be reached by
    this at all, since shape or logo already proposes brackets on every one
    of them before this is ever invoked.

    This must never be allowed to compete with shape or logo.  It is invoked
    only when neither of them proposes anything at all - see detect() -
    specifically so it can never distort a recording either technique
    already handles correctly.  Brackets are returned at full support, the
    same as shape: there is no multi-level agreement to score here the way
    logo_brackets() has, so a candidate that has already cleared the density
    gate is not weighed against anything weaker.
    """
    strong = sorted(t for t, s in events if s >= COINCIDENCE_STRONG)
    out = []
    for i, lo in enumerate(strong):
        for hi in strong[i + 1:]:
            length = hi - lo
            if length > MAX_BREAK:
                break  # strong is sorted, so nothing further is shorter
            if length < MIN_BREAK:
                continue
            interior = sum(s for t, s in events if lo < t < hi)
            if interior / length >= COINCIDENCE_DENSITY:
                out.append((lo, hi, len(LOGO_LEVELS)))
    return out


# ---------------------------------------------------------------------------
# Technique four: sample aspect ratio (always tried, not a fallback)
# ---------------------------------------------------------------------------

def _sar_at(video, t):
    """The SAR of a one-second clip extracted fresh at `t`, or None.

    Isolation is load-bearing and must not be optimised away.  Probing the
    source with `ffprobe -read_intervals` gives a *false negative* across a
    real break boundary - a clean, constant reading where the ratio actually
    changes; see CLAUDE.md, "Fixed: a fourth technique".  The value only
    differs once the moment is extracted into its own small file, with no
    seeking involved in the probe itself.  Two processes a sample is the
    price of a reading that can be trusted.

    `N/A` and zero-valued ratios are ffprobe saying it does not know.  They
    are passed through rather than filtered, deliberately.

    Filtering them was tried and reverted.  It looked obviously right - a
    reading that means nothing should not become a SAR *state* - and it did
    remove three spurious brackets sitting in plain programme (itv1
    2390-2470, skymix2 1380-1460, tptv-2 1610-1690, the last of which was a
    scored false positive).  But measured across the corpus it also erodes
    real ones: it deleted legend's 1340-1460 entirely, which sits inside a
    genuine break at 1259-1556, and moved tptv's first bracket from 970 to
    980 against a truth of 972.24, taking that recording from 7.88s to
    11.23s mean.

    The reason appears to be that `N/A` is not noise.  A one-second clip
    spanning a stream discontinuity cannot report a ratio - and
    discontinuities happen at junctions, which is exactly where breaks
    begin and end.  So these readings mark real edges as well as scattering
    through programme, and suppressing them costs signal.  Whether that can
    be exploited deliberately is an open question; suppressing it blindly is
    not the answer.
    """
    clip_fd, clip_path = tempfile.mkstemp(prefix="addetect-sar-", suffix=".ts")
    os.close(clip_fd)
    try:
        run_quick(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
             "-ss", str(t), "-i", video, "-t", "1",
             "-c", "copy", clip_path],
            capture_output=True)
        sar = run_quick(
            ["ffprobe", "-hide_banner", "-loglevel", "error",
             "-select_streams", "v:0",
             "-show_entries", "stream=sample_aspect_ratio",
             "-of", "default=noprint_wrappers=1:nokey=1", clip_path],
            capture_output=True, text=True).stdout.strip()
    finally:
        if os.path.isfile(clip_path):
            os.unlink(clip_path)
    if not sar:
        return None
    # A clip this short can carry the same value twice, from a
    # program-and-stream listing quirk seen elsewhere in this file's ffprobe
    # output - take the first, they never disagree.
    return sar.splitlines()[0].strip()


def sar_track(video, duration, interval=10.0, coarse=60.0, progress_cb=None,
              cancel_cb=None):
    """Sample aspect ratio, sampled at intervals rather than every frame.

    The first version of this read every decoded frame via one linear
    ffprobe pass - measured at 20 minutes on a real 3-hour HD recording,
    which is a full decode of the same file stacked on top of
    video_signals(), already a full decode in its own right.  Frame-level
    ffprobe output requires the same decode work that pass does; there is no
    cheaper way to read it per
    frame.

    But per-frame precision was never needed.  Every real break in the
    corpus runs well over a minute, so a transition sampled every ten
    seconds is still caught with several samples to spare, and the
    resulting edge - off by at most one sampling interval - gets refined
    against real black/silence/scene evidence exactly like every other
    technique's raw bracket, the same way a corner or shape bracket's own
    six-to-twelve-second overshoot already gets corrected. Sampling this
    sparsely turns an unavoidable full decode into a few hundred near-instant
    stream-copy extractions instead.

    Each sample extracts a one-second, stream-copied (not re-encoded) clip
    with ffmpeg's own `-ss` seeking - copying packets costs nothing like
    decoding them - and reads that tiny clip's own declared SAR fresh, the
    same isolated-extraction method that first confirmed this mechanism was
    real and is proven reliable, unlike seeking within an already-open
    probe (see the false negative recorded in CLAUDE.md under "Fixed: a
    fourth technique").

    The schedule is two-phase, because a uniform 10s sweep spends nearly all
    of its effort confirming that nothing changed.  Measured on itv1-3: 1038
    samples, 2076 process spawns, 154s - 21% of that recording's entire
    runtime - to establish that the ratio is 1:1 from beginning to end.  A
    coarse sweep followed by refinement only where the reading differs costs
    about a sixth of that on a recording whose ratio never changes, and the
    brackets are identical, because bracket-forming only ever looks at the
    spacing of non-dominant samples and every one of those ends up inside a
    refined span.
    """
    if duration <= 0:
        return []

    samples = {}
    last_report = 0.0
    if progress_cb is not None:
        progress_cb(0.0, "sample aspect ratio")
    else:
        print(f"    sample aspect ratio:  0.0% (0:00 / {_fmt_hms(duration)})",
              file=sys.stderr)

    # Pass one: a uniform sweep at `coarse`.  Nothing shorter than
    # MIN_BREAK can produce a bracket, so a sweep at 60s cannot miss a
    # region that would have become one - every such region is at least
    # 75s long and so contains at least one coarse sample.
    t = 0.0
    while t < duration:
        # Checked per sample rather than per pass: this loop is thousands of
        # short subprocess pairs and can run for a minute or more, so a
        # cancel checked only between passes would feel unresponsive.
        if cancel_cb is not None and cancel_cb():
            raise ChalklineCancelled("Advert detection cancelled.")
        s = _sar_at(video, t)
        if s:
            samples[round(t, 3)] = s
        if t - last_report >= 15.0:
            # The sweep is the first half of the bar; refining is the
            # second, and on a recording whose shape changes it can take
            # longer than the sweep (45 s against 17 s on a LEGEND
            # recording) - reported as 100% of the sweep, it sat at 99%
            # with nothing moving (reported 2026-10-15).
            pct = min(50.0, 50.0 * t / duration)
            if progress_cb is not None:
                progress_cb(pct, "sample aspect ratio")
            else:
                print(f"    sample aspect ratio: {pct:4.1f}% "
                      f"({_fmt_hms(t)} / {_fmt_hms(duration)})",
                      file=sys.stderr)
            last_report = t
        t += coarse

    # Pass two: refine to `interval` only around readings that differ from
    # the dominant one.  The bracket-forming code only ever looks at the
    # spacing of *non-dominant* samples - dominant ones are simply the gaps
    # between them - so sampling coarsely across unchanging stretches costs
    # nothing in accuracy while costing a great deal less in time.
    #
    # The margin is TWO coarse steps either side, not one.  One is not
    # enough, and Talking Pictures TV proved it: a non-dominant region's
    # readings flicker back to the dominant value now and then - which is
    # why sar_brackets() bridges with merge_gap at all - and a coarse sample
    # landing on a flicker reads as dominant, so the region looks shorter
    # than it is.  On tptv the coarse samples at 2520 and 2640 both landed
    # that way, leaving only the one at 2580 flagged; refinement then ran
    # 2520-2630 and bracketed (2530, 2630) where the uniform sweep gives
    # (2510, 2650).  Two steps recovers it, and three changes nothing
    # further, so this is a plateau rather than a fitted value.
    if samples:
        counts = {}
        for s in samples.values():
            counts[s] = counts.get(s, 0) + 1
        dominant = max(counts, key=counts.get)
        spans = []
        for at in sorted(t for t, s in samples.items() if s != dominant):
            lo, hi = at - 2.0 * coarse, at + 2.0 * coarse
            if spans and lo <= spans[-1][1]:
                spans[-1] = (spans[-1][0], max(spans[-1][1], hi))
            else:
                spans.append((lo, hi))
        if spans and progress_cb is None:
            print(f"    sample aspect ratio: refining {len(spans)} "
                  f"span(s) at {interval:.0f}s", file=sys.stderr)
        todo = sum(max(0.0, min(hi, duration) - max(0.0, lo)) / interval
                   for lo, hi in spans) or 1.0
        done = 0
        if progress_cb is not None:
            progress_cb(50.0, "sample aspect ratio")
        for lo, hi in spans:
            u = max(0.0, lo)
            stop = min(hi, duration)
            while u < stop:
                if cancel_cb is not None and cancel_cb():
                    raise ChalklineCancelled("Advert detection cancelled.")
                key = round(u, 3)
                if key not in samples:
                    s = _sar_at(video, u)
                    if s:
                        samples[key] = s
                u += interval
                done += 1
                if progress_cb is not None and done % 5 == 0:
                    progress_cb(50.0 + 50.0 * min(1.0, done / todo),
                                "sample aspect ratio")

    if progress_cb is not None:
        progress_cb(100.0, "sample aspect ratio")
    else:
        print(f"    sample aspect ratio: 100.0% ({_fmt_hms(duration)} / "
              f"{_fmt_hms(duration)}, {len(samples)} samples)",
              file=sys.stderr)
    return sorted(samples.items())


def sar_brackets(track, merge_gap=20.0):
    """Propose brackets from a stretch at a non-dominant SAR.

    Found on Talking Pictures TV, whose advert material is mastered at a
    different sample aspect ratio from its programme - 24:17 (4:3) against
    32:17 (16:9) - on an unchanging pixel grid throughout.  Nothing in the
    decoded picture itself differs: no letterbox or pillarbox bar appears in
    either state, confirmed both by eye and by extracting the actual pixels
    and reading their size.  shape_track() cannot see this by construction,
    since video_signals() decodes at a fixed size that discards source SAR
    before shape_track() ever runs - this is a real blind spot in that
    technique, not a tuning gap.

    Scored on the one recording this exists for: found 3/3, false 0, 6/6
    edges within 5s, mean 1.10s in isolation - against the corner search's
    18.55s on the same file.  `merge_gap` defaults to 20s rather than
    runs_of()'s usual 8s, because sar_track() samples every 10s rather
    than every frame - at the default gap, every consecutive sample of the
    same run would look like its own isolated one-sample span, since the
    ordinary spacing between samples already exceeds it.  This still holds
    now that sar_track() sweeps coarsely and refines: every non-dominant
    sample falls inside a refined span, so the ones this function actually
    looks at are always 10s apart.  20s comfortably
    bridges consecutive same-state samples while staying far short of any
    real break's length, so it cannot bridge across a genuine gap between
    two separate breaks.

    Gated on shape, and on nothing else.  It is *not* gated the way
    coincidence_brackets() is: gating behind "brackets is empty" would never
    reach Talking Pictures TV's own failure, since the corner search
    proposes fifteen brackets there - just badly wrong ones.  The case this
    exists for is a recording where the existing techniques propose
    brackets, only the wrong ones.

    But it is a fallback for *shape* specifically, because shape's blindness
    to it is the whole reason it exists (see above).  When shape proposes
    brackets it is not blind, both techniques are reading the same 4:3/16:9
    switch, and this one adds nothing: measured on itv1, legend, more4,
    rewindtv and skymix, each of which proposes shape brackets, proposes
    exactly one SAR bracket, and scores identically with that bracket
    removed.  All three TPTV recordings propose no shape brackets at all.

    That gate matters because this is the only technique with a decode pass
    of its own - 154s on itv1-3, 21% of that recording's runtime - earning
    its keep on three recordings out of eighteen.

    Single-recording validation only.  Not yet checked against the rest of
    the corpus - see CLAUDE.md, "Measured: SAR change..." - and BBC One is
    the load-bearing test, as it always is for a new technique: a
    recording with no advertising had better show no transitions worth
    pairing.
    """
    if not track:
        return []
    times = np.array([t for t, _s in track])
    sars = [s for _t, s in track]

    # Vote by the time each sample represents, not by sample count.
    # sar_track() no longer samples uniformly - it sweeps coarsely and
    # refines only where the ratio changes - so a plain count would weight
    # the refined stretches several times over and could hand "dominant" to
    # the advert material on a recording with enough of it, inverting the
    # test and bracketing the programme instead.  Each sample stands for the
    # span up to the next one, which makes the vote independent of the
    # schedule; on a uniform track every weight is equal and this is exactly
    # the old count.
    gaps = np.diff(times)
    weights = np.append(gaps, gaps[-1] if len(gaps) else 1.0)
    counts = {}
    for s, w in zip(sars, weights):
        counts[s] = counts.get(s, 0.0) + float(w)
    dominant = max(counts, key=counts.get)
    flag = np.array([s != dominant for s in sars], dtype=bool)
    return runs_of(flag, times, merge_gap=merge_gap)


# ---------------------------------------------------------------------------
# Technique five: programme anchors (always tried, not a fallback)
# ---------------------------------------------------------------------------

def programme_anchors(widths, heights, times, dominant, tol=6):
    """Confident programme runs - the inverse of shape_regions()'s own
    "bigger than dominant" test, using the exact same tolerance.

    Comskip's own strategy for its aspect-ratio signal, reverse-engineered
    from its logs on itv1-3 and adapted here to this file's shape signal -
    see CLAUDE.md, "Comskip comparison".  A long, settled run where the
    picture matches the programme's own dominant shape is confident
    evidence that the whole run is programme, not that any particular
    moment inside it is - the same distinction shape_regions() draws when
    it looks for growth beyond the dominant shape rather than any
    departure from it.
    """
    dom_w, dom_h = dominant
    bigger = (widths > dom_w + tol) | (heights > dom_h + tol)
    return runs_of(~bigger, times)


def anchor_gaps(anchors):
    """Every gap between two consecutive programme anchors is one whole
    break candidate, however fragmented the evidence inside it would
    otherwise look to the other techniques.

    This is what lets a break survive being internally heterogeneous.
    `build_breaks()` still refines each gap's edges against real
    black/silence/scene evidence and still competes it against whatever
    shape, logo, mask and SAR propose directly for the same span - this
    only changes what gets offered into that competition, not how the
    competition itself is judged.

    Validated standalone against all four ITV1 films in the corpus before
    being wired into `detect()` at all:

        itv1     found 6/6, false 0, mean  1.84s (was 5/6, false 2, 33.19s)
        itv1-2   found 5/5, false 0, mean  1.33s (was 5/5, false 0,  8.91s)
        itv1-3   found 5/5, false 0, mean  1.62s (was 4/5, false 3, 28.65s)
        itv1-4   found 5/5, false 0, mean  1.20s (was 5/5, false 0, 12.69s)

    That validation was not enough on its own.  Wired in as a plain peer
    bracket source with full support, itv1-2/3/4 came back **completely
    unchanged** from the figures above the "was" - the anchor brackets were
    computed correctly and simply lost `build_breaks()`'s evidence
    competition every time they overlapped a shape bracket for the same
    span, because a narrow, wrong shape fragment's own edges often coincide
    with locally stronger black/silence/scene evidence than a wide, correct
    anchor's edges do.  Confirmed directly with a bracket trace on itv1-3:
    the anchor's refined edges were the accurate ones in both problem
    windows and lost anyway, 3.10 evidence against a wrong fragment's 3.50,
    2.60 against 3.00.

    The actual fix lives in `detect()`, not here: any shape bracket an
    anchor overlaps is suppressed before the competing pool is built,
    since it is derived from the same shape_track() measurement and is a
    fragment of the same signal the anchor already resolved completely,
    not independent evidence.  With that in place, real, in-pipeline
    results:

        itv1-2   found 5/5, false 0, mean 1.33s  (matches standalone)
        itv1-3   found 5/5, false 0, mean 1.62s  (matches standalone)
        itv1-4   found 5/5, false 0, mean 8.44s  (improved from 12.69s,
                                                   short of standalone's
                                                   1.20s at first - one
                                                   edge still unresolved)

    That itv1-4 gap was chased down, not left open.  `corner None` in the
    verbose log meant this file leans entirely on a remembered mask (ITV1's
    own 5px persistent one) via the gap-filling path, and the shape-vs-
    anchor suppression above never touches mask brackets at all.  A trace
    on the specific window showed the same mechanism again, one technique
    over: the mask's bracket was truncated 72s short of the true end by a
    brief false "logo present" reading - an unrelated advert's own logo
    happened to sit in the same screen position ITV1's mask tracks - and
    the truncated, wrong bracket (evidence 2.00) still beat the anchor's
    accurate, complete one (evidence 1.60).  Suppressing mask brackets an
    anchor overlaps too, the same principle applied to a second technique,
    closed it exactly: itv1-4 now reaches `found 5/5, false 0, 10/10 edges
    within 5s, mean 1.20s`, matching the standalone figure precisely.
    Confirmed harmless on the other two mask-using channels (5USA, U&Dave)
    with a full corpus batch - neither forms any anchors at all, so neither
    could have been touched by this regardless.

    Confirmed harmless everywhere shape currently contributes nothing at
    all (5USA, Channel 4, U&Dave, Talking Pictures TV: zero anchor
    brackets) and byte-identical everywhere shape already worked well
    alone (ITV4 1.11s, Legend 0.51s, Sky Mix 0.39s - unchanged to two
    decimal places, the safety check that mattered most since this is
    exactly where shape and anchor overlap). BBC One - the load-bearing
    test, as always - forms one giant anchor spanning the entire recording
    and proposes nothing.  See CLAUDE.md, "Fixed: a fifth technique -
    programme anchors", for the full story including both mistakes.
    """
    gaps = []
    for i in range(len(anchors) - 1):
        lo, hi = anchors[i][1], anchors[i + 1][0]
        if hi > lo:
            gaps.append((lo, hi))
    return gaps


# ---------------------------------------------------------------------------
# Detection
# ---------------------------------------------------------------------------

def detect(video, verbose=False, keep=None, learn=None,
           store_path=LOGO_STORE, channel_override=None,
           progress_cb=None, cancel_cb=None, polarity_ab=False):
    """Find the advert breaks in one recording.

    Returns (breaks, info), where breaks is a list of (start, end) in
    seconds - the same REMOVE regions save_vprj_from_cuts() and write_edl()
    both expect.

    `polarity_ab` additionally derives the breaks the MASK_POLARITY_GATE
    setting would have produced had it been the other way, from the same
    decode, and returns them as info["polarity_alt"].  The reported breaks
    are unaffected: the live arm is whatever MASK_POLARITY_GATE says, so a
    measurement run and an ordinary run agree on the answer.  See
    MASK_POLARITY_GATE.

    `progress_cb(percent, label)` and `cancel_cb()` are for the GUI: the
    three passes report against their own labels, and cancelling raises
    ChalklineCancelled from wherever it is caught.  Both default to None,
    which prints to stderr and never cancels, exactly as the command line
    has always behaved.
    """
    duration, fps = probe(video)
    source_duration = duration
    # An explicit channel overrides what the recording says about itself.
    #
    # The two PVRs preserve opposite halves of the DVB identity and never
    # both - see channel_key() - so the same channel keys as its name from
    # one and as "sid:NNNNN" from the other.  Nothing in either file can
    # bridge that, and this was measured across the whole corpus rather than
    # assumed: every SDT-named recording carries program number 1, and every
    # sid-keyed one carries no service name at all.  The two key spaces do
    # not overlap anywhere.
    #
    # A household running one PVR never notices.  One running two has each
    # channel silently split into two identities in the logo store, so a mask
    # learned from one recording of a channel cannot be found by another
    # recording of the same channel - which is why neither U&Dave recording
    # could see a mask, and why Sky Mix's 69px mask was never once tried
    # against the DS9 recording it was supposed to help.
    #
    # This is the escape hatch.  It takes a name rather than guessing at an
    # alias table, because the mapping is not derivable from anything in the
    # files and inventing one would be inventing data.
    channel = channel_override or channel_key(video)
    if verbose:
        origin = " (given)" if channel_override else ""
        print(f"  {os.path.basename(video)}: {duration:.1f}s at {fps:.3f}fps"
              f"  channel {channel or 'unknown'}{origin}", file=sys.stderr)

    info = {}
    # A channel the user's corrections say carries no adverts (see
    # NO_ADVERTS_AFTER): only its start and end padding is looked for.
    # Not while learning - that pass measures the recording.
    adfree, adfree_clean = (no_adverts(channel, store_path)
                            if learn is None else (False, 0))
    if adfree and verbose:
        print(f"  {channel}: no adverts in {adfree_clean} corrected "
              f"recordings in a row - only the start and end are looked "
              f"for", file=sys.stderr)
    epg_logo = None      # (present, times) of a persistent mask - EPG tail
    leaps = []           # the recording's clock leaps, if it has any
    # Audio first and on its own - it must not share an ffmpeg run with the
    # video work, see audio_signals().
    silences = audio_signals(video, duration, verbose,
                             progress_cb=progress_cb, cancel_cb=cancel_cb)

    workdir = keep or tempfile.mkdtemp(prefix="addetect-")
    if keep:
        # tempfile.mkdtemp() always creates its own directory, but a --keep
        # path is the caller's to have prepared - and hadn't been. ffmpeg
        # then fails to open frames.raw with no explanation beyond "No such
        # file or directory", which reads like a decode fault rather than a
        # missing folder.
        os.makedirs(workdir, exist_ok=True)
    try:
        blacks, scenes, frames, cards = video_signals(
            video, duration, workdir, verbose,
            progress_cb=progress_cb, cancel_cb=cancel_cb, want_cards=True)
        if verbose:
            print(f"  black {len(blacks)}  silence {len(silences)}  "
                  f"scene {len(scenes)}", file=sys.stderr)
        # Edge-card frames (item 1u), gathered but not yet used: stage 1
        # only proves they cost nothing and change nothing.  Stage 2 learns a
        # channel's card from a corrected project; stage 3 detects with it.
        info["card_frames"] = 0 if cards is None else int(cards.shape[0])
        if verbose:
            print(f"  edge-card frames: {info['card_frames']}",
                  file=sys.stderr)

        events = coincidences(blacks, silences, scenes)

        if frames is None:
            return [], {"reason": "no analysis frames"}
        n = frames.shape[0]
        times = np.arange(n) / FPS
        # How much of the recording the decode actually produced frames for.
        # A short decode is silent otherwise: every later measurement simply
        # sees a shorter recording and reports weak contrast rather than a
        # truncated one, which is indistinguishable from a channel with a
        # faint logo.  A user reported learning finishing in 30 seconds on a
        # three-hour recording that takes 6m45s here; without this figure
        # there is no way to tell a fast machine from a decode that stopped
        # early.
        info["analysis_frames"] = int(n)
        info["analysis_expected"] = int(round(duration * FPS)) if duration else 0
        # A recording whose clock leaps reports the leap as length; without
        # this, a whole decode of one read as "7% - THE DECODE STOPPED
        # EARLY" (2026-10-21).  Only looked for when the numbers disagree.
        if duration and duration - n / FPS > CLOCK_LEAP_MIN:
            leaps = clock_leaps(video)
            leaped = sum(a for _ap, _sp, a in leaps)
            if leaped:
                # And measure the recording by its pictures from here on:
                # every "share of the recording" figure divided by the
                # leaped length, so the ITV2 mask that reads the logo in 99%
                # of the programme read it in "5.8% of this recording" and
                # was discarded as unfit (2026-10-21).  The length reported
                # back stays the recording's own (source_duration), which is
                # the clock the project it is written into uses.
                duration = duration - leaped
                info["analysis_expected"] = int(round(duration * FPS))
                if verbose:
                    print(f"  clock leaps {leaped:.1f}s - measuring the "
                          f"recording as {duration:.1f}s of pictures",
                          file=sys.stderr)

        widths, heights = shape_track(frames)
        shape_br, dominant = shape_regions(widths, heights, times)

        # SAR runs only when shape proposed nothing, because it exists to
        # cover shape's blind spot and nothing else.  See sar_brackets():
        # video_signals() decodes at a fixed size that discards source
        # SAR, so shape cannot see an aspect change that leaves no letterbox
        # or pillarbox in the picture.  When shape *does* see a change,
        # both techniques are reading the same 4:3/16:9 switch and SAR adds
        # nothing - measured on itv1, legend, more4, rewindtv and skymix,
        # every one of which proposes shape brackets, proposes exactly one
        # SAR bracket, and scores identically with that bracket removed.
        #
        # This is its own pass, and the only technique that has one: 154s on
        # itv1-3, 21% of that recording's entire runtime, for a technique
        # that earns its keep on three recordings out of eighteen.  Gating
        # it here skips it on nine, including all three HD ITV1 films.
        #
        # The gate must be on *shape*, not on whether any breaks were built.
        # sar_brackets() rejects the latter for good reason: Talking
        # Pictures TV is the recording this technique exists for, and its
        # corner search proposes fifteen brackets - wrong ones - so a
        # break-based gate would never open where it is needed most.  All
        # three TPTV recordings propose no shape brackets at all, which is
        # exactly why they are the ones that need this.
        sar_br = []
        if shape_br:
            if verbose:
                print(f"  sar skipped: shape proposed {len(shape_br)} "
                      f"brackets", file=sys.stderr)
        else:
            sar_br = sar_brackets(sar_track(video, duration,
                                            progress_cb=progress_cb,
                                            cancel_cb=cancel_cb))
            if verbose:
                print(f"  sar {len(sar_br)} candidate brackets",
                      file=sys.stderr)

        # Everything from here is analysis of what the passes gathered -
        # usually a few seconds, but on a long recording it ran on at 99%
        # with nothing moving.  Its own stage, so the window says so.
        if progress_cb is not None:
            progress_cb(0.0, "working out the breaks")

        # Reuses the same widths/heights/dominant shape_regions() already
        # computed - no extra decode work, just a different question asked
        # of the same measurement.  See anchor_gaps().
        anchor_br = []
        if dominant is not None:
            anchors = programme_anchors(widths, heights, times, dominant)
            anchor_br = anchor_gaps(anchors)
        if verbose:
            print(f"  programme anchors: {len(anchor_br)} candidate "
                  f"brackets", file=sys.stderr)

        corners = logo_track(frames, times, verbose=verbose)
        mask_br = None
        # The other arm of the polarity A/B - the brackets the gate would
        # have produced had it been set the other way.  Stays None outside
        # --polarity-ab, so nothing about an ordinary run touches it.
        mask_br_alt = None

        # Learn or apply a remembered logo mask.  This never changes which
        # breaks are reported - the obvious way of using it, pairing each
        # mark with an earlier black-and-silence event, invents breaks on
        # programme content, so the marks are reported and left for the
        # caller to judge.
        box = picture_box(widths, heights)
        marks = []
        ring_dropped = []
        if learn is not None:
            # An edge card (item 1u), learned from the same corrected cuts.
            # Independent of the logo: Film4 has no logo and a card, and the
            # caller files the card whatever happens to the mask.
            if cards is not None:
                card_report = []
                card = learn_edge_card(cards, times, learn["cuts"],
                                       card_report)
                info["card_report"] = card_report
                if card is not None:
                    info["card_learned"] = card
                    # Filed here, as the logo is, so learning from the
                    # command line (--learn-logo) keeps it too.
                    if channel:
                        cpath = card_store_path(store_path)
                        cstore = load_cards(cpath)
                        held = add_card(cards_get(cstore, channel), card,
                                        project=os.path.basename(video))
                        cards_set(cstore, channel, held)
                        save_cards(cstore, cpath)
                        info["cards_held"] = len(held)
                if verbose:
                    for line in card_report:
                        print(f"  {line}", file=sys.stderr)
                # Programme markers (item 1z), from the same frames and cuts.
                learned = learn_programme_markers(cards, times, learn["cuts"])
                if learned is not None and channel:
                    mpath = marker_store_path(store_path)
                    mstore = load_markers(mpath)
                    held = add_marker_project(markers_get(mstore, channel),
                                              learned,
                                              os.path.basename(video))
                    markers_set(mstore, channel, held)
                    save_markers(mstore, mpath)
                    info["markers_learned"] = sum(
                        len(v) for v in learned["places"].values())
                    info["marker_projects"] = len(held)
            # A project whose only cuts are the padding teaches the edge
            # card and the markers above, never a logo: with no break,
            # the logo's absence is measured at two junctions only, which
            # is not enough to learn one from - see check_learnable().
            if not learn.get("markers_only"):
                # Built here rather than by the caller: only now is the real
                # frame count known, and deriving it from duration x FPS is off
                # by one often enough to matter.
                programme = np.ones(n, dtype=bool)
                for a, b in learn["cuts"]:
                    programme &= ~((times >= a) & (times < b))
                breaks_mask = np.zeros(n, dtype=bool)
                for a, b in learn["breaks"]:
                    breaks_mask |= (times >= a) & (times < b)
                if not breaks_mask.any():
                    breaks_mask = junction_mask(programme, times)
                # Score the masks this channel already has against the project
                # first, while the frames are still here.  Each was learned from
                # a DIFFERENT recording, so this is a fair test of it - unlike
                # the candidate about to be learned below, which is fitted to
                # this one.  See item 1p and pick_active().
                if channel:
                    stored = store_get(load_store(store_path), channel)
                    if stored:
                        info["mask_trials"] = trial_masks(
                            frames, box, times, mask_history(stored),
                            learn["cuts"], duration)

                report = []
                entry = learn_mask(frames, times, learn["starts"], programme,
                                   breaks_mask, box, report)
                info["learn_report"] = report
                if entry and channel:
                    store = load_store(store_path)
                    # Added to the channel's history rather than replacing what
                    # is there: a mask learned from THIS recording is fitted to
                    # it, so it only becomes the active mask once it has done
                    # well on a later project, or when the channel has nothing
                    # else (see MASK_HISTORY_MAX and mask_tier()).
                    merged = add_mask(store_get(store, channel) or {}, entry)
                    store_set(store, channel, merged)
                    save_store(store, store_path)
                    info["learned"] = entry["count"]
                    info["learned_kind"] = entry["kind"]
                    info["learned_contrast"] = entry["contrast"]
                    info["learned_active"] = same_mask(merged, entry)
                    info["learned_history"] = len(mask_history(merged))
                elif entry:
                    info["learned_but_unkeyed"] = entry["count"]
        elif channel:
            entry = store_get(load_store(store_path), channel)
            if entry:
                mask = mask_to_pixels(entry, box)
                tracks = mask_tracks(frames, mask)
                if tracks is not None:
                    track, ring = tracks
                    ungated = track > MASK_ON

                    # The faint-logo reading, where this channel's own
                    # corrected projects say it helps - see BRIGHT_MARGIN.
                    choice = None
                    blum = None
                    if entry.get("kind") == "persistent":
                        choice = brightness_choice(
                            entry, exclude_project=os.path.basename(video))
                    # Bright surround - see BRIGHT_SURROUND.  Persistent
                    # masks only, like the reading above.
                    if entry.get("kind") == "persistent":
                        lt = mask_lum_track(frames, mask, with_ring=True)
                        if lt is not None and lt[0] is not None:
                            sd, sring = lt
                            extra = (sd > BRIGHT_SURROUND_K) & \
                                (sring > BRIGHT_SURROUND) & ~ungated
                            if extra.any():
                                ungated = ungated | extra
                                info["bright_surround"] = int(extra.sum())
                                if verbose:
                                    print(f"    mask: logo read through a "
                                          f"bright surround on "
                                          f"{int(extra.sum())} frame(s)",
                                          file=sys.stderr)
                    if choice is not None:
                        blum = mask_lum_track(frames, mask)
                        if blum is not None:
                            k, gain = choice
                            before_n = int(ungated.sum())
                            ungated = ungated | (blum > k)
                            info["bright_k"] = k
                            if verbose:
                                print(f"    mask: faint logo - brightness "
                                      f"reading used (threshold {k}, "
                                      f"+{gain:.2f} on this channel's "
                                      f"projects): present "
                                      f"{before_n} -> {int(ungated.sum())} "
                                      f"frame(s)", file=sys.stderr)

                    # An advert's own wordmark over the logo - see
                    # MASK_RING_RATIO.  Persistent masks only: an
                    # intermittent logo's presence runs are short by nature.
                    if entry.get("kind") == "persistent":
                        ungated, ring_dropped = ring_gate(ungated, ring, times)
                        if ring_dropped:
                            info["mask_ring_dropped"] = len(ring_dropped)
                            if verbose:
                                print(f"    mask: ignored {len(ring_dropped)} "
                                      f"short present run(s) with a busy "
                                      f"surround: " + ", ".join(
                                          f"{a:.1f}-{b:.1f} ({r:.2f})"
                                          for a, b, r in ring_dropped),
                                      file=sys.stderr)

                    # A "logo present" reading taken while the picture is a
                    # different SHAPE from the rest of the recording is not
                    # the channel's logo.
                    #
                    # Talking Pictures shows 4:3 films and switches to 16:9
                    # for the breaks, and the DOG goes on the first frame of
                    # the break.  Adverts park their own artwork in the same
                    # corner, so the mask reads present for a few seconds at
                    # a time DURING the break - and each of those readings
                    # splits one break into two candidates.  Measured over
                    # run 23: the 240s break at 1610-1850 on tptv contained
                    # SEVEN such readings, and the three recordings between
                    # them produced fourteen false positives.
                    #
                    # Scoped to spans the shape techniques have ALREADY
                    # proposed as breaks, not to any frame off the dominant
                    # shape.  That keeps it to the case where two techniques
                    # disagree - sar says "the picture changed, this is a
                    # break", the mask says "logo present, it is not" - and
                    # settles it in favour of the one that cannot be fooled
                    # by an advert's own corner artwork.  It cannot invent a
                    # break on its own: with no shape change there is nothing
                    # to suppress.  Measured across the whole corpus, only
                    # the three TPTV recordings change at all.
                    if sar_br and entry.get("kind") == "persistent":
                        off_shape = np.zeros(len(times), dtype=bool)
                        for _lo, _hi in sar_br:
                            off_shape |= (times >= _lo) & (times <= _hi)
                        dropped = int((ungated & off_shape).sum())
                        if dropped:
                            ungated = merge_absence(ungated,
                                                    ungated & ~off_shape)
                            info["mask_offshape_dropped"] = dropped
                            if verbose:
                                print(f"    mask: ignored {dropped} present "
                                      f"frame(s) inside {len(sar_br)} span(s) "
                                      f"where the picture shape had changed",
                                      file=sys.stderr)

                    # The polarity gate, and the whole reason both arms can
                    # be had for one decode.  It is purely subtractive -
                    # `present &= lum > MASK_POLARITY_MIN` - and works on the
                    # same `frames` mask_track() has just read, so deriving
                    # the second arm costs one luminance pass and array
                    # arithmetic rather than another decode.  A corpus run is
                    # an hour of the user's machine; two runs would be two,
                    # and would additionally be comparing two passes that may
                    # have drifted in some other respect.
                    #
                    # This only ever removes presence, which for a persistent
                    # mask means MORE absence and so more and longer break
                    # candidates.  That is the direction that eats programme,
                    # not the safe one: a gate firing wrongly during real
                    # programme manufactures a break there.  What makes it
                    # worth measuring is the margin - 99.7% of programme
                    # frames brighter than their surround against 0.5% of the
                    # advert's, ~65 levels apart - not the direction.
                    gated = None
                    if MASK_POLARITY_GATE or polarity_ab:
                        lum = mask_lum_track(frames, mask)
                        if lum is not None:
                            gated = ungated & (lum > MASK_POLARITY_MIN)
                            info["mask_polarity_dropped"] = (
                                int(ungated.sum()) - int(gated.sum()))
                            if verbose:
                                print(f"    mask polarity: "
                                      f"{int(ungated.sum())} present -> "
                                      f"{int(gated.sum())} after requiring "
                                      f"brighter than surround",
                                      file=sys.stderr)

                    info["mask_pixels"] = entry["count"]
                    info["mask_kind"] = entry.get("kind")

                    def _mask_arm(present):
                        """Marks and brackets for one presence track.

                        A *persistent* logo is on through the programme and
                        off through the break, so the stretches where the
                        known mask is absent are the breaks themselves.  An
                        intermittent logo is absent for most of the
                        programme too, so its gaps mean nothing and only the
                        marks are reported.
                        """
                        arm_marks = runs_of(present, times, min_len=2.0,
                                            merge_gap=4.0)
                        arm_br = None
                        if entry.get("kind") == "persistent":
                            # Built down to MIN_BREAK_STRONG rather than
                            # MIN_BREAK: runs_of() is the first of the two
                            # length filters, so leaving it at MIN_BREAK
                            # would discard a short break before
                            # build_breaks() ever got the chance to judge
                            # its edges.
                            arm_br = runs_of(~present, times,
                                             min_len=MIN_BREAK_STRONG)
                        return arm_marks, arm_br

                    # The gate is applied to the live arm only when it is
                    # actually switched on.  In --polarity-ab the shipped
                    # behaviour stays the baseline and the gated reading is
                    # carried alongside it, so the A/B never changes what the
                    # detector would have reported.
                    live = gated if (MASK_POLARITY_GATE and gated is not None) \
                        else ungated
                    marks, mask_br = _mask_arm(live)

                    # Kept for the EPG tail, which checks the logo across the
                    # EPG's switch - see epg.logo_confirmed_switch().  The raw
                    # reading, before the ring and shape gates, as measured.
                    # With the faint-logo reading in use, through it as well:
                    # the edges lost LEGEND's logo at the switch on S02E18.
                    if entry.get("kind") == "persistent":
                        logo_now = track > MASK_ON
                        if info.get("bright_k") is not None and blum is not None:
                            logo_now = logo_now | (blum > info["bright_k"])
                        epg_logo = (logo_now, times.copy())

                    # Does this mask fit this recording at all?  See
                    # MASK_FIT_MIN.  Judged on the live arm and applied to
                    # both, so a polarity A/B never compares a used mask
                    # with a skipped one.
                    fit = (sum(b - a for a, b in marks) / duration
                           if duration else 0.0)
                    # Kept for settling - see FIT_DROP_RATIO.
                    info["mask_fit"] = round(fit, 3)
                    if fit < MASK_FIT_MIN:
                        info["mask_unfit"] = round(fit, 3)
                        if verbose:
                            print(f"    mask: reads the logo in only "
                                  f"{100 * fit:.1f}% of this recording - it "
                                  f"does not fit, so it is not used",
                                  file=sys.stderr)
                        marks, mask_br = [], None
                    else:
                        if mask_br is not None:
                            info["mask_brackets"] = len(mask_br)

                        if polarity_ab and gated is not None:
                            other = ungated if MASK_POLARITY_GATE else gated
                            alt_marks, mask_br_alt = _mask_arm(other)
                            info["polarity_alt_marks"] = len(alt_marks)

        del frames
    finally:
        if keep is None:
            raw = os.path.join(workdir, "frames.raw")
            if os.path.isfile(raw):
                os.unlink(raw)
            try:
                os.rmdir(workdir)
            except OSError:
                pass

    # Pick the corner whose brackets the recording actually supports.
    #
    # Cluster size cannot decide this - see logo_track().  What separates the
    # logo from picture detail is that breaking on it produces edges where
    # black frames and silence agree: on the Parks and Recreation recording
    # the top-left logo yielded one break worth 5.00 in edge evidence, while
    # the two larger clusters yielded no surviving break and no evidence at
    # all.
    #
    # Evidence alone is not quite enough, though, and 5star is why: BR, on
    # 31.5% of the time, beat TL on 71.4% because BR's brackets scored 1.00
    # against TL's 0.00.  BR was a QR code in the trailing infomercial, so
    # its "absence" was the programme and breaking on it cost the whole
    # show.  Candidates are therefore TIERED by whether they look like a
    # persistent logo at all (see LOGO_PERSISTENT_ON) before evidence
    # decides between them.  Evidence still decides WITHIN a tier, so
    # nothing about the Parks and Recreation reasoning is weakened - both of
    # its clusters would sit in the same tier and be separated by evidence
    # exactly as before.
    corner, strength, logo_br = None, None, []
    best = (-1, -1.0)

    # The mask gets shape suppression (see the mask branch above); the corner
    # search DELIBERATELY does not.  It was tried, measured over two corpus
    # runs, and reverted.
    #
    # The idea was sound and half of it works: a corner reading taken inside
    # a span the shape techniques already call a break cannot be trusted,
    # because an advert parks its own artwork in the same corner.  Applied to
    # the corner search it bought one false positive on tptv3 (7 -> 6, mean
    # 56.9s -> 17.3s) and cost 46 seconds of PROGRAMME on tptv: the second
    # advert's bracket started at 1626.2 against a true 1672.6, because that
    # recording's shape span begins 62.6 seconds before its break does.
    #
    # merge_absence() was written to stop exactly that, and it helped without
    # being enough - it pulled the proposed edges from 1572 back to 1631, but
    # the good 1672.5 candidate comes from a higher sustained() persistence
    # level applied AFTER this point, and clamping to the raw track cannot
    # reach it.  Run 29 scored identically to run 28.
    #
    # A false positive is recoverable and removed programme is not, so the
    # trade was refused.  Anyone reopening this needs to clamp against the
    # sustained() output per level rather than the raw presence track, and
    # should read runs 27-29 first: three corpus runs bought one clear
    # improvement, and it came from the mask, not from here.
    for name, size, on in corners:
        on_frac = float(on.mean())
        brackets = logo_brackets(on, times)
        evidence = 0.0
        for lo, hi, _support in brackets:
            _a, sa = refine_edge(lo, events, (lo, hi), "start")
            _b, sb = refine_edge(hi, events, (lo, hi), "end")
            if MIN_BREAK <= _b - _a <= MAX_BREAK:
                evidence += sa + sb
        tier = 1 if on_frac >= LOGO_PERSISTENT_ON else 0
        if verbose:
            print(f"    corner {name}: {len(brackets)} brackets, "
                  f"evidence {evidence:.2f}, on {100 * on_frac:.1f}% "
                  f"({'persistent' if tier else 'too intermittent to lead'})",
                  file=sys.stderr)
        if (tier, evidence) > best:
            corner, strength, logo_br = name, size, brackets
            best = (tier, evidence)

    # A remembered mask only fills spans the corner search left uncovered,
    # rather than competing with it everywhere it also has a bracket.
    #
    # An earlier version of this comment said the mask "replaces the corner
    # search rather than competing with it" - that stopped being true when
    # letting mask brackets compete was shipped (see "Ideas already killed by
    # measurement" in CLAUDE.md), and the comment was never corrected. Full
    # competition has a real fault: both are given identical full support
    # (see below), so where they overlap, build_breaks() decides purely on
    # whichever refined edge scores fractionally higher - and on 5USA's first
    # break the corner's edge was the better one and lost anyway, by ten
    # seconds.  Full replacement was tried before that and rejected too - it
    # regressed U&Dave, whose corner route is more accurate than its mask's
    # looser bracket.
    #
    # Restricting the mask to spans the corner has nothing to say about keeps
    # its genuine value intact.  On a Channel 4 recording the corner route
    # splits a single 343-second break into two either side of a
    # thirty-second hole, where the mask sees one absence - but the mask's
    # bracket there overlaps both of the corner's, so it is filtered out here
    # just as it already lost the competition before; this does not fix that
    # split, only stops the mask winning a tie it never earned.
    def _assemble(arm_mask_br, arm_verbose, arm_marks_track=None):
        """Everything downstream of the mask, for one presence arm.

        Split out so the polarity A/B can run it twice against one decode.
        Nothing in here touches `frames` - they have already been released -
        so a second call costs bracket arithmetic and edge refinement only,
        which is seconds against the hour a corpus run takes.

        `logo_br` is REBOUND below rather than mutated, and that is the whole
        reason this takes a local copy: the first arm used to extend the
        enclosing list, so the second arm would have started from brackets
        the first had already added to it.
        """
        logo_br_arm = list(logo_br)
        mask_short_ok_arm = []
        arm_trims = []

        # A CORNER bracket the remembered mask disagrees with is not a break.
        #
        # The corner search is a generic fallback: find something that stays
        # in a corner and call it the logo.  A remembered mask is the opposite
        # - it was learned from this channel, from this user's own corrected
        # edit.  Where the two disagree the mask is the better witness, and
        # measured over run 29 it is not close.
        #
        # On tptv the 57px mask's own gaps are EXACTLY the head padding and
        # the three real adverts, while the corner search (TR, 26px) invents
        # three breaks - and across all three the mask says the logo is
        # present for 67%, 71% and 85% of the span.  Checked over the whole
        # corpus: every confirmed false positive contradicts the mask, and
        # NOT ONE genuine advert does.  (Legend's false break was counted in
        # that check, but it is the mask's own bracket, not a corner one -
        # legend has no corner - so this rule never reached it.  The mask
        # rule below is what does.)
        #
        # Boundary brackets are exempt.  The one correct trim that contradicts
        # the mask is more4's head padding, where the channel logo genuinely
        # IS present through part of it - that is continuity before the
        # programme starts, not an advert.
        #
        # Done BEFORE the mask's own brackets are merged in below, so the two
        # rules each see only their own brackets and keep their own
        # thresholds - the mask's are tested separately, further down.
        #
        # This can only ever REMOVE a break: with no mask, or a mask that
        # agrees, nothing changes.
        if arm_marks_track and logo_br_arm:
            logo_br_arm, dropped_br = mask_disagreements(
                logo_br_arm, arm_marks_track, duration, MASK_AGREE_ON)
            if arm_verbose:
                for lo, hi, frac in dropped_br:
                    print(f"    dropped {lo:8.2f} - {hi:8.2f}: the "
                          f"remembered mask says the logo is present for "
                          f"{100 * frac:.0f}% of it", file=sys.stderr)
            logo_br_arm, arm_trims = mask_trims(
                logo_br_arm, arm_marks_track, duration)
            if arm_verbose:
                for lo, hi, nlo, nhi in arm_trims:
                    print(f"    trimmed {lo:8.2f} - {hi:8.2f} to "
                          f"{nlo:8.2f} - {nhi:8.2f} as well: the remembered "
                          f"mask has the logo back for the rest",
                          file=sys.stderr)

        if arm_mask_br is not None:
            uncovered = [
                (lo, hi) for lo, hi in arm_mask_br
                if not any(min(hi, d) - max(lo, c) > 0
                           for c, d, _s in logo_br_arm)
            ]
            # ...and a mask bracket that spans a GAP between corner
            # brackets goes in too, as a candidate beside them for
            # build_breaks() to judge.  The corner search can be split by an
            # advert's own artwork where the remembered mask is not (its
            # ring gate drops that artwork): on a Great! Action episode the
            # corner had 2648-2796 and 2865-2947, the mask the whole
            # 2646-2947; the mask's was discarded as "covered", the first
            # fragment then failed the edge check, and 217 s of a break was
            # kept as programme (2026-10-17).
            for lo, hi in arm_mask_br:
                if (lo, hi) in uncovered:
                    continue
                inside = sorted((c, d) for c, d, _s in logo_br_arm
                                if min(hi, d) - max(lo, c) > 0)
                reach = None
                gap = False
                for c, d in inside:
                    if reach is not None and c - reach > MASK_BRIDGE_GAP:
                        gap = True
                    reach = d if reach is None else max(reach, d)
                if gap:
                    uncovered.append((lo, hi))
            # An anchor covering this span is a more complete reading than a
            # mask fragment, the same principle as the shape suppression
            # below - not because the mask shares any measurement with the
            # anchor the way shape does, but because a fragment is a
            # fragment regardless of which technique produced it.  Confirmed
            # directly on itv1-4: an unrelated advert's own logo, positioned
            # within ITV1's tracked mask footprint, gave a brief false "logo
            # present" reading that truncated the mask's bracket 72 seconds
            # short of the true end (support 4, evidence 2.00, refined to
            # (2465.14, 2687.65)) - and it then outranked the anchor's
            # accurate, complete span (evidence 1.60, refined to (2465.14,
            # 2760.06), within a few seconds of truth) purely because its
            # wrong edge happened to coincide with stronger local evidence.
            # See CLAUDE.md for the full trace.
            uncovered = [
                (lo, hi) for lo, hi in uncovered
                if not any(min(hi, d) - max(lo, c) > 0 for c, d in anchor_br)
            ]
            # A mask bracket its own marks call mostly present is the
            # detector losing a logo that is really there - see
            # MASK_SELF_AGREE_ON.  Legend's only false break and two of
            # tptv's were exactly this.
            #
            # This was once ruled circular: the marks are smoothed and the
            # brackets are not, so a bracket could overlap its own marks at
            # the edges and be dropped by its own evidence, and a synthetic
            # caught one vanishing.  At real bracket lengths (MIN_BREAK_STRONG
            # and up) a clean break reads 0% and a break full of advert
            # artwork about 10%, and over run 30 no genuine advert read above
            # 29% - so the threshold here sits well clear of that effect.
            # Run after the corner and anchor filters, so it only judges
            # brackets that would otherwise have been added.
            #
            # First, the mask's own brackets are trimmed by its own marks,
            # exactly as the corner's are above.  A bracket is built from
            # absence that recurs every 8 s, so a faint logo flickering out
            # over bright programme can open it minutes early while the
            # marks still hold the logo: on a Burn Notice episode (Great!
            # Action) 2456.5-2867 against marks to 2593.5 and a break that
            # began at 2595.  Untrimmed it either cut 139 s of programme or,
            # once the ring-gate runs counted against it, was dropped and the
            # whole break left in (2026-10-28).
            if arm_marks_track and uncovered:
                uncovered, own_trims = mask_trims(
                    uncovered, arm_marks_track, duration)
                arm_trims = arm_trims + own_trims
                if arm_verbose:
                    for lo, hi, nlo, nhi in own_trims:
                        print(f"    trimmed {lo:8.2f} - {hi:8.2f} to "
                              f"{nlo:8.2f} - {nhi:8.2f} as well: its own "
                              f"marks have the logo there for the rest",
                              file=sys.stderr)
            # The runs the ring gate set aside count as present HERE.  The
            # gate exists so an advert's own artwork cannot split a real
            # break - not to make a break out of programme.  On a LEGEND
            # Dukes of Hazzard episode it set aside 3480-3500 (the logo over
            # a sunlit, busy scene), which left 3456-3507 reading 37%
            # present, under the threshold, and 36 s of programme were cut;
            # with the run counted it reads 76% (2026-10-28).
            if arm_marks_track and uncovered:
                uncovered, dropped_own = mask_disagreements(
                    uncovered, list(arm_marks_track) + [
                        (a, b) for a, b, _r in ring_dropped],
                    duration, MASK_SELF_AGREE_ON)
                if arm_verbose:
                    for lo, hi, frac in dropped_own:
                        print(f"    dropped {lo:8.2f} - {hi:8.2f}: the "
                              f"remembered mask's own marks say the logo is "
                              f"present for {100 * frac:.0f}% of it",
                              file=sys.stderr)
            logo_br_arm = logo_br_arm + [
                (lo, hi, len(LOGO_LEVELS)) for lo, hi in uncovered]
            # Only these spans earn the shorter floor.  Recorded after the
            # overlap filtering above, so a mask bracket that lost to the
            # corner search or to an anchor does not smuggle the relaxation
            # in with it.
            mask_short_ok_arm = list(uncovered)


    # Shape brackets carry full support: they have no persistence level to
    # disagree about, and where both techniques apply the shape edges are
    # measurably the more accurate - sub-second and consistent against the
    # corrected corpus, where the logo overshoots by six to twelve seconds.
    # SAR and programme-anchor brackets get the same treatment and for the
    # same reason - see sar_brackets() and anchor_gaps().
    #
    # A shape bracket an anchor overlaps is suppressed first, though, rather
    # than left to compete with it.  Both are derived from the same
    # shape_track() measurement - the anchor technique exists specifically
    # because that measurement can fragment into more than one shape_br
    # candidate instead of one clean bracket - so an overlapping shape
    # bracket is not independent evidence, it is a fragment of the same
    # signal the anchor already resolved completely.  Confirmed directly on
    # itv1-3's breaks 4 and 5: the anchor's own refined edges landed within
    # a few seconds of truth on both, but lost build_breaks()'s evidence
    # competition to a narrower shape fragment whose own edges happened to
    # coincide with stronger local black/silence/scene evidence despite
    # covering barely a third of the real break.  This is the same
    # principle as the mask/corner gap-filling fix above, applied in the
    # other direction - there the older technique (corner) was the more
    # complete reading and the newer one (mask) had to defer to it; here
    # the newer technique is the more complete reading, so it is shape that
    # defers.
        shape_for_brackets = [
            (lo, hi) for lo, hi in shape_br
            if not any(min(hi, d) - max(lo, c) > 0 for c, d in anchor_br)
        ]
        brackets = [
            (lo, hi, len(LOGO_LEVELS)) for lo, hi in shape_for_brackets]
        brackets += logo_br_arm
        brackets += [(lo, hi, len(LOGO_LEVELS)) for lo, hi in sar_br]
        brackets += [(lo, hi, len(LOGO_LEVELS)) for lo, hi in anchor_br]

        if arm_verbose:
            # Every candidate, with its span and which technique proposed it.
            # The old log gave counts only, so a bracket that existed and a
            # bracket that never did looked identical from the outside - and
            # the counts are printed after the fact, by which point the spans
            # have been discarded.
            named = (
                [("shape", lo, hi) for lo, hi in shape_for_brackets]
                + [("logo", lo, hi) for lo, hi, _s in logo_br_arm]
                + [("sar", lo, hi) for lo, hi in sar_br]
                + [("anchor", lo, hi) for lo, hi in anchor_br]
            )
            print(f"  {len(named)} candidate bracket(s) into build_breaks:",
                  file=sys.stderr)
            for who, lo, hi in sorted(named, key=lambda n: n[1]):
                short = " [short floor]" if (lo, hi) in set(
                    mask_short_ok_arm or []) else ""
                print(f"    {who:7} {lo:8.2f} - {hi:8.2f} "
                      f"({hi - lo:6.1f}s){short}", file=sys.stderr)

    # Fallback only.  BBC One carries no logo and does not change shape, and
    # correctly proposing nothing is the right answer for it - which is
    # exactly why this cannot run unconditionally.  It can never compete with
    # or override another technique, because it is only consulted once every
    # bracket the others proposed has already failed to produce a break.  See
    # coincidence_brackets() for the design reasoning and the corpus check -
    # BBC One, part of the corpus below, and a second no-advertising
    # recording (BBC Three) both stay silent with this in place.
    #
    # The gate is "build_breaks() returned nothing", not "no bracket was
    # proposed".  Those meant the same thing when this was written and
    # stopped meaning the same thing when SAR was added: a proposed bracket
    # is not a break, and build_breaks() has five separate ways to discard
    # one (raw length, refined length against either bound, and no evidence
    # at either refined edge).  On the Grimm recording - the file this
    # technique was written for, and which it scored 3/3 at 0.76s mean - SAR
    # later began proposing exactly one bracket, which build_breaks() then
    # discarded.  That was enough to close the old gate, so the fallback was
    # never reached and the recording came back completely empty: found 0/3.
    # Ask what survived, not what was offered.
        analysis_end = times[-1] if len(times) else 0.0
        arm_breaks = build_breaks(
            brackets, events, analysis_end,
            short_ok=mask_short_ok_arm, verbose=arm_verbose,
            duration=duration, prefer_trimmed=arm_trims,
        ) if brackets else []

        arm_coincidence = []
        # Never on a channel with no adverts: coincidence is the fallback for
        # finding breaks nothing else could, and there are none to find.
        if not arm_breaks and not adfree:
            arm_coincidence = coincidence_brackets(events)
            if arm_coincidence:
                arm_breaks = build_breaks(
                    brackets + arm_coincidence, events, analysis_end,
                    verbose=arm_verbose, duration=duration,
                    prefer_trimmed=arm_trims)

        # The tail sweep (item 1e).  After everything else has settled, so it
        # can only ever lengthen a break that already exists.
        arm_swept = None
        if arm_breaks:
            arm_breaks, arm_swept = sweep_tail(arm_breaks, shape_br, sar_br,
                                               duration)
            if arm_swept and arm_verbose:
                lo, hi, gained = arm_swept
                print(f"    tail swept to the end: the picture's shape "
                      f"changes at {lo:.2f} and stays changed to {hi:.2f}, "
                      f"so {gained:.1f}s of continuity after the last break "
                      f"is padding too", file=sys.stderr)

        # If nothing distinguishes anything, report nothing.  BBC One is what
        # this keeps correctly empty rather than inventing a break from black
        # frames alone - which is precisely what Comskip does on it.
        #
        # The two reasons are reported separately because they are genuinely
        # different failures and reading one as the other cost a diagnosis: a
        # recording whose brackets were all discarded looks identical in the
        # log to one where no technique had anything to say, and the second
        # reading sends you looking at the techniques instead of at
        # build_breaks().
        arm_reason = None
        if not arm_breaks:
            if not brackets and not arm_coincidence:
                arm_reason = "no technique proposed a break"
            else:
                arm_reason = "no proposed bracket survived refinement"

        return arm_breaks, {
            "logo_brackets": len(logo_br_arm),
            "coincidence_brackets": len(arm_coincidence),
            "reason": arm_reason,
            "tail_swept": arm_swept[2] if arm_swept else None,
        }

    breaks, arm = _assemble(mask_br, verbose, marks if mask_br else None)
    adfree_dropped = 0
    if adfree:
        kept = keep_padding_only(breaks, duration)
        adfree_dropped = len(breaks) - len(kept)
        if adfree_dropped and verbose:
            for lo, hi in breaks:
                if (lo, hi) not in kept:
                    print(f"    no adverts on {channel}: {lo:.2f} - {hi:.2f} "
                          f"is not start or end padding - left in",
                          file=sys.stderr)
        breaks = kept

    # Edge cards (item 1u, stage 3): with a card learned for this channel,
    # its sightings place the edges of the breaks already found - Film4's
    # red ident sits exactly on the cut, where refinement had put the edges
    # 5-8 s out.  After everything else, so it can only move an edge to
    # where the card says - or, where no technique found a break at all,
    # add one the card opens and closes (propose_card_breaks).  It never
    # removes a break.  Not while learning: that pass measures the
    # recording, it does not report breaks.
    # Part 2: breaks from the card alone - for a full-screen Film4 film,
    # where nothing else proposes anything, so this runs with no breaks too.
    if learn is None and channel and cards is not None:
        held = channel_cards(load_cards(card_store_path(store_path)),
                             load_store(store_path), channel)
        if held:
            card_report = []
            sightings = card_sightings(cards, times, held)
            added = propose_card_breaks(sightings, breaks, card_report)
            if added:
                breaks = sorted(list(breaks) + added)
            breaks, moved = place_card_edges(breaks, sightings, scenes,
                                             card_report)
            info["card_sightings"] = len(sightings)
            info["card_breaks"] = len(added)
            info["card_edges_moved"] = moved
            if verbose:
                print(f"  edge cards: {len(held)} learned, "
                      f"{len(sightings)} sighting(s), {len(added)} break(s) "
                      f"found by the card alone, {moved} edge(s) moved",
                      file=sys.stderr)
                for line in card_report:
                    print(f"    {line}", file=sys.stderr)

    # Programme markers (item 1z): refine the lead-in's and tail's inner
    # edges.  After the edge cards, so it refines the final placement; not
    # while learning, for the same reason they are not.
    if learn is None and channel and cards is not None:
        # Never the recording's own markers - see place_programme_markers().
        own = os.path.basename(video)
        mprojects = [p for p in channel_markers(
            load_markers(marker_store_path(store_path)),
            load_store(store_path), channel) if p.get("project") != own]
        if mprojects:
            marker_report = []
            breaks, mmoved = place_programme_markers(
                breaks, cards, times, mprojects, events, duration,
                marker_report, exclude=own)
            info["marker_edges_moved"] = mmoved
            if verbose:
                print(f"  programme markers: {len(mprojects)} project(s), "
                      f"{mmoved} edge(s) moved", file=sys.stderr)
                for line in marker_report:
                    print(f"    {line}", file=sys.stderr)

    # The broadcaster's "now and next" (item 1ac, repair/epg.py): trim from
    # where the EPG switches to the next programme to the end of the
    # recording, joined to any break that reaches it.  Last of all, so it can
    # only lengthen the tail the other techniques settled on - and not while
    # learning, which measures the recording rather than reporting breaks.
    epg_switch = None
    epg_in = None
    cue_slots = []       # SCTE-35 advert slots, on this function's clock
    shift = 0.0
    if learn is None:
        try:
            # Run as a script (the corpus harness, the command line) src/ is
            # not on the path - the same arrangement _write_vprj() makes.
            src_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            if src_dir not in sys.path:
                sys.path.insert(0, src_dir)
            from repair.epg import (broadcast_cues, programme_switch_in,
                                    programme_switch_out)
            if progress_cb is not None:
                progress_cb(60.0, "working out the breaks")
            # One pass reads both the EPG and any SCTE-35 cues.
            changes, cue_slots = broadcast_cues(video, cancel_cb=cancel_cb)
            if progress_cb is not None:
                progress_cb(95.0, "working out the breaks")
            epg_switch = programme_switch_out(changes, duration)
            epg_in = programme_switch_in(changes, duration)
            # No EPG at all: the channel's own corrected end padding stands
            # in for its switch (TAIL_MIN_SEEN).  Already on this clock, so
            # it is taken back to the EPG's before the shift below.
            learned = None
            if not changes and epg_switch is None:
                learned, held = learned_switch(channel, duration, store_path)
                if learned is not None and learned < duration - 1.0:
                    info["tail_learned"] = (round(learned, 2), held)
                    if verbose:
                        print(f"  no EPG: the end of the programme from "
                              f"{held} corrected recordings of {channel} - "
                              f"nothing after {learned:.2f} is programme",
                              file=sys.stderr)
                else:
                    learned = None
            if (epg_switch is not None or epg_in is not None or cue_slots
                    or learned is not None):
                # The EPG reader counts from the first video frame; these
                # times count from the container's start, which is the
                # earlier of the video's and the audio's.
                v0, a0 = stream_starts(video)
                if v0 is not None:
                    shift = v0 - min(v0, a0 if a0 is not None else v0)
                    if epg_switch is not None:
                        epg_switch += shift
                    if epg_in is not None:
                        epg_in += shift
                    cue_slots = [(a + shift, b + shift) for a, b in cue_slots]
                if learned is not None:
                    epg_switch = learned
                # A programme that overran its slot: wait for the logo to go.
                if epg_logo is not None and epg_switch is not None:
                    from repair.epg import logo_confirmed_switch
                    present, ltimes = epg_logo
                    moved = logo_confirmed_switch(epg_switch - shift, present,
                                                  ltimes) + shift
                    if moved != epg_switch:
                        info["epg_overrun"] = round(moved - epg_switch, 2)
                        if verbose:
                            print(f"  EPG: the switch is at {epg_switch:.2f} "
                                  f"but the logo stays until {moved:.2f} - "
                                  f"the programme overran its slot; trimming "
                                  f"from there", file=sys.stderr)
                        epg_switch = moved
        except Exception as exc:          # never let it cost a detection
            epg_switch = None
            epg_in = None
            cue_slots = []
            if verbose:
                print(f"  EPG: could not be read ({exc})", file=sys.stderr)
        if verbose:
            if epg_switch is None:
                print("  EPG: no programme switch in the recording - tail "
                      "left as detected", file=sys.stderr)
        if epg_switch is not None:
            from repair.epg import epg_tail
            breaks, swept = epg_tail(breaks, epg_switch, duration)
            info["epg_switch"] = round(epg_switch, 2)
            if swept:
                info["epg_tail"] = round(swept[2], 2)
            if verbose:
                if swept:
                    print(f"  EPG: the next programme starts at "
                          f"{epg_switch:.2f}; tail trimmed from {swept[0]:.2f} "
                          f"to the end ({swept[2]:.1f}s more)", file=sys.stderr)
                else:
                    print(f"  EPG: the next programme starts at "
                          f"{epg_switch:.2f}; the tail already reaches it",
                          file=sys.stderr)
        # The lead-in, where nothing else placed one - see epg.EPG_HEAD_MARGIN.
        if epg_in is not None:
            from repair.epg import epg_head
            breaks, head_edge = epg_head(breaks, epg_in)
            if head_edge is not None:
                info["epg_head"] = round(head_edge, 2)
                if verbose:
                    print(f"  EPG: the programme became \"now\" at "
                          f"{epg_in:.2f}; lead-in placed to {head_edge:.2f}",
                          file=sys.stderr)

    # Again at the end: an edge card can add a break of its own (see
    # propose_card_breaks), and on a channel with no adverts that can only
    # be wrong unless it is padding.
    if adfree:
        kept = keep_padding_only(breaks, duration)
        adfree_dropped += len(breaks) - len(kept)
        breaks = kept
        info["no_adverts"] = adfree_clean
        info["adfree_dropped"] = adfree_dropped

    # SCTE-35 cues, last of all: an announced advert slot is cut whatever
    # else was decided - even on a channel learned to carry no adverts,
    # since the cue is the broadcaster saying it does.
    if cue_slots:
        info["pre_cue_breaks"] = [(round(a, 2), round(b, 2))
                                  for a, b in breaks]
        breaks, cue_changes = apply_cues(breaks, cue_slots, duration)
        info["scte35_slots"] = len(cue_slots)
        info["cue_changes"] = cue_changes
        if verbose:
            spans = cue_spans(cue_slots)
            print(f"  SCTE-35: {len(cue_slots)} advert slot(s) in "
                  f"{len(spans)} stretch(es): "
                  + ", ".join(f"{a:.2f}-{b:.2f}" for a, b in spans),
                  file=sys.stderr)
            for c in cue_changes or ["every slot was already inside a break"]:
                print(f"    cues: {c}", file=sys.stderr)

    # A stretch of stereo in a 5.1 programme that no break covers is a break
    # the pictures missed - see add_sound_gap_breaks().  Not while learning:
    # that pass measures what the other techniques find.
    if learn is None:
        breaks, sound_added, sound_stretched = add_sound_gap_breaks(
            video, breaks, source_duration, fps, leaps)
        if sound_stretched:
            info["sound_stretched"] = sound_stretched
            if verbose:
                print(f"  sound: {len(sound_stretched)} break(s) stretched to "
                      f"the stereo around them: "
                      + ", ".join(f"{a:.2f}-{b:.2f} -> {c:.2f}-{d:.2f}"
                                  for (a, b), (c, d) in sound_stretched),
                      file=sys.stderr)
        if sound_added:
            info["sound_breaks"] = sound_added
            if verbose:
                print(f"  sound: {len(sound_added)} break(s) added where 5.1 "
                      f"went to stereo and back: "
                      + ", ".join(f"{a:.2f}-{b:.2f}" for a, b in sound_added),
                      file=sys.stderr)
    # Last of all, onto a switch between 5.1 and stereo where there is one
    # close to an edge - see snap_to_sound_switches().  Not while learning.
    if learn is None and breaks:
        breaks, sound_moves = snap_to_sound_switches(
            video, breaks, source_duration, fps, leaps)
        if sound_moves:
            info["sound_snaps"] = sound_moves
            if verbose:
                print(f"  sound: {len(sound_moves)} edge(s) moved onto a "
                      f"switch between 5.1 and stereo: "
                      + ", ".join(f"{a:.2f}->{b:.2f}"
                                  for a, b in sound_moves),
                      file=sys.stderr)

    info.update({
        "channel": channel,
        # The recording's own length, for the project it is written into -
        # not the leap-free one measured with (see clock_leaps()).
        "duration": source_duration,
        "fps": fps,
        "logo_corner": corner,
        "logo_cluster": strength,
        "shape_brackets": len(shape_br),
        "logo_brackets": arm["logo_brackets"],
        "sar_brackets": len(sar_br),
        "anchor_brackets": len(anchor_br),
        "coincidence_brackets": arm["coincidence_brackets"],
        "events": len(events),
        "marks": marks,
    })
    # Only while there is still nothing to report: a card may have found
    # breaks where every other technique proposed none.
    if arm["reason"] and not breaks:
        info["reason"] = arm["reason"]
    if arm.get("tail_swept"):
        info["tail_swept"] = round(arm["tail_swept"], 2)

    # The other arm of the polarity A/B.  Run second and kept entirely out of
    # `info`'s own keys, so the reported result is the live arm's and reads
    # identically to a run without --polarity-ab.  Silent regardless of
    # verbosity: interleaving two runs' bracket traces makes both unreadable,
    # and the scores are what this mode is for.
    if polarity_ab and mask_br_alt is not None:
        alt_breaks, alt_arm = _assemble(mask_br_alt, False,
                                        alt_marks if mask_br_alt else None)
        if epg_switch is not None:
            from repair.epg import epg_tail
            alt_breaks, _alt_swept = epg_tail(alt_breaks, epg_switch, duration)
        if epg_in is not None:
            from repair.epg import epg_head
            alt_breaks, _alt_head = epg_head(alt_breaks, epg_in)
        info["polarity_alt"] = alt_breaks
        info["polarity_alt_reason"] = alt_arm["reason"]
        info["polarity_gate_live"] = bool(MASK_POLARITY_GATE)
    elif polarity_ab:
        # No mask, or no persistent mask, so the gate has nothing to act on
        # and both arms are the same run.  Said explicitly rather than left
        # absent, because "no difference" and "not measured" are different
        # answers and the corpus log has to be able to tell them apart.
        info["polarity_alt"] = None
        info["polarity_gate_live"] = bool(MASK_POLARITY_GATE)

    return breaks, info


# ---------------------------------------------------------------------------
# Remembering a channel's logo
# ---------------------------------------------------------------------------
#
# The logo on some channels is not a presence signal at all.  On Sky Mix it
# appears for a few seconds at the start of each programme segment and then
# goes, so "logo absent" describes most of the programme as well as all of the
# break, and bracketing on it is meaningless.  What it does mark, very
# precisely, is where a break ends: on one recording the four segment starts
# were caught within 0.06, 0.18, 0.20 and 0.28 seconds.
#
# Finding it per-recording is the hard part, because a plain "are there edges
# in this corner" test cannot tell a logo from an advert's caption - measured
# on one advert, the corner lit up to 0.49 while the logo's own pixels only
# reached 0.16.  Matching the logo's *shape* separates them completely: the
# same test against a known mask gives 0.99 for the logo and 0.16 for the
# advert.
#
# So the mask is worth remembering.  It is stored against the channel, in
# coordinates relative to the active picture rather than to the frame,
# because the same logo sits in different places depending on what shape the
# picture is: on Sky Mix's 16:9 recordings it is at x 7-17 of the frame, and
# on its pillarboxed 4:3 ones at x 21-36, having been pushed across by the
# bar.  A mask pinned to frame coordinates would be a mask for one channel in
# one aspect ratio, which is not what it claims to be.


def picture_box(widths, heights):
    """The recording's usual active picture, as (left, top, width, height)."""
    def mode(v):
        vals, counts = np.unique(v, return_counts=True)
        return int(vals[int(np.argmax(counts))])
    w, h = mode(widths), mode(heights)
    return ((GW - w) // 2, (GH - h) // 2, max(w, 1), max(h, 1))


def _clean_mask(mask, box, ew, eh, why=None):
    """Drop bar edges, then reject anything that is not compact.

    A pillarbox bar edge is a hard vertical line that comes and goes with the
    content, so it scores like a logo and gets learned as one - it is what
    smeared a Sky Mix mask down 47% of the picture height when the real logo
    is 11%.  Trimming the picture's own edges removes most of it; requiring
    the result to be small and solid removes the rest.  A logo is a compact
    blob, so a mask that is not one is not a logo however well it scored.
    """
    left, top, w, h = box
    for x in range(ew):
        if abs(x - left) <= 2 or abs(x - (left + w - 1)) <= 2:
            mask[:, x] = False
    for y in range(eh):
        if abs(y - top) <= 2 or abs(y - (top + h - 1)) <= 2:
            mask[y, :] = False
    if mask.sum() < MIN_MASK_PIXELS:
        if why is not None:
            why.append(f"only {int(mask.sum())}px above threshold "
                       f"(need {MIN_MASK_PIXELS})")
        return None
    ys, xs = np.nonzero(mask)
    bw = xs.max() - xs.min() + 1
    bh = ys.max() - ys.min() + 1
    if bw > MASK_MAX_SPAN * w or bh > MASK_MAX_SPAN * h:
        if why is not None:
            why.append(f"not compact: spans {bw / w:.0%}x{bh / h:.0%} of the "
                       f"picture (limit {MASK_MAX_SPAN:.0%})")
        return None
    fill = mask.sum() / float(bw * bh)
    if fill < MASK_MIN_FILL:
        if why is not None:
            why.append(f"too sparse: fills {fill:.0%} of its own box "
                       f"(need {MASK_MIN_FILL:.0%})")
        return None
    return mask


def junction_mask(programme, times):
    """The cut material immediately either side of the programme.

    A channel that carries no advertising has no breaks to contrast a logo
    against, and contrasting against everything the project cuts does not
    work: most of that is the neighbouring programmes, which carry the logo
    just as the kept one does.  Measured on a BBC Three recording, only 114
    seconds out of 870 lacked the logo, and the contrast came out at +0.27 -
    too weak to learn from - when the junction alone would have been
    decisive.

    What does lack the logo is the junction: the minute or so of trailers
    between one programme and the next, which sits directly against the
    programme boundary.  That is what this selects.
    """
    edges = np.flatnonzero(np.diff(programme.astype(np.int8)) != 0)
    out = np.zeros_like(programme)
    for i in edges:
        t0 = times[i]
        out |= (times >= t0 - JUNCTION_WINDOW) & (times <= t0 + JUNCTION_WINDOW)
    return out & ~programme


def learn_mask(frames, times, starts, programme, breaks, box, report=None):
    """Work out which pixels are the logo.

    Two kinds of logo need two different questions, and asking only one of
    them is why this failed on half the first recordings it met.

    A *persistent* logo - Channel 4's, ITV4's, 5USA's - is on throughout the
    programme and gone during the break, so it is found by comparing
    programme against break.

    An *intermittent* logo - Sky Mix's - appears for a few seconds when a
    segment resumes and then goes.  It is absent for most of the programme
    too, so programme-against-break barely sees it: measured on one recording
    that comparison peaked at +0.10 across the whole frame.  Comparing the
    seconds after a segment starts against the rest of the programme finds it
    at +0.56.

    Both are tried and the better compact result wins.
    """
    n = frames.shape[0]
    eh, ew = GH - 1, GW - 1

    after = np.zeros(n, dtype=bool)
    for st in starts:
        after |= (times >= st) & (times < st + 25.0)
    rest = programme & ~after

    trials = []
    if programme.sum() >= 100 and breaks.sum() >= 100:
        trials.append(("persistent", programme, breaks))
    elif programme.sum() >= 100 and (~programme).sum() >= 100:
        # Last resort, when even the junction is too short to measure.  This
        # comparison is badly diluted - most cut material is the neighbouring
        # programmes, which carry the logo too - and is expected to fail more
        # often than not.  See junction_mask().
        trials.append(("persistent", programme, ~programme))
    if after.sum() >= 10 and rest.sum() >= 100:
        trials.append(("intermittent", after, rest))
    if not trials:
        if report is not None:
            report.append("not enough programme or break material to compare")
        return None

    # One pass over the frames, accumulating every window each trial needs.
    windows = {}
    for _name, a, b in trials:
        windows[id(a)] = np.zeros((eh, ew))
        windows[id(b)] = np.zeros((eh, ew))
    for i in range(0, n, 512):
        e = edge_chunk(np.asarray(frames[i:i + 512]))
        sl = slice(i, min(i + 512, n))
        for _name, a, b in trials:
            windows[id(a)] += e[a[sl]].sum(axis=0)
            windows[id(b)] += e[b[sl]].sum(axis=0)
        del e

    best = None
    for name, a, b in trials:
        raw = windows[id(a)] / a.sum() - windows[id(b)] / b.sum()

        # Measure each pixel against the REST OF THE FRAME, not against zero.
        #
        # `raw` is "how much more often is this pixel an edge during the
        # programme than during the breaks".  A logo gives a few pixels a
        # large positive figure.  But so does content: a programme full of
        # stone walls and rubble is edgier everywhere than the smooth graphics
        # in its adverts, which lifts the WHOLE frame above the threshold.
        # Measured on a Channel 4 recording of a renovation series - peak
        # contrast +0.61 against a 0.35 threshold, and the resulting mask
        # spanned 94% x 91% of the picture, so it was rejected as not compact
        # and the channel's logo was never learned even though it is plainly
        # visible.
        #
        # Subtracting the median removes that whole-frame shift and leaves
        # what actually stands out.  Only a POSITIVE median is subtracted: if
        # the breaks are the edgier material the shift runs the other way,
        # and subtracting it would lower the bar rather than raise it.  So
        # this can only ever make the test harder, never easier - it cannot
        # invent a logo, only decline to see one in a frame-wide difference.
        baseline = max(0.0, float(np.median(raw)))
        contrast = raw - baseline

        why = []
        mask = _clean_mask(contrast > MASK_LEARN, box, ew, eh, why)
        if mask is not None and mask.sum() < MIN_CLUSTER:
            # A small mask has to be emphatic to be believed.
            if float(contrast[mask].mean()) < SMALL_MASK_CONTRAST:
                why.append(f"{int(mask.sum())}px is small and only "
                           f"{float(contrast[mask].mean()):+.2f} contrast "
                           f"(need {SMALL_MASK_CONTRAST:+.2f} below "
                           f"{MIN_CLUSTER}px)")
                mask = None
        if mask is None:
            if report is not None:
                reason = why[0] if why else "nothing above threshold"
                extra = (f", frame-wide shift {baseline:+.2f} removed"
                         if baseline > 0.01 else "")
                report.append(f"{name}: peak contrast "
                              f"{contrast.max():+.2f} (need "
                              f"{MASK_LEARN:+.2f}){extra} - {reason}")
            continue
        score = float(contrast[mask].mean())
        if best is None or score > best[0]:
            best = (score, name, mask)

    if best is None:
        return None
    score, kind, mask = best
    left, top, w, h = box
    ys, xs = np.nonzero(mask)
    return {
        "pixels": [[(x - left) / w, (y - top) / h] for x, y in zip(xs, ys)],
        "count": int(mask.sum()),
        "kind": kind,
        "contrast": round(score, 3),
        "box": [(xs.min() - left) / w, (ys.min() - top) / h,
                (xs.max() - xs.min() + 1) / w, (ys.max() - ys.min() + 1) / h],
    }


def merge_absence(on_original, on_suppressed):
    """Let suppression JOIN absences without moving their outer edges.

    Blanking a presence reading inside a shape change fixes the case it was
    built for - an advert's corner artwork splitting one break into pieces -
    but it also lets a bracket's OUTER edge slide to the edge of the shape
    span.  That is only safe if the span is tight around the break, and it is
    not always: on tptv the span for the second break starts at 1610.0 while
    the break starts at 1672.6, so suppressing the whole span moved the
    bracket 46 seconds into the programme.  Cutting programme is the
    unrecoverable direction, and one recording losing 46 seconds is a worse
    outcome than the false positives the suppression removes.

    So each merged absence is clamped back to the first and last frame that
    was absent WITHOUT suppression.  Interior fragments still join up - which
    is the whole point - but an edge can only ever move inward, never out
    into material the original reading called present.
    """
    absent_orig = ~on_original
    absent_merged = ~on_suppressed
    out = np.zeros(len(absent_merged), dtype=bool)
    n = len(absent_merged)
    i = 0
    while i < n:
        if not absent_merged[i]:
            i += 1
            continue
        j = i
        while j < n and absent_merged[j]:
            j += 1
        # The run is [i, j).  Keep only as far as the original agreed.
        idx = np.nonzero(absent_orig[i:j])[0]
        if len(idx):
            out[i + idx[0]:i + idx[-1] + 1] = True
        i = j
    return ~out


def mask_to_pixels(entry, box):
    """Map a stored mask onto this recording's active picture."""
    left, top, w, h = box
    eh, ew = GH - 1, GW - 1
    mask = np.zeros((eh, ew), dtype=bool)
    for fx, fy in entry["pixels"]:
        x = int(round(left + fx * w))
        y = int(round(top + fy * h))
        if 0 <= x < ew and 0 <= y < eh:
            mask[y, x] = True
    return mask


def mask_track(frames, mask, pad=6):
    """Per-frame contrast between the logo's own pixels and those around it.

    The surround is what makes this work.  An advert caption fills the corner
    and lights the mask's neighbourhood as much as the mask itself, so the
    difference collapses; the logo lights the mask alone.
    """
    tracks = mask_tracks(frames, mask, pad)
    return None if tracks is None else tracks[0]


def mask_tracks(frames, mask, pad=6):
    """mask_track()'s contrast and the ring's own edge share, per frame.

    The ring is returned separately for ring_gate(): a small advert wordmark
    lights the mask nearly as well as the logo, so the contrast stays above
    MASK_ON, but its lettering spills into the ring.  One pass, so the ring
    costs nothing beyond the contrast it is part of.
    """
    ys, xs = np.nonzero(mask)
    if len(ys) == 0:
        return None
    eh, ew = GH - 1, GW - 1
    y0, y1 = max(0, ys.min() - pad), min(eh, ys.max() + pad + 1)
    x0, x1 = max(0, xs.min() - pad), min(ew, xs.max() + pad + 1)
    around = np.zeros((eh, ew), dtype=bool)
    around[y0:y1, x0:x1] = True
    around &= ~mask
    if around.sum() == 0:
        return None

    n = frames.shape[0]
    out = np.zeros(n)
    ring = np.zeros(n)
    for i in range(0, n, 512):
        e = edge_chunk(np.asarray(frames[i:i + 512]))
        sl = slice(i, min(i + 512, n))
        ring[sl] = e[:, around].mean(axis=1)
        out[sl] = e[:, mask].mean(axis=1) - ring[sl]
        del e
    return out, ring


def ring_gate(present, ring, times):
    """Drop short presence runs whose ring is busy for this recording.

    Returns (present, dropped runs).  See MASK_RING_RATIO: per run, judged
    against the median ring over every present frame of the same recording.
    Runs are found exactly as _mask_arm() finds its marks, so a dropped run
    is one the marks would otherwise have listed.
    """
    if not present.any():
        return present, []
    med = float(np.median(ring[present]))
    limit = max(MASK_RING_FLOOR,
                min(MASK_RING_RATIO * med,
                    max(MASK_RING_CAP, MASK_RING_CAP_RATIO * med)))
    out = present.copy()
    dropped = []
    for a, b in runs_of(present, times, min_len=2.0, merge_gap=4.0):
        if b - a >= MASK_RING_RUN_MAX:
            continue
        span = (times >= a) & (times <= b)
        sel = span & present
        if sel.any() and float(np.median(ring[sel])) > limit:
            out[span] = False
            dropped.append((a, b, float(np.median(ring[sel]))))
    return out, dropped


def mask_lum_track(frames, mask, pad=6, with_ring=False):
    """Signed luminance: mean inside the mask minus mean in the ring around it.

    mask_track()'s companion, and the same geometry - the difference is that
    this keeps the sign.  edge_chunk() thresholds into a boolean, so a mask
    full of dark text on white reads identically to one full of white text on
    dark.  A channel DOG is light; the advert artwork that defeats the mask on
    U&Dave is dark.  See MASK_POLARITY_GATE.

    Raw 0-255 levels, not normalised, so a value reads as "this many levels
    brighter than its surround".

    Costs one pass over the frames but no edge detection, so it is cheaper
    than mask_track() and can be computed beside it without a second decode.
    That is what lets the polarity gate be scored both ways from a single
    corpus run - see --polarity-ab.
    """
    ys, xs = np.nonzero(mask)
    if len(ys) == 0:
        return None
    eh, ew = GH - 1, GW - 1
    y0, y1 = max(0, ys.min() - pad), min(eh, ys.max() + pad + 1)
    x0, x1 = max(0, xs.min() - pad), min(ew, xs.max() + pad + 1)
    around = np.zeros((eh, ew), dtype=bool)
    around[y0:y1, x0:x1] = True
    around &= ~mask
    if around.sum() == 0:
        return None

    n = frames.shape[0]
    out = np.zeros(n)
    ring = np.zeros(n) if with_ring else None
    for i in range(0, n, 512):
        # edge_chunk() drops the last row and column, so the mask grid is
        # (GH-1, GW-1).  Take the same corner of the raw frames to line up -
        # indexing the full frame with this mask would raise, and slicing the
        # wrong corner would silently offset every measurement by a pixel.
        block = np.asarray(frames[i:i + 512, :eh, :ew]).astype(np.float32)
        sl = slice(i, min(i + 512, n))
        around_mean = block[:, around].mean(axis=1)
        out[sl] = block[:, mask].mean(axis=1) - around_mean
        if with_ring:
            # The surround's own brightness - see BRIGHT_SURROUND.
            ring[sl] = around_mean
        del block
    return (out, ring) if with_ring else out


STORE_VERSION = 2


def _migrate_store(raw):
    """Bring any store on disk up to the current shape.

    Version 1 was a flat `{channel_key: entry}` map, which cannot express the
    thing the two PVRs force on us: the same channel arrives under a service
    *name* from Tvheadend and a service *id* from Jellyfin, and neither
    recording carries both - see channel_key().  So a mask learned from one
    was invisible to the other, and nothing in the file could say they were
    the same channel.

    Version 2 gives each entry a list of keys instead.  Any of them finds it,
    so a channel can be taught its own aliases once and both PVRs benefit.
    The display name is simply whichever key is not a `sid:` - no separate
    name field, because a name that was not also a lookup key would be
    decoration.

    Migration is one-way and silent: a v1 entry becomes a v2 entry with a
    single key.  Nothing is lost and nothing needs relearning.
    """
    if not isinstance(raw, dict):
        return {"version": STORE_VERSION, "channels": []}

    if raw.get("version") == STORE_VERSION and isinstance(
            raw.get("channels"), list):
        channels = []
        for entry in raw["channels"]:
            if isinstance(entry, dict) and entry.get("keys"):
                entry = dict(entry)
                entry["keys"] = [str(k) for k in entry["keys"] if str(k).strip()]
                if entry["keys"]:
                    channels.append(entry)
        return {"version": STORE_VERSION, "channels": channels}

    # Version 1: a flat map of key -> entry.
    channels = []
    for key, entry in raw.items():
        if key == "version" or not isinstance(entry, dict):
            continue
        entry = dict(entry)
        entry["keys"] = [str(key)]
        channels.append(entry)
    return {"version": STORE_VERSION, "channels": channels}


def load_store(path=LOGO_STORE):
    """Read the logo store, migrating an older one on the way through.

    Always returns the current shape, so nothing downstream has to know which
    version was on disk.  A missing or unreadable file is an empty store -
    the detector then falls back to the corner search, which is the correct
    behaviour and not an error.
    """
    try:
        with open(path, encoding="utf-8") as fh:
            raw = json.load(fh)
    except FileNotFoundError:
        return {"version": STORE_VERSION, "channels": []}
    except Exception:
        # The store is THERE but will not read.  Carrying on as empty is
        # still right for detection, but the next learn would then save over
        # it, so keep the unreadable copy first - months of corrections must
        # never vanish without a trace.
        _set_aside_unreadable(path)
        return {"version": STORE_VERSION, "channels": []}
    return _migrate_store(raw)


_SET_ASIDE = set()


def _set_aside_unreadable(path):
    """Copy an unreadable store to <name>.unreadable-<stamp>, once, and say so.

    Once per file per session: detection reads the store again and again, and
    until a save replaces it each read would otherwise leave another copy.
    """
    import shutil
    import time as _time
    if path in _SET_ASIDE:
        return
    _SET_ASIDE.add(path)
    try:
        if not os.path.getsize(path):
            return
        keep = "%s.unreadable-%s" % (path, _time.strftime("%Y%m%d-%H%M%S"))
        shutil.copy2(path, keep)
        logging.getLogger("snipwright").warning(
            "Chalkline's store %s could not be read; a copy has been kept "
            "as %s and Chalkline is carrying on without what it held.",
            path, keep)
    except OSError:
        logging.getLogger("snipwright").warning(
            "Chalkline's store %s could not be read, and could not be "
            "copied aside either.", path, exc_info=True)


def store_get(store, key):
    """The entry a channel key belongs to, or None.  Matching is exact."""
    if not key:
        return None
    for entry in store.get("channels", []):
        if key in entry.get("keys", []):
            return entry
    return None


def store_set(store, key, entry):
    """File `entry` under `key`, replacing whatever that key held before.

    An entry already carrying the key keeps its other keys: relearning a
    channel must not throw away the alias someone paired with it by hand.
    """
    channels = store.setdefault("channels", [])
    entry = dict(entry)
    for i, existing in enumerate(channels):
        if key in existing.get("keys", []):
            entry["keys"] = list(existing["keys"])
            channels[i] = entry
            return store
    entry["keys"] = [key]
    channels.append(entry)
    return store


# How many masks a channel keeps, counting the one in use.
#
# Item 1p: a channel's mask can be replaced by a worse one - TalkingPictures
# TV's was, and cost two false breaks - and neither contrast nor the
# recording the replacement came from can say which is better.  A project
# the user has corrected can: the logo is absent inside their cuts and
# present outside.  That test is only fair for a mask learned from ANOTHER
# recording, so each mask carries the record of the projects it has been
# tested against, and the one with the best record is the one used.
#
# Four is enough for a channel to recover from a bad mask without the file
# growing without limit; the worst-performing one is dropped when a fifth
# arrives, and the mask in use is never dropped.
MASK_HISTORY_MAX = 4

# The fields that describe a mask, as learn_mask() returns them.  An entry
# carries the ACTIVE mask's fields at its top level - exactly the shape every
# reader already expects, including older builds - with the full history
# beside it under "history".  No store version bump: a version 2 entry may
# carry extra fields, and an older build ignores this one.
MASK_FIELDS = ("pixels", "count", "kind", "contrast", "box")


def mask_fields(entry):
    """Just the mask part of an entry or history item."""
    return {k: entry[k] for k in MASK_FIELDS if k in entry}


# How many projects' results a mask keeps.  Enough to compare two masks on
# common ground several times over; the oldest is dropped beyond this.
MASK_TRIALS_KEEP = 8


def blank_record():
    """A mask nothing has been measured against yet.

    `on` holds one result per project, keyed by the recording's file name:
    {"prog": share of programme the logo was read in, "false": breaks it
    would have invented, "fit": whether it fitted the recording at all}.

    PER PROJECT, not totalled, because totals cannot be compared between
    masks that have seen different recordings.  The first real test of this
    showed why: Legend's 66px mask scored 6 invented breaks on a hard
    recording and 1 on an easy one, while the 81px mask that replaced it had
    only ever seen the easy one, where it scored 3.  Averaged, the 81px mask
    looked better (3.0 against 3.5) and took over - though on the ONE
    recording both had seen, the 66px mask beat it outright.  Masks are now
    compared only on the projects they have both been scored against.
    """
    return {"on": {}}


def mask_history(entry):
    """Every mask a channel has, as [{"mask": ..., "record": ...}].

    An entry written before this existed has no history, so its single mask
    becomes one untested item - nothing needs relearning or migrating on
    disk.

    A record from the first version of this - totals rather than per-project
    results - is DISCARDED rather than carried over: it was gathered under a
    comparison that has since been shown wrong (see blank_record()), and
    there is no way to split a total back into the projects that made it.
    The mask keeps its place and starts its record again.
    """
    out = []
    for item in entry.get("history") or []:
        if isinstance(item, dict) and item.get("pixels"):
            stored = item.get("record") or {}
            record = dict(blank_record())
            if isinstance(stored.get("on"), dict):
                record["on"] = {
                    str(k): {"prog": float(v.get("prog", 0.0) or 0.0),
                             "false": int(v.get("false", 0) or 0),
                             "fit": bool(v.get("fit", True))}
                    for k, v in stored["on"].items() if isinstance(v, dict)
                }
            # The faint-logo profiles - see BRIGHT_MARGIN.  Carried as
            # written; brightness_choice() checks each before using it.
            if isinstance(stored.get("bright"), dict):
                record["bright"] = {
                    str(k): v for k, v in stored["bright"].items()
                    if isinstance(v, dict) and isinstance(v.get("curve"), list)
                    and len(v["curve"]) == BRIGHT_KS}
            out.append({"mask": mask_fields(item), "record": record})
    if out:
        return out
    if entry.get("pixels"):
        return [{"mask": mask_fields(entry), "record": blank_record()}]
    return []


def mask_tier(record):
    """How far a mask can be trusted at all, before any comparison.

    2  proved itself: fitted at least one project it was scored against
    1  never scored: just learned, and fitted to the recording it came from
    0  failed everything it saw (see MASK_FIT_MIN)

    An untested candidate sits ABOVE a mask that has failed everything and
    BELOW one that has worked, which is what stops a mask learned from one
    awkward recording taking over on the strength of that recording.
    """
    on = record.get("on") or {}
    if not on:
        return 1
    return 2 if any(r.get("fit", True) for r in on.values()) else 0


# How much more of the programme a challenger must see, on average over the
# recordings both were scored on, to take over when neither invents more
# breaks. Without a margin, logos that are effectively identical traded
# places on noise: the user's Channel 4 HD held three logos that each saw
# 99-100% of the programme with no invented breaks, and the channel switched
# twice in two recordings - announcing "a better logo" each time - on
# differences of a few hundredths of a point. The real differences measured
# on the corpus are far larger (TPTV's two logos 6.8 points apart on tptv,
# ITV1's 92.8), so one point stops the churn without hiding any of them.
MASK_PROG_MARGIN = 0.01


def beats(challenger, incumbent):
    """Is `challenger` better than `incumbent` where BOTH were scored?

    Only the projects they share can separate them - see blank_record().  On
    those, fewer invented breaks wins, then more of the programme seen.  With
    no shared project there is no evidence, so the incumbent stays - and a
    lead on programme seen has to exceed MASK_PROG_MARGIN to count.
    """
    mine = challenger.get("on") or {}
    theirs = incumbent.get("on") or {}
    shared = set(mine) & set(theirs)
    if not shared:
        return False
    my_false = sum(mine[k].get("false", 0) for k in shared)
    their_false = sum(theirs[k].get("false", 0) for k in shared)
    if my_false != their_false:
        return my_false < their_false
    my_prog = sum(mine[k].get("prog", 0.0) for k in shared)
    their_prog = sum(theirs[k].get("prog", 0.0) for k in shared)
    return (my_prog - their_prog) / len(shared) > MASK_PROG_MARGIN


def pick_active(history, incumbent=0):
    """Index of the mask a channel should use.

    The mask in use keeps its place unless a challenger beats it on the
    projects they have both been scored against, or unless it has failed
    everything it saw while a challenger has not.  Standing still is the
    right default: a change of mask changes how every later recording on the
    channel is cut, and it should take evidence.
    """
    if not history:
        return 0
    incumbent = min(max(incumbent, 0), len(history) - 1)
    best = incumbent
    for i, item in enumerate(history):
        if i == best:
            continue
        here, there = item["record"], history[best]["record"]
        if mask_tier(here) != mask_tier(there):
            if mask_tier(here) > mask_tier(there):
                best = i
            continue
        if beats(here, there):
            best = i
    return best


def active_index(entry, history):
    """Where the mask an entry is currently using sits in its history."""
    current = mask_fields(entry)
    for i, item in enumerate(history):
        if same_mask(item["mask"], current):
            return i
    return 0


def write_history(entry, history, active=None):
    """Put `history` into `entry` and mirror the active mask to the top."""
    entry = dict(entry)
    for field in MASK_FIELDS:
        entry.pop(field, None)
    keep = active if active is not None else active_index(entry, history)
    entry["history"] = [dict(item["mask"], record=dict(item["record"]))
                        for item in history]
    if history:
        if active is None:
            active = pick_active(history, keep)
        entry.update(history[active]["mask"])
    return entry


def same_mask(a, b):
    """Two masks with the same pixels in the same place are the same mask."""
    return (a.get("count") == b.get("count")
            and a.get("kind") == b.get("kind")
            and a.get("pixels") == b.get("pixels"))


def add_mask(entry, mask):
    """Add a newly learned mask to a channel, keeping what it already had.

    The candidate is untested, so it does NOT become the active mask while
    any proven mask is there - see mask_tier().  When the history is full the
    worst-ranked mask is dropped, never the active one.
    """
    history = mask_history(entry) if entry else []
    mask = mask_fields(mask)
    for item in history:
        if same_mask(item["mask"], mask):
            # Already known: keep its record rather than starting again.
            return write_history(entry, history)
    incumbent = active_index(entry, history) if entry else 0
    history.append({"mask": mask, "record": blank_record()})
    active = pick_active(history, incumbent)
    while len(history) > MASK_HISTORY_MAX:
        worst = min(
            (i for i in range(len(history)) if i != active),
            key=lambda i: (mask_tier(history[i]["record"]),
                           len(history[i]["record"].get("on") or {}), -i),
        )
        history.pop(worst)
        if worst < active:
            active -= 1
    return write_history(entry, history, active)


def record_result(entry, mask, prog, false_count, fitted, project="",
                  bright=None):
    """Note how `mask` did against one corrected project.

    `project` names the recording, so two masks scored against the same one
    can be compared on it later - see beats().  Without a name there is
    nothing to compare on, and the result is not kept.
    """
    if not project:
        return entry
    history = mask_history(entry)
    for item in history:
        if same_mask(item["mask"], mask):
            on = item["record"].setdefault("on", {})
            on[str(project)] = {"prog": float(prog),
                                "false": int(false_count),
                                "fit": bool(fitted)}
            while len(on) > MASK_TRIALS_KEEP:
                del on[next(iter(on))]
            if bright:
                br = item["record"].setdefault("bright", {})
                br[str(project)] = bright
                while len(br) > BRIGHT_KEEP:
                    del br[next(iter(br))]
            break
    return write_history(entry, history)


# A channel whose logo keeps being confirmed is SETTLED and stops paying
# for a learning pass on every save (the user's request, 2026-10-14: "if the
# logo we have stored ... is used for x amount of recordings without being
# superseded by another, we turn off learning for that channel").  Option A,
# his choice: settled after SETTLE_AFTER confirmed saves in a row, then the
# full pass runs only on every RECHECK_EVERY-th corrected project.  Not off
# altogether, because the same pass also refreshes the channel's break
# idents and programme markers, and a re-check is how a channel that changes
# its logo or idents gets noticed - a re-check that does not confirm starts
# the count again.  "Confirmed" means the pass kept the mask in use AND that
# mask fitted this project.  Stored on the logo entry as
# settle = {"streak": n, "since": m}; absent means never confirmed.
SETTLE_AFTER = 5
RECHECK_EVERY = 10
#
# Since 2026-10-28 (his idea) a settled channel no longer re-learns on a
# schedule while its logo keeps reading normally: every detection records
# how much of the recording the remembered logo was seen in (its fit,
# record_logo_fit()), and a save is only worth a learning pass when that
# fit has DROPPED - the channel moved or changed its logo, or a series runs
# without it.  Judging by whether the detection was right was tried on the
# field data first and is useless: only 6 of 53 corrected recordings had
# every break right, mostly for reasons a learning pass cannot fix (splits
# by advert artwork), so it would have re-learned on almost every save.
#
# "Dropped" is under FIT_DROP_RATIO of the channel's median over its last
# FIT_HISTORY normal fits, or under MASK_FIT_MIN.  Half, because a fit
# varies with how much of a recording is adverts and padding: More 4 read
# 0.54 and 0.85 on two corpus recordings, Channel 4 0.68 and 0.85 - while a
# changed logo reads near nothing.  One drop learns from that save; two in
# the last FIT_DROPS_WINDOW un-settle the channel.  A save with no recorded
# fit (a project cut by hand) falls back to RECHECK_EVERY, and BACKSTOP_EVERY
# still forces a pass now and then, because the same pass refreshes the
# break idents and programme markers, which can change under a steady logo.
FIT_HISTORY = 20
FIT_HISTORY_MIN = 5
FIT_DROP_RATIO = 0.5
FIT_DROPS_WINDOW = 10
FIT_DROPS_UNSETTLE = 2
BACKSTOP_EVERY = 50
FIT_LOG_KEEP = 500


def fit_log_path(logo_store_path=LOGO_STORE):
    """The fit log beside a logo store, named as card_store_path()."""
    folder, name = os.path.split(logo_store_path)
    if "logos" in name:
        name = name.replace("logos", "fits")
    else:
        root, ext = os.path.splitext(name)
        name = root + "-fits" + (ext or ".json")
    return os.path.join(folder, name)


def record_logo_fit(source, fit, store_path=LOGO_STORE):
    """Remember the remembered logo's fit on `source` - see FIT_DROP_RATIO.

    Never raises: losing a fit only means the next save of this recording
    falls back to the scheduled re-check.
    """
    try:
        path = fit_log_path(store_path)
        try:
            with open(path, encoding="utf-8") as fh:
                log = json.load(fh)
        except (OSError, ValueError):
            log = {}
        key = os.path.abspath(source)
        log.pop(key, None)
        log[key] = {"fit": round(float(fit), 3), "when": time.time(),
                    "size": os.path.getsize(source)}
        while len(log) > FIT_LOG_KEEP:
            del log[next(iter(log))]
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(log, fh, indent=1)
        os.replace(tmp, path)
    except Exception:
        pass


def recorded_fit(source, store_path=LOGO_STORE):
    """The fit last recorded for `source`, or None.

    By path, and failing that by size: the Watcher detects a recording where
    it lands, and the renamer may have moved it by the time the project is
    saved - a move keeps every byte, so an exact size match that only one
    entry has is the same recording.
    """
    try:
        with open(fit_log_path(store_path), encoding="utf-8") as fh:
            log = json.load(fh)
        rec = log.get(os.path.abspath(source))
        if rec is None:
            size = os.path.getsize(source)
            same = [r for r in log.values() if r.get("size") == size]
            rec = same[0] if len(same) == 1 else None
        return float(rec["fit"]) if rec else None
    except Exception:
        return None


def fit_dropped(fit, fits):
    """Whether `fit` is a drop against a channel's normal `fits`, or None
    when there is not yet enough history to say."""
    if fit is None:
        return None
    if fit < MASK_FIT_MIN:
        return True
    if len(fits) < FIT_HISTORY_MIN:
        return None
    return fit < FIT_DROP_RATIO * float(np.median(fits))


def settle_state(entry):
    """(streak, since) for a logo entry - confirmed saves in a row, and
    corrected projects skipped since the last full pass."""
    s = (entry or {}).get("settle") or {}
    return int(s.get("streak", 0) or 0), int(s.get("since", 0) or 0)


def is_settled(entry):
    return settle_state(entry)[0] >= SETTLE_AFTER


# How many corrected projects a mask must have been tested against before a
# channel stops testing on every save.  Three agreeing projects is enough to
# trust a mask that has nothing to compete with; a channel carrying more than
# one mask keeps testing, because there is still something to decide.
MASK_TRIALS_ENOUGH = 3

# Seconds either side of a cut boundary left out of a mask's score.  The
# user's cut and the picture's own change can differ by a moment, and neither
# is wrong.
MASK_TRIAL_EDGE = 3.0


def score_mask_project(track, times, cuts, duration):
    """How well one mask's reading agrees with a project the user corrected.

    Measured over runs 31-33 (see CHALKLINE.md): what separates a good mask
    from a bad one is NOT how much of the advert breaks it reads as absent -
    other techniques find breaks perfectly well without the logo - but how
    much of the PROGRAMME it reads the logo in, and how many breaks it would
    invent there.  Both are the mask's own job, and getting them wrong cuts
    programme.

    Padding is left out: the channel's logo is legitimately on screen through
    the continuity either side of a programme.
    """
    present = track > MASK_ON
    marks = runs_of(present, times, min_len=2.0, merge_gap=4.0)
    absences = runs_of(~present, times, min_len=MIN_BREAK_STRONG)

    covered = sum(b - a for a, b in marks)
    fitted = bool(duration) and (covered / duration) >= MASK_FIT_MIN

    in_cut = np.zeros(len(times), dtype=bool)
    near = np.zeros(len(times), dtype=bool)
    for a, b in cuts:
        in_cut |= (times >= a) & (times < b)
        near |= (
            (np.abs(times - a) <= MASK_TRIAL_EDGE)
            | (np.abs(times - b) <= MASK_TRIAL_EDGE)
        )
    on = np.zeros(len(times), dtype=bool)
    for a, b in marks:
        on |= (times >= a) & (times < b)

    programme = ~in_cut & ~near
    prog = float(on[programme].mean()) if programme.any() else 0.0

    # Breaks this mask would invent: an absence long enough to become a
    # bracket, lying wholly outside the user's cuts, that the self-agreement
    # rule would not drop and the boundary exemption would not excuse.
    kept, _dropped = mask_disagreements(absences, marks, duration,
                                        MASK_SELF_AGREE_ON)
    false = 0
    for lo, hi in kept:
        if lo <= MASK_AGREE_EDGE or hi >= duration - MASK_AGREE_EDGE:
            continue
        if not any(min(hi, d) - max(lo, a) > 0 for a, d in cuts):
            false += 1
    return {"prog": prog, "false": false, "fitted": fitted}


# A second reading of a learned mask, for FAINT logos (2026-10-14).  LEGEND's
# and Great! Action's are see-through white wordmarks that leave too few
# edges for mask_track(): on a LEGEND recording the logo read as present in
# 40% of the programme.  Their pixels are still a few levels brighter than
# the ring around them, which mask_lum_track() measures.  Learned per
# channel from corrected projects and used only where, on the channel's
# OTHER projects, it separates programme from adverts better than the edges
# by BRIGHT_MARGIN; then a frame counts as logo-present if either reading
# says so.  Simulated over the brightness census with each recording judged
# only on its channel's other recordings (dev/scripts/brightness-sim.py):
# adopted on LEGEND and More 4 and nowhere else; programme read as
# logo-absent fell by 4,318 s, adverts read as present rose by 335 s.  The
# margin: 0.05 also adopted it on one Channel 4 HD recording for little
# gain; 0.20 kept only two of the five recordings that benefit.
BRIGHT_MARGIN = 0.10
# ...and on EVERY channel, where the logo's surround is bright: a faint white
# logo on a sunlit background leaves no edges at all, but still reads a few
# levels brighter than what surrounds it.  On Great! Action (not adopted by
# the per-channel rule above - its adverts read bright too) the stretches of
# programme wrongly cut out had a surround of median 146-189 levels against
# 59-92 for programme and adverts generally, edges present 18-35% of the
# time and mask brighter than surround by > 5 levels 80-93%.  Simulated over
# 32 recordings (dev/scripts/bright-surround-sim.py, 2026-10-16), at margin
# 10 and surround 140: programme in logo-absent spans -3,855 s, adverts
# -1,232 s.  Applied only where the surround is brighter than
# BRIGHT_SURROUND, with the logo at least BRIGHT_SURROUND_K levels above it.
BRIGHT_SURROUND = 140.0
BRIGHT_SURROUND_K = 10.0
# One other project is enough, as in the simulation: More 4 has two corpus
# recordings, so each is judged on the other alone, and both gained.  The
# margin is the guard against one project that happens to favour it.
BRIGHT_MIN_PROJECTS = 1
BRIGHT_KEEP = 8
BRIGHT_KS = 40          # thresholds 0..39 levels, one per integer
# Never below this many levels.  Two levels is within the noise of a busy
# picture: the threshold learned for one LEGEND recording from the other two
# was 2, and it read a run of adverts with bright artwork in that corner
# (white boxes and lettering) as the logo, leaving 173 s of them in.  At 6,
# simulated: programme in absent spans -4,462 s (was -4,468), adverts
# -285 s (was -335); nothing else changes.  Requiring brightness to hold
# for 10-90 s, or a quiet surround, cost far more than it saved - see
# CHALKLINE.md "Faint see-through logos".
BRIGHT_K_MIN = 6
BRIGHT_EDGE = 3.0       # seconds either side of a cut left out


def brightness_profile(edges_present, lum, times, cuts):
    """How well each reading separates this project's programme from its
    adverts: the edges' separation, and the brightness reading's at every
    threshold 0..BRIGHT_KS-1.  Separation = share of programme frames read
    as present minus share of advert frames read as present."""
    times = np.asarray(times)
    cut = np.zeros(len(times), dtype=bool)
    near = np.zeros(len(times), dtype=bool)
    for a, b in cuts:
        cut |= (times >= a + BRIGHT_EDGE) & (times <= b - BRIGHT_EDGE)
        near |= (times >= a - BRIGHT_EDGE) & (times <= b + BRIGHT_EDGE)
    prog = ~near
    if not cut.any() or not prog.any():
        return None
    edges_present = np.asarray(edges_present, dtype=bool)
    lum = np.asarray(lum, dtype=float)
    esep = float(edges_present[prog].mean() - edges_present[cut].mean())
    curve = [round(float((lum[prog] > k).mean() - (lum[cut] > k).mean()), 4)
             for k in range(BRIGHT_KS)]
    return {"esep": round(esep, 4), "curve": curve}


def programme_title(name):
    """The programme a recording's file name belongs to, lower-cased: the
    text before an episode number (S02E18) or the first " - ".  Empty when
    neither is there - such a name is matched with nothing."""
    base = os.path.splitext(os.path.basename(str(name)))[0]
    m = re.search(r"\s+S\d+\s*E\d+", base, re.IGNORECASE)
    if m:
        base = base[:m.start()]
    elif " - " in base:
        base = base.split(" - ", 1)[0]
    else:
        return ""
    return " ".join(base.split()).lower()


def brightness_choice(entry, exclude_project=""):
    """(threshold, gain) when the brightness reading should be used for this
    recording, else None.  From the active mask's brightness records, leaving
    out `exclude_project` - the recording being detected, which must not
    vouch for itself.

    Earlier projects of the SAME PROGRAMME decide it when there are any;
    the whole channel only when there are none.  One channel can carry both
    kinds of picture: on LEGEND the edge reading separated a space-opera
    episode's programme from its adverts 92% of the way and a sunlit
    car-chase series' only 29% (brightness 55%), and with the channel
    judged as one, the first vetoed the reading for the second
    (2026-10-14)."""
    history = mask_history(entry or {})
    record = None
    for item in history:
        if same_mask(item["mask"], entry):
            record = item["record"]
            break
    profiles = {k: v for k, v in ((record or {}).get("bright") or {}).items()
                if k != exclude_project and v and v.get("curve")}
    title = programme_title(exclude_project)
    same = [v for k, v in profiles.items()
            if title and programme_title(k) == title]
    profiles = same or list(profiles.values())
    if len(profiles) < BRIGHT_MIN_PROJECTS:
        return None
    best = [int(np.argmax(p["curve"])) for p in profiles]
    k = int(round(float(np.median(best))))
    k = min(max(k, BRIGHT_K_MIN), BRIGHT_KS - 1)
    gain = float(np.median([p["curve"][k] for p in profiles])
                 - np.median([p["esep"] for p in profiles]))
    if gain <= BRIGHT_MARGIN:
        return None
    return k, gain


def trial_masks(frames, box, times, history, cuts, duration):
    """Score every mask a channel has against one corrected project.

    Fair for masks learned from OTHER recordings, which is the point - see
    item 1p.  A candidate learned from this one would flatter itself here, so
    it is added to the history untested and has to prove itself later.
    """
    trials = []
    for item in history:
        try:
            mask = mask_to_pixels(item["mask"], box)
        except Exception:
            continue
        if mask is None or not mask.any():
            continue
        track = mask_track(frames, mask)
        result = score_mask_project(track, times, cuts, duration)
        result["mask"] = item["mask"]
        # The faint-logo reading's profile on this project - see
        # BRIGHT_MARGIN.  One more pass over the frames, no decode.
        try:
            lum = mask_lum_track(frames, mask)
            if track is not None and lum is not None:
                result["bright"] = brightness_profile(track > MASK_ON, lum,
                                                      times, cuts)
        except Exception:
            pass
        trials.append(result)
    return trials


def store_display_name(entry):
    """The human-readable key, or "" when only a service id is known."""
    for key in entry.get("keys", []):
        if not str(key).startswith("sid:"):
            return str(key)
    return ""


def store_service_id(entry):
    """The `sid:` key, or "" when only a name is known."""
    for key in entry.get("keys", []):
        if str(key).startswith("sid:"):
            return str(key)
    return ""


def save_store(store, path=LOGO_STORE):
    # Written beside the store and swapped in, never in place: opening the
    # store itself for writing empties it, so a save cut short - a crash, the
    # PC shut down mid-learn - or a read by the Watcher's process landing
    # mid-write met half a file, load_store() called that an empty store, and
    # the next learn saved "empty + one channel" over every logo learned
    # (code scan, 2026-11-13).  The other Chalkline stores already did this.
    from config.loader import write_json_atomic
    store.setdefault("version", STORE_VERSION)
    write_json_atomic(path, store, indent=1)


# ---------------------------------------------------------------------------
# Edge cards (item 1u): learned per channel, kept in their own store
# ---------------------------------------------------------------------------
#
# Some channels frame every advert break with the same short full-screen
# card - Film4's red ident sits at both ends of each break, exactly on the
# user's cuts.  Measured over the whole corpus (dev/scripts/
# edge-card-evidence.py): cards on Film4, ITV4, Rewind TV (on the cut), ITV1
# and Sky Mix (about a second inside the break); ITV3 and TPTV have something
# at their edges that ALSO appears in their programmes, and are rejected.
#
# Cards live in their OWN file beside the logo store, not in the logo
# entries.  Film4 has no logo at all, so its entry would hold a card and no
# mask - and every reader of the logo store (detection, the Remembered Logos
# window) assumes an entry has one.  A separate file keeps a card from ever
# reaching them.  It follows whichever logo store is in use, so a corpus
# run's pinned snapshot pins the cards too.

CARD_MATCH = 8.0          # mean absolute difference that counts as the card
CARD_CLEAR = 15.0         # the kept programme must never come this close
CARD_EDGE_WINDOW = 3.0    # seconds just inside an edge to look for the card
CARD_EDGE_MARGIN = 1.0    # seconds either side of a cut kept out of "programme"
CARD_OFFSET_REACH = 2.0   # seconds outside an edge the card may start or end
CARD_SPREAD_MAX = 0.5     # an offset steadier than this can PLACE an edge
CARD_HISTORY_MAX = 4      # cards a channel keeps; the oldest goes first
# -- Channels that carry no adverts (2.16.0) ---------------------------------
#
# Learned from the user's corrections, never written into the code.  BBC One
# invented 8-9 breaks on three recordings in two weeks (October-November 2026)
# from something in a corner that came and went - most likely the Remembrance
# poppy or a charity appeal graphic - and a coincidence bracket cut half of a
# BBC Three programme.  A hard-coded list of advert-free channels was rejected
# at the user's say-so: it would be wrong abroad (ARD and ZDF are public but
# carry adverts before 8pm) and wrong for good if a channel ever changed.
#
# So: every corrected project says whether the user cut anything mid-
# programme.  NO_ADVERTS_AFTER distinct recordings in a row with only start and
# end cuts mark the channel; the first project with a mid-programme cut clears
# the mark at once.  A marked channel keeps only breaks at the recording's
# start and end - its padding - which is all the user ever cuts from it.
# -- SCTE-35 advert cues (2.16.0) ---------------------------------------------
#
# Some recordings carry the broadcaster's SCTE-35 splice messages: each
# advert slot sold for replacement, frame-exact, with its length (read by
# repair/epg.broadcast_cues).  Jellyfin keeps them (Channel 4 HD, ITV2);
# Tvheadend does not.  Measured before use on the five corpus recordings
# that carry them (film4, itv1-2/3/4, itv4): 229 slots, 0.0 s of them outside
# the hand-corrected breaks.  A break is wider than its slots - on ITV it
# starts about 14 s before the first and ends about 34 s after the last (the
# channel's own idents and trailers are not sold) - so cues never set an
# edge outward of what the other techniques found; they only guarantee the
# slots themselves are cut.
#
# Slots closer than this are one stretch of advertising: Film4 leaves a 30 s
# unsold gap between slots inside a break, and the programme between two
# breaks is always minutes long.
CUE_MERGE_GAP = 60.0


def cue_spans(slots, gap=CUE_MERGE_GAP):
    """Advert slots merged into the stretches of advertising they make."""
    spans = []
    for a, b in sorted(slots):
        if spans and a - spans[-1][1] <= gap:
            spans[-1] = (spans[-1][0], max(spans[-1][1], b))
        else:
            spans.append((a, b))
    return spans


def apply_cues(breaks, slots, duration, gap=CUE_MERGE_GAP):
    """Make sure every announced advert slot is cut.

    A break that overlaps a stretch of slots is widened to cover it (and
    joins any other break the stretch reaches - the split a promo inside a
    break causes); a stretch no break overlaps becomes a break of its own.
    Nothing is ever narrowed or removed.  Returns (breaks, changes), each
    change a short description for the log.
    """
    out = sorted((float(a), float(b)) for a, b in breaks)
    changes = []
    for a, b in cue_spans(slots, gap):
        a, b = max(0.0, a), min(float(duration), b)
        if b <= a:
            continue
        hits = [br for br in out if min(br[1], b) - max(br[0], a) > 0]
        if not hits:
            out.append((a, b))
            changes.append(f"added {a:.2f}-{b:.2f} from cues")
            continue
        new = (min([a] + [h[0] for h in hits]),
               max([b] + [h[1] for h in hits]))
        if len(hits) > 1:
            changes.append(f"joined {len(hits)} breaks into "
                           f"{new[0]:.2f}-{new[1]:.2f}")
        elif new != hits[0]:
            changes.append(f"widened {hits[0][0]:.2f}-{hits[0][1]:.2f} to "
                           f"{new[0]:.2f}-{new[1]:.2f}")
        out = [br for br in out if br not in hits] + [new]
    out.sort()
    merged = []
    for a, b in out:
        if merged and a <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    return merged, changes


# -- Break edges on a switch between 5.1 and stereo (2.22.0) ------------------
#
# Some channels send a film in 5.1 and the second of padding either side of
# each break in stereo, so the sound changes from six channels to two exactly
# where the programme stops and back exactly where it resumes.  Measured
# 2026-12-27 on every 5.1 film still recorded with a corrected project:
# Hook, Mulan, Hot Fuzz, The World's End, Home Alone 3, audioissuec4 and
# channel4-2 (Channel 4 HD) and The Greatest Showman - 64 break edges, every
# one with a switch, all in the right direction.  The audio frame that
# switches is SOUND_SWITCH_LEAD ahead of the first picture on the other side
# (0.11-0.13 s on all 64, at both ends - half a frame of spread), so that
# picture is found to the frame.  Chalkline's own
# edges there were 1.0-1.5 s late at the programme's end and 0.05-0.53 s late
# at its resume: it looks at two pictures a second.
#
# Only a switch close to an edge already found counts, and only one in the
# right direction - fewer channels after a programme's end, more after its
# resume - so a 5.1 advert next to stereo padding moves nothing.  No
# switch, nothing moves: none of the 33 other corpus recordings (ITV, Film4,
# More4, 5, LEGEND and the rest) switches anywhere near a break.  Keyed on
# the sound alone, not on the channel.
SOUND_SWITCH_WINDOW = 3.0
SOUND_SWITCH_LEAD = 0.12


def _channel_counts(video, stream, vstart, lo, hi, timeout=60):
    """[(seconds from the first picture, channels)] of the audio frames
    between lo and hi, read with ffprobe; [] if it cannot be read."""
    try:
        out = run_quick(
            ["ffprobe", "-v", "quiet", "-select_streams", str(stream),
             "-read_intervals", f"{vstart + lo:.3f}%{vstart + hi:.3f}",
             "-show_entries", "frame=pts_time,channels",
             "-of", "compact=p=0:nk=1", video],
            capture_output=True, text=True, timeout=timeout).stdout
    except Exception:
        return []
    frames = []
    for line in out.splitlines():
        parts = line.strip().split("|")
        if len(parts) < 2:
            continue
        try:
            frames.append((float(parts[0]) - vstart, int(parts[1])))
        except ValueError:
            continue
    frames.sort()
    return frames


def _picture_phase(video, vstart, lo, hi, step):
    """Where the recording's pictures fall within a frame step, in seconds
    from the first picture: the commonest remainder of the picture times
    between lo and hi.  A picture sent as two fields leaves its second field
    half a step on, which the count outvotes.  0.0 if none can be read."""
    try:
        out = run_quick(
            ["ffprobe", "-v", "quiet", "-select_streams", "v:0",
             "-read_intervals", f"{vstart + lo:.3f}%{vstart + hi:.3f}",
             "-show_entries", "packet=pts_time", "-of", "csv=p=0", video],
            capture_output=True, text=True, timeout=60).stdout
    except Exception:
        return 0.0
    votes = {}
    for line in out.split():
        try:
            t = float(line.strip(",")) - vstart
        except ValueError:
            continue
        key = int(round((t % step) * 1000)) % int(round(step * 1000))
        votes[key] = votes.get(key, 0) + 1
    if not votes:
        return 0.0
    return max(votes, key=votes.get) / 1000.0


def snap_to_sound_switches(video, breaks, duration, fps, leaps=(),
                           window=SOUND_SWITCH_WINDOW,
                           lead=SOUND_SWITCH_LEAD):
    """Move each break edge with a switch between 5.1 and stereo close by
    onto the picture the switch marks.

    `breaks` are on Chalkline's timeline; `leaps` (see clock_leaps) carries
    them onto the recording's own clock to read the sound, and back.  Edges
    at the very start and end of the recording are left alone.  Returns
    (breaks, moves), each move (old, new) in seconds for the log.
    """
    if not breaks or not fps:
        return breaks, []
    vstart = stream_starts(video)[0]
    if vstart is None:
        return breaks, []
    main = main_audio_stream(video)
    stream = main if main is not None else "a:0"
    step = 1.0 / fps

    def on_grid(t):
        phase = _picture_phase(video, vstart, t - 1.0, t + 1.0, step)
        return phase + round((t - phase) / step) * step

    def moved(edge, fewer_after):
        src = to_source_time(edge, leaps) if leaps else edge
        frames = _channel_counts(video, stream, vstart,
                                 max(0.0, src - window - 1.0), src + window)
        best = None
        for (_t0, n0), (t1, n1) in zip(frames, frames[1:]):
            if n0 == n1 or abs(t1 - src) > window:
                continue
            if (n1 < n0) != fewer_after or max(n0, n1) <= 2:
                continue
            if best is None or abs(t1 - src) < abs(best - src):
                best = t1
        if best is None:
            return None
        # The first picture after the switch: where the break starts, or
        # one picture after where it ends (a break's end is its last
        # picture).
        new = on_grid(best + lead) - (0.0 if fewer_after else step)
        return to_analysis_time(new, leaps) if leaps else new

    out, moves = [], []
    for a, b in breaks:
        na, nb = a, b
        if a > step and a < duration - step:
            got = moved(a, True)
            if got is not None:
                na = got
        if b > step and b < duration - step:
            got = moved(b, False)
            if got is not None:
                nb = got
        if nb <= na:
            na, nb = a, b
        out.append((na, nb))
    # Never let one break run into the next.
    for i in range(1, len(out)):
        if out[i][0] <= out[i - 1][1]:
            out[i - 1], out[i] = breaks[i - 1], breaks[i]
    for (a, b), (na, nb) in zip(breaks, out):
        for old, new in ((a, na), (b, nb)):
            if abs(new - old) > 1e-6:
                moves.append((round(old, 3), round(new, 3)))
    return out, moves


# -- Breaks from a stretch of stereo in a 5.1 programme (2.22.0) -------------
#
# The same switches find a break the pictures missed.  Home Alone 3 (Channel
# 4 HD, 2026-12-26) lost its 2840-3114 break when the channel's remembered
# logo changed: the logo was read on and off through the adverts.  The sound
# went from six channels to two at 2839.92 and back at 3113.91 - exactly his
# cut, 2840.04-3114.00, once SOUND_SWITCH_LEAD is added.  Measured
# 2026-12-27 over the whole of every recording still on hand (51: 14 saved
# projects and the 37 corpus recordings; 15 have 5.1 sound): on the eight
# Channel 4 HD ones every one of his 82 mid-recording cut edges has a
# switch, 81 of them within half a frame, and NO recording switches in the
# middle of a programme.  The other switches are the programmes either side
# of the one recorded (inside his head and tail cuts) and BBC One's stereo
# continuity before and after a film.
#
# So a stretch of stereo with 5.1 either side becomes a break, if it is no
# longer than MAX_BREAK (a normal advert break - the user's limit,
# 2026-12-27) and no shorter than MIN_BREAK_STRONG, and if no break found
# already touches it.  The 5.1 either side must last SOUND_GAP_SIDE, so a
# blip of 5.1 inside stereo continuity is not taken for programme.
#
# A break found SHORT inside such a stretch is stretched to fill it (2.22.0,
# his "when a break Chalkline has found sits inside a stereo gap on a 5.1
# programme, stretch it to fill the gap, with the same length limits"):
# Home Alone 3's 4123.84-4341.69 against his 4397.80, Hot Fuzz's
# 6254.56-6382.02 against his 6407.52, both gaps exact to his cuts.  "Inside"
# allows SOUND_SWITCH_WINDOW beyond either end of the gap, the most the snap
# would move an edge anyway; a break reaching further out than that is not
# the gap's, and is left alone.  Several breaks inside one gap become one.
# Only a
# recording with 5.1 somewhere pays for the whole-file read: SOUND_GAP_PROBES
# one-second looks decide that first.  Keyed on the sound alone, not on the
# channel.
SOUND_GAP_SIDE = 60.0
SOUND_GAP_PROBES = 12


def _has_surround(video, stream, vstart, duration):
    """Does the main sound have more than two channels anywhere?  A few
    one-second looks spread through the recording."""
    for i in range(SOUND_GAP_PROBES):
        t = duration * (i + 0.5) / SOUND_GAP_PROBES
        if any(n > 2 for _t, n in
               _channel_counts(video, stream, vstart, t, t + 1.0)):
            return True
    return False


def add_sound_gap_breaks(video, breaks, duration, fps, leaps=(),
                         lead=SOUND_SWITCH_LEAD, slack=SOUND_SWITCH_WINDOW):
    """Add a break wherever 5.1 sound drops to stereo and comes back within
    an advert break's length, and no break found already touches it; stretch
    a break found inside such a stretch to fill it.

    `breaks` and `duration` are on Chalkline's timeline; `leaps` (see
    clock_leaps) carries the sound's own clock onto it.  The new break's
    edges are the pictures the switches mark, as snap_to_sound_switches()
    finds them.  Returns (breaks, added, stretched): added a list of
    (start, end), stretched of ((old start, old end), (start, end)).
    """
    if not fps or not duration:
        return breaks, [], []
    vstart = stream_starts(video)[0]
    if vstart is None:
        return breaks, [], []
    main = main_audio_stream(video)
    stream = main if main is not None else "a:0"
    src_end = to_source_time(duration, leaps) if leaps else duration
    if not _has_surround(video, stream, vstart, src_end):
        return breaks, [], []
    frames = _channel_counts(video, stream, vstart, 0.0, src_end + 5.0,
                             timeout=900)
    if not frames:
        return breaks, [], []
    step = 1.0 / fps

    def on_grid(t):
        phase = _picture_phase(video, vstart, t - 1.0, t + 1.0, step)
        return phase + round((t - phase) / step) * step

    # Runs of one channel count: [start, end, channels].
    runs = []
    for t, n in frames:
        if runs and runs[-1][2] == n:
            runs[-1][1] = t
        else:
            if runs:
                runs[-1][1] = t
            runs.append([t, t, n])
    out = sorted((float(a), float(b)) for a, b in breaks)
    added, stretched = [], []
    for i in range(1, len(runs) - 1):
        before, gap, after = runs[i - 1], runs[i], runs[i + 1]
        if gap[2] > 2 or before[2] <= 2 or after[2] <= 2:
            continue
        if before[1] - before[0] < SOUND_GAP_SIDE \
                or after[1] - after[0] < SOUND_GAP_SIDE:
            continue
        length = gap[1] - gap[0]
        if not (MIN_BREAK_STRONG <= length <= MAX_BREAK):
            continue
        a = on_grid(gap[0] + lead)
        b = on_grid(gap[1] + lead) - step
        if leaps:
            a, b = to_analysis_time(a, leaps), to_analysis_time(b, leaps)
        if b <= a or a <= step or b >= duration - step:
            continue
        touching = [(lo, hi) for lo, hi in out if lo <= b and hi >= a]
        if not touching:
            out.append((a, b))
            out.sort()
            added.append((round(a, 3), round(b, 3)))
            continue
        # Stretch what was found inside the gap to fill it - only if all of
        # it lies inside, give or take the slack.
        if all(lo >= a - slack and hi <= b + slack for lo, hi in touching):
            if touching == [(a, b)]:
                continue
            lo0, hi0 = touching[0][0], touching[-1][1]
            out = [x for x in out if x not in touching] + [(a, b)]
            out.sort()
            stretched.append(((round(lo0, 3), round(hi0, 3)),
                              (round(a, 3), round(b, 3))))
    return out, added, stretched


# -- The end of a recording with no EPG (2.16.0) ------------------------------
#
# A recording without the EPG's "now and next" (every Jellyfin one) left its
# end padding uncut: 470-990 s on every recording of some channels.  But a
# recorder pads every recording the same way, and a channel's programmes end
# at a steady distance into it, so the user's own corrections say where the
# programme ends: measured 2026-11-09 on 68 corrected Jellyfin recordings,
# Great! Action's end cuts ran 877-993 s, Sky Mix 690-744, LEGEND 470-553.
# The SHORTEST end cut a channel has had - plus TAIL_MARGIN - stands in for
# the EPG's switch to the next programme, and goes through the same
# epg_tail() and logo check as a real one.
#
# Simulated on those 68 before building (dev: scratchpad tailsim.py, the
# detector's saved answers, oldest first, a channel's own earlier
# corrections only): advert left 30351 s -> 17060 s, programme cut 2471 ->
# 2489 s - about 1 s per recording, where the trim runs to the file's last
# frame and the user's to a second before it; nothing worse than 2 s.  A
# margin of 0 cut 17 s of one Burn Notice that ended later than any before.
TAIL_MIN_SEEN = 5
TAIL_MARGIN = 30.0
TAIL_KEEP = 20
# The end padding is the recorder's setting as much as the channel's habit,
# and a user can change the setting.  Broadcast slots run in five-minute
# steps, so a recording's length modulo five minutes is its padding modulo
# five minutes: 181 s on every recording of the user's (3 + 10 minutes,
# told 2026-11-09).  Figures are filed under that, rounded to TAIL_PAD_STEP,
# so a recorder set up differently - a change of padding, or a second
# recorder - starts its own count instead of borrowing the wrong one.
TAIL_SLOT = 300.0
TAIL_PAD_STEP = 10.0


def padding_regime(duration):
    """The recording's padding, as far as its length can tell it."""
    if not duration:
        return None
    rem = float(duration) % TAIL_SLOT
    step = int(round(rem / TAIL_PAD_STEP)) % int(TAIL_SLOT / TAIL_PAD_STEP)
    return str(int(step * TAIL_PAD_STEP))


def tail_store_path(logo_store_path=LOGO_STORE):
    """The learned-end store beside a logo store ("chalkline-tails.json")."""
    folder, name = os.path.split(logo_store_path)
    if "logos" in name:
        name = name.replace("logos", "tails")
    else:
        root, ext = os.path.splitext(name)
        name = root + "-tails" + (ext or ".json")
    return os.path.join(folder, name)


def learned_key(channels, key, store_path=LOGO_STORE):
    """The entry in a no-adverts or end-padding store that `key` belongs
    to: the key itself, a key paired with it by hand in Remembered logos
    (the entry's "aliases"), or one the logo store pairs it with - the same
    channel recorded by a recorder that keeps its name and one that keeps
    only its service number.  The key itself when none exists yet."""
    if key in channels:
        return key
    for primary, entry in channels.items():
        if key in (entry.get("aliases") or []):
            return primary
    try:
        logo = store_get(load_store(store_path), key)
    except Exception:
        logo = None
    for other in (logo or {}).get("keys") or []:
        if other == key:
            continue
        if other in channels:
            return other
        for primary, entry in channels.items():
            if other in (entry.get("aliases") or []):
                return primary
    return key


def learned_keys(channels, primary):
    """Every key an entry answers to: its own and its aliases."""
    entry = channels.get(primary) or {}
    return [primary] + [k for k in entry.get("aliases") or [] if k != primary]


def _pair_in(store, kind, key, other, store_path):
    """pair_learned() on one loaded store, in memory.  True if it changed."""
    ch = store["channels"]
    mine = learned_key(ch, key, store_path)
    theirs = learned_key(ch, other, store_path)
    if mine not in ch and theirs not in ch:
        return False
    entry = dict(ch.get(mine) or {})
    aliases = set(entry.get("aliases") or [])
    if theirs != mine and theirs in ch:
        them = ch.pop(theirs)
        aliases |= set(them.get("aliases") or []) | {theirs}
        if kind == "adfree":
            if ((entry.get("adverts") and not entry.get("clean"))
                    or (them.get("adverts") and not them.get("clean"))):
                entry["clean"] = []
                entry["adverts"] = entry.get("adverts") or them.get(
                    "adverts")
            else:
                joined = list(dict.fromkeys(
                    (entry.get("clean") or []) + (them.get("clean")
                                                  or [])))
                entry["clean"] = joined[-ADFREE_KEEP:]
        else:
            regimes = dict(entry.get("padding") or {})
            for reg, held in (them.get("padding") or {}).items():
                merged = dict(regimes.get(reg) or {})
                merged.update(held)
                regimes[reg] = dict(list(merged.items())[-TAIL_KEEP:])
            entry["padding"] = regimes
    aliases |= {other}
    aliases.discard(mine)
    entry["aliases"] = sorted(aliases)
    ch[mine] = entry
    return True


def pair_learned_in(adfree, tails, key, other, store_path=LOGO_STORE):
    """pair_learned() on the two stores already loaded, without saving -
    for Remembered logos, which shows a join at once but writes it only
    when the window is saved."""
    _pair_in(adfree, "adfree", key, other, store_path)
    _pair_in(tails, "tails", key, other, store_path)


def learned_clash(adfree, tails, key, other, store_path=LOGO_STORE):
    """Whether pairing `key` with `other` would join two channels that each
    have something learned already - which deserves a question first."""
    for store in (adfree, tails):
        ch = store["channels"]
        mine = learned_key(ch, key, store_path)
        theirs = learned_key(ch, other, store_path)
        if mine != theirs and mine in ch and theirs in ch:
            return True
    return False


def forget_learned_in(adfree, tails, key, store_path=LOGO_STORE):
    """forget_no_adverts() and forget_end_padding() on loaded stores."""
    for store in (adfree, tails):
        ch = store["channels"]
        ch.pop(learned_key(ch, key, store_path), None)


def padding_held_in(channels, key, store_path=LOGO_STORE):
    """end_padding_held() on a loaded end-padding store's channels."""
    entry = channels.get(learned_key(channels, key, store_path))
    regimes = (entry or {}).get("padding") or {}
    return max((len(v) for v in regimes.values()), default=0)


def pair_learned(key, other, store_path=LOGO_STORE):
    """Treat `other` as the same channel as `key` in both learned stores -
    typed into a row of Remembered logos.  An entry `other` already has is
    merged in: its no-adverts recordings joined to these (and cleared if
    either saw adverts), its end paddings added to these."""
    for path, kind in ((adfree_store_path(store_path), "adfree"),
                       (tail_store_path(store_path), "tails")):
        store = load_adfree(path)
        if _pair_in(store, kind, key, other, store_path):
            save_adfree(store, path)


def note_end_padding(key, video, cuts, duration, store_path=LOGO_STORE):
    """Remember how much end padding the user cut from a recording that has
    no EPG.  Returns the number held for the channel, or None if this edit
    said nothing (no cut reaching the end)."""
    if not cuts or not duration:
        return None
    last = max(cuts, key=lambda c: c[1])
    if last[1] < duration - PADDING_TOLERANCE:
        return None
    path = tail_store_path(store_path)
    store = load_adfree(path)            # same shape: {"channels": {...}}
    key = learned_key(store["channels"], key, store_path)
    entry = dict(store["channels"].get(key) or {})
    regimes = dict(entry.get("padding") or {})
    regime = padding_regime(duration)
    held = dict(regimes.get(regime) or {})
    rec = _adfree_recording_id(video)
    held.pop(rec, None)
    held[rec] = round(duration - last[0], 2)
    # Most recent last; an edit saved again replaces its own figure.
    items = list(held.items())[-TAIL_KEEP:]
    regimes[regime] = dict(items)
    entry["padding"] = regimes
    entry["updated"] = round(time.time())
    store["channels"][key] = entry
    save_adfree(store, path)
    return len(items)


def learned_switch(key, duration, store_path=LOGO_STORE):
    """Where a recording's programme has certainly ended, from the channel's
    corrected end padding - or None until TAIL_MIN_SEEN are held."""
    if not key or not duration:
        return None, 0
    channels = load_adfree(tail_store_path(store_path))["channels"]
    entry = channels.get(learned_key(channels, key, store_path))
    regimes = (entry or {}).get("padding") or {}
    tails = list((regimes.get(padding_regime(duration)) or {}).values())
    if len(tails) < TAIL_MIN_SEEN:
        return None, len(tails)
    return duration - min(tails) + TAIL_MARGIN, len(tails)


ADFREE_STORE_VERSION = 1
NO_ADVERTS_AFTER = 5
# How long a start or end break may be on a marked channel.  Measured on the
# field data (43 corrected BBC One/Two/Three recordings, 2026-11-09): the
# longest start cut 393 s, the longest end cut 784 s.  The wrong BBC Three
# bracket these exist to stop ran 1335 s to the end.
ADFREE_HEAD_MAX = 600.0
ADFREE_TAIL_MAX = 1200.0
# How close to the recording's first or last second a break must reach to
# count as its start or end padding.
ADFREE_EDGE = 10.0
# Recordings remembered per channel, so saving one edit three times (save,
# export autosave, queue) counts it once.
ADFREE_KEEP = 20


def adfree_store_path(logo_store_path=LOGO_STORE):
    """The no-adverts store beside a logo store, named the way the card
    store is: "chalkline-logos.json" gives "chalkline-adfree.json"."""
    folder, name = os.path.split(logo_store_path)
    if "logos" in name:
        name = name.replace("logos", "adfree")
    else:
        root, ext = os.path.splitext(name)
        name = root + "-adfree" + (ext or ".json")
    return os.path.join(folder, name)


def load_adfree(path):
    """The no-adverts store; a missing or unreadable file is an empty one."""
    # A missing file is simply empty.  One that is THERE but will not read
    # is kept aside first, as the logo store is: the next learn would save
    # over it, and the channels it held must not vanish without a trace
    # (code scan, 2026-11-13).
    try:
        with open(path, encoding="utf-8") as fh:
            raw = json.load(fh)
        if isinstance(raw, dict) and isinstance(raw.get("channels"), dict):
            return raw
        _set_aside_unreadable(path)
    except FileNotFoundError:
        pass
    except (OSError, ValueError):
        _set_aside_unreadable(path)
    return {"version": ADFREE_STORE_VERSION, "channels": {}}


def save_adfree(store, path):
    folder = os.path.dirname(path)
    if folder:
        os.makedirs(folder, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(store, fh, indent=1)
    os.replace(tmp, path)


def _adfree_recording_id(video):
    """One recording, however it is saved - by name and size, so a copy the
    renamer has moved is still the same recording."""
    try:
        size = os.path.getsize(video)
    except OSError:
        size = 0
    return f"{os.path.basename(video)}|{size}"


def note_adverts_seen(key, video, mid_programme_cut, store_path=LOGO_STORE):
    """Record what one corrected project says about its channel.

    `mid_programme_cut` is whether the user cut anything other than the
    recording's start and end.  Returns (marked, clean) - whether the channel
    now counts as carrying no adverts, and how many recordings in a row say
    so."""
    path = adfree_store_path(store_path)
    store = load_adfree(path)
    key = learned_key(store["channels"], key, store_path)
    entry = dict(store["channels"].get(key) or {})
    clean = list(entry.get("clean", []))
    rec = _adfree_recording_id(video)
    if mid_programme_cut:
        # One real break is enough: a channel that ever shows adverts is
        # never treated as having none, until the run starts again.
        clean = []
        entry["adverts"] = rec
    elif rec not in clean:
        clean = (clean + [rec])[-ADFREE_KEEP:]
    entry["clean"] = clean
    entry["updated"] = round(time.time())
    store["channels"][key] = entry
    save_adfree(store, path)
    return len(clean) >= NO_ADVERTS_AFTER, len(clean)


def no_adverts(key, store_path=LOGO_STORE):
    """(marked, clean) for a channel - see note_adverts_seen()."""
    if not key:
        return False, 0
    channels = load_adfree(adfree_store_path(store_path))["channels"]
    entry = channels.get(learned_key(channels, key, store_path))
    clean = len((entry or {}).get("clean", []))
    return clean >= NO_ADVERTS_AFTER, clean


def forget_no_adverts(key, store_path=LOGO_STORE):
    """Clear what has been learned about a channel's adverts."""
    path = adfree_store_path(store_path)
    store = load_adfree(path)
    key = learned_key(store["channels"], key, store_path)
    if store["channels"].pop(key, None) is not None:
        save_adfree(store, path)


def forget_end_padding(key, store_path=LOGO_STORE):
    """Clear the end padding learned for a channel."""
    path = tail_store_path(store_path)
    store = load_adfree(path)
    key = learned_key(store["channels"], key, store_path)
    if store["channels"].pop(key, None) is not None:
        save_adfree(store, path)


def end_padding_held(key, store_path=LOGO_STORE):
    """How many corrected end paddings a channel has, under its most used
    padding setting - for showing progress towards TAIL_MIN_SEEN."""
    return padding_held_in(load_adfree(tail_store_path(store_path))
                           ["channels"], key, store_path)


def keep_padding_only(breaks, end):
    """Of `breaks`, the ones that are a marked channel's start or end
    padding: reaching the recording's first or last second, and no longer
    than ADFREE_HEAD_MAX / ADFREE_TAIL_MAX."""
    kept = []
    for lo, hi in breaks:
        if lo <= ADFREE_EDGE and hi - lo <= ADFREE_HEAD_MAX:
            kept.append((lo, hi))
        elif hi >= end - ADFREE_EDGE and hi - lo <= ADFREE_TAIL_MAX:
            kept.append((lo, hi))
    return kept


CARD_STORE_VERSION = 1


def card_store_path(logo_store_path=LOGO_STORE):
    """The card store beside a logo store: "chalkline-logos.json" gives
    "chalkline-cards.json", a corpus snapshot "batch-run36-logos.json" gives
    "batch-run36-cards.json"."""
    folder, name = os.path.split(logo_store_path)
    if "logos" in name:
        name = name.replace("logos", "cards")
    else:
        root, ext = os.path.splitext(name)
        name = root + "-cards" + (ext or ".json")
    return os.path.join(folder, name)


def load_cards(path):
    """The card store; a missing or unreadable file is an empty one."""
    # A missing file is simply empty.  One that is THERE but will not read
    # is kept aside first, as the logo store is: the next learn would save
    # over it, and the channels it held must not vanish without a trace
    # (code scan, 2026-11-13).
    try:
        with open(path, encoding="utf-8") as fh:
            raw = json.load(fh)
        if isinstance(raw, dict) and isinstance(raw.get("channels"), list):
            return raw
        _set_aside_unreadable(path)
    except FileNotFoundError:
        pass
    except (OSError, ValueError):
        _set_aside_unreadable(path)
    return {"version": CARD_STORE_VERSION, "channels": []}


def save_cards(store, path):
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    store.setdefault("version", CARD_STORE_VERSION)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(store, fh, indent=1)
    os.replace(tmp, path)


def cards_get(store, key):
    """The cards a channel has learned, newest last, or []."""
    for entry in store.get("channels", []):
        if key in entry.get("keys", []):
            return list(entry.get("cards", []))
    return []


def channel_cards(card_store, logo_store, key):
    """The cards for a channel under ANY of its names.

    A channel is keyed by name when the recording carries one (Tvheadend) and
    by service id when it does not (Jellyfin), and the user pairs the two by
    hand in the Remembered Logos window - so the logo store's entry for this
    key lists its aliases, and a card learned under either is this channel's.
    Run 37 filed Film4 as "sid:8385" from one recording and "Film4" from
    another.  A channel with no logo has no entry to pair, so for it only
    the exact key is searched.
    """
    entry = store_get(logo_store, key)
    keys = list(entry.get("keys", [])) if entry else []
    if key not in keys:
        keys.insert(0, key)
    held = []
    for k in keys:
        for card in cards_get(card_store, k):
            if card not in held:
                held.append(card)
    return held


def card_only_channels(card_store, logo_store):
    """Card-store entries for channels with no logo under any of their names.

    These are the channels the Remembered Logos window has to list from the
    card store, because the logo store has no row for them - Film4 is the
    case that forced it (item 1y).  A card entry sharing any key with a logo
    entry belongs to that logo's row instead, which is exactly how
    channel_cards() finds it.
    """
    logo_keys = {k for e in logo_store.get("channels", [])
                 for k in e.get("keys", [])}
    return [e for e in card_store.get("channels", [])
            if e.get("keys") and not (set(e["keys"]) & logo_keys)]


def learning_enabled(key, store_path=LOGO_STORE):
    """Whether Chalkline may learn from a corrected project on this channel.

    Item 1x.  A channel that already detects well gains nothing from being
    taught again, and each lesson is a decode minutes long - so the user can
    switch learning off per channel in the Remembered Logos window.  What is
    already learned is still USED; only the learning stops.

    The switch lives on the channel's row: the logo entry for a channel with
    a logo, the card entry for a card-only one.  Absent means on, so every
    store written before this existed keeps learning exactly as it did.
    """
    if not key:
        return True
    entry = store_get(load_store(store_path), key)
    if entry is None:
        cstore = load_cards(card_store_path(store_path))
        entry = next((e for e in cstore.get("channels", [])
                      if key in e.get("keys", [])), None)
    return entry is None or entry.get("learn", True) is not False


def channel_label(key, store_path=LOGO_STORE):
    """The name to show the user for a channel, rather than its lookup key.

    A Jellyfin recording identifies its channel only by service id, so the
    key learning works with is "sid:17664" - which is Channel 4 HD, but only
    to someone who has memorised the numbers.  When the user has paired the
    id with the name in Remembered logos, the entry knows both, and the name
    is what every message should say.  An unpaired id has no name to give,
    so the key itself is returned.
    """
    if not key:
        return key
    entry = store_get(load_store(store_path), key)
    if entry is None:
        cstore = load_cards(card_store_path(store_path))
        entry = next((e for e in cstore.get("channels", [])
                      if key in e.get("keys", [])), None)
    name = store_display_name(entry) if entry else ""
    if name:
        return name
    # A channel with no logo and no ident - BBC Three, say - is paired with
    # its name only in the no-adverts and end-padding stores, where the
    # Adverts column of Remembered logos files the pairing.  Without this
    # its learning message said "sid:17920" though the user had named it
    # (reported 2026-11-24).
    for path in (adfree_store_path(store_path), tail_store_path(store_path)):
        try:
            channels = load_adfree(path)["channels"]
        except Exception:
            continue
        primary = learned_key(channels, key, store_path)
        if primary not in channels:
            continue
        for other in learned_keys(channels, primary):
            if other and not other.startswith("sid:"):
                return other
    return key


# --- programme markers (item 1z) --------------------------------------------
#
# Many channels show the same frame near the start or end of every programme -
# Film4's sponsor card, Sky Mix's continuity, ITV's blue end board - but a
# second or several away from where the user cuts.  Learned from corrected
# projects, a marker cannot place an edge by itself; what it can do is REFINE
# the edge today's detection already placed: the sighting nearest that edge
# predicts where the programme really starts or ends, and the edge snaps to
# the strongest black/silence there.  Measured leave-one-out on the corpus
# (dev/scripts/programme-edge-snap.py, 2026-10-02): programme edges within
# 2 s rose from 25 of 67 to 37, none worse - Film4, Channel 4, U&Dave's tails,
# ITV1 HD and Sky Mix gained.
#
# It only REFINES: an edge today's detection did not place is left alone.  A
# recording that starts straight into the programme (tptv3) would otherwise
# risk a lead-in invented from a marker seen at a break.  It costs no decode -
# the card frames are already decoded for edge cards - and under 0.1 s of
# arithmetic per recording.

MARKER_WINDOW = 6.0        # seconds either side of an edge a marker comes from
MARKER_CLEAR = 15.0        # a marker frame must be this far from the programme
MARKER_DARK = 24.0         # mean level below this is black, never a marker
MARKER_SEARCH = 30.0       # a sighting must predict an edge this near today's
# ...or this near, when the move can only KEEP more programme - a lead-in
# ending earlier, a tail starting later.  On a LEGEND series the logo is too
# faint to see for the first minute or so of the episode, so the lead-in ran
# 88 s into it (S02E18, 2026-10-15); the start marker predicted the start
# within 2 s and was thrown away for being more than 30 s off.  30 s stays
# the limit for a move that would cut more: widening it both ways would let
# Rewind TV's one wrong sighting through (run 41).  240 s, not the 120 s
# first tried: a Great! Action episode's cold open put its prediction 171 s
# from today's edge (start +165 s -> -5.3 s at 240); lead-ins are only
# looked for within MARKER_HEAD_REACH (360 s) anyway.
#
# START side only.  At 240 s on the tail too, corpus run 54 moved tptv's
# tail start 190 s LATER onto a wrong end-marker sighting (+10 s -> +201 s
# of continuity kept), and a Great! Action episode's end markers predicted
# 212 s off its real end - end markers recur in the continuity after a
# programme, so a far sighting there is not to be trusted.  At 120 s on
# both sides run 52 changed no tail at all, so ends keep MARKER_SEARCH.
MARKER_SEARCH_KEEP = 240.0
MARKER_SNAP = 3.0          # snap to black/silence within this of the prediction
MARKER_RUN_GAP = 1.0       # sightings this close together are one sighting
MARKER_EDGE_NEAR = 5.0     # a CORRECTED cut this near the file's end is padding
# Where today's DETECTION put the padding.  Run 41 found refine_edge() leaves
# a trim's outer edge several seconds in (tails stopped 7-16 s short of the
# end) and that lead-ins are often FRAGMENTED, their inner break starting
# 98-334 s in - the first version demanded within 5 s and skipped them all.
# Across that run every break starting in the first 334 s was lead-in, and
# the earliest genuine first break started at 852 s (skymix2): so a break
# starting within 6 minutes is lead-in, and the latest-ending such break
# holds its inner edge, as score() measures it.  Tails were NOT clean - a
# genuine late break ended 1179 s from the end where legend's tail ended
# 1190 s from it - so only a last break reaching within a minute of the end
# counts, and a tail cut short further in is left as it is.
#
# 360 s rests on ONE user's corpus, every recording padded 3 minutes before.
# A recording WITHOUT padding can have a genuine break that early - a cold
# open and a break three minutes in is common on imported series.  So it is
# only a ceiling: each project records where its programme really started,
# and a break is lead-in only if it starts no later than the channel's
# latest learned programme start plus MARKER_HEAD_MARGIN.  A user who never
# pads never trims a lead-in, so learns no start markers and this never
# touches their recordings; one who pads sets the reach from his own cuts.
MARKER_HEAD_REACH = 360.0
MARKER_HEAD_MARGIN = 60.0
MARKER_TAIL_REACH = 60.0
# Where nothing else placed a lead-in or a tail, the markers may place one
# themselves - a channel with no adverts (BBC Three) has no logo learned and
# no break to refine, and its recordings carry no EPG, so before this the
# padding at both ends was never trimmed (2026-10-28).  The lead-in is looked
# for up to the channel's learned programme starts plus MARKER_HEAD_MARGIN,
# as above; the tail within this of the end.  Placed from the sighting that
# cuts LEAST - the earliest start,
# the latest end - since end markers recur in the continuity after a
# programme and a doubtful placement should keep programme, not cut it.
MARKER_TAIL_PLACE = 1200.0
# Every frame of the 6 s window, as the measurement used.  The first version
# kept the first six ONSETS - the end of the window FURTHEST from the cut -
# and so threw away markers sitting 1.5-4.6 s from it: U&Dave's end marker at
# about -2 s went, and u&dave3's tail found no sighting at all (run 41).
MARKER_PER_PLACE = 12      # onsets kept per place per project
MARKER_PROJECTS_MAX = 6    # projects a channel keeps; the oldest goes first
MARKER_STORE_VERSION = 1
# place: (edge, window start, window end) relative to that edge
MARKER_PLACES = {
    "before-start": ("start", -MARKER_WINDOW, 0.0),
    "after-start": ("start", 0.0, MARKER_WINDOW),
    "before-end": ("end", -MARKER_WINDOW, 0.0),
    "after-end": ("end", 0.0, MARKER_WINDOW),
}


def marker_store_path(logo_store_path=LOGO_STORE):
    """The marker store beside a logo store, named as card_store_path()."""
    folder, name = os.path.split(logo_store_path)
    if "logos" in name:
        name = name.replace("logos", "markers")
    else:
        root, ext = os.path.splitext(name)
        name = root + "-markers" + (ext or ".json")
    return os.path.join(folder, name)


def load_markers(path):
    """The marker store; a missing or unreadable file is an empty one."""
    # A missing file is simply empty.  One that is THERE but will not read
    # is kept aside first, as the logo store is: the next learn would save
    # over it, and the channels it held must not vanish without a trace
    # (code scan, 2026-11-13).
    try:
        with open(path, encoding="utf-8") as fh:
            raw = json.load(fh)
        if isinstance(raw, dict) and isinstance(raw.get("channels"), list):
            return raw
        _set_aside_unreadable(path)
    except FileNotFoundError:
        pass
    except (OSError, ValueError):
        _set_aside_unreadable(path)
    return {"version": MARKER_STORE_VERSION, "channels": []}


def save_markers(store, path):
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    store.setdefault("version", MARKER_STORE_VERSION)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(store, fh, indent=1)
    os.replace(tmp, path)


def _fp_encode(fp):
    """A card frame as compact text: its bytes, base64.  A JSON list of 432
    numbers would make each project's markers several times the size."""
    arr = np.clip(np.rint(np.asarray(fp, dtype=np.float32)), 0, 255)
    return base64.b64encode(arr.astype(np.uint8).tobytes()).decode("ascii")


def _fp_decode(text):
    raw = np.frombuffer(base64.b64decode(text), dtype=np.uint8)
    return raw.astype(np.float32).reshape(CARD_H, CARD_W, 3)


def markers_get(store, key):
    """The projects a channel has learned markers from, oldest first."""
    for entry in store.get("channels", []):
        if key in entry.get("keys", []):
            return list(entry.get("projects", []))
    return []


def markers_set(store, key, projects):
    channels = store.setdefault("channels", [])
    for entry in channels:
        if key in entry.get("keys", []):
            entry["projects"] = projects
            return
    channels.append({"keys": [key], "projects": projects})


def channel_markers(marker_store, logo_store, key):
    """Marker projects for a channel under ANY of its names - the same
    aliasing channel_cards() does, through the logo store's pairings."""
    entry = store_get(logo_store, key)
    keys = list(entry.get("keys", [])) if entry else []
    if key not in keys:
        keys.insert(0, key)
    held, seen = [], set()
    for k in keys:
        for project in markers_get(marker_store, k):
            name = project.get("project")
            if name not in seen:
                seen.add(name)
                held.append(project)
    return held


def add_marker_project(held, learned, project):
    """File one project's markers, replacing an earlier learn of the same
    project rather than counting it twice, and keeping the newest few."""
    held = [p for p in held if p.get("project") != project]
    held.append(dict(learned, project=project))
    return held[-MARKER_PROJECTS_MAX:]


def _programme_edges(cuts, end):
    """The corrected programme's start and end, where the cuts trim padding."""
    edges = {}
    cuts = sorted(cuts)
    if cuts and cuts[0][0] <= MARKER_EDGE_NEAR:
        edges["start"] = cuts[0][1]
    if cuts and cuts[-1][1] >= end - MARKER_EDGE_NEAR:
        edges["end"] = cuts[-1][0]
    return edges


def learn_programme_markers(cards, times, cuts):
    """The frames marking this corrected programme's edges, or None.

    For each place either side of each edge: the frames that are not black
    and that the programme itself never comes near - a frame the programme
    also shows cannot mark its edge.  Only the ONSET of each run of identical
    frames is kept, with its offset from the cut: a card is many identical
    frames, and its first one is what a sighting is lined up with.
    """
    if cards is None or not len(times):
        return None
    cards = np.asarray(cards, dtype=np.float32)
    edges = _programme_edges(cuts, float(times[-1]))
    if not edges:
        return None
    body = np.ones(len(times), dtype=bool)
    for a, b in cuts:
        body &= ~((times >= a - 1.0) & (times <= b + 1.0))
    for e in edges.values():
        body &= ~((times >= e - MARKER_WINDOW) & (times < e + MARKER_WINDOW))
    flat_body = cards[body].reshape(int(body.sum()), -1) if body.any() else None
    places = {}
    for place, (side, lo, hi) in MARKER_PLACES.items():
        if side not in edges:
            continue
        edge = edges[side]
        idx = np.where((times >= edge + lo) & (times < edge + hi))[0]
        kept = []
        last = None
        for i in idx:
            fp = cards[i]
            if float(fp.mean()) < MARKER_DARK:
                last = None
                continue
            if flat_body is not None and float(
                    np.abs(flat_body - fp.reshape(-1)).mean(axis=1).min()
            ) <= MARKER_CLEAR:
                last = None
                continue
            if last is not None and float(np.abs(fp - last).mean()) < CARD_MATCH:
                continue                       # the same frame again: not an onset
            last = fp
            kept.append({"fp": _fp_encode(fp),
                         "offset": round(float(times[i] - edge), 2)})
            if len(kept) >= MARKER_PER_PLACE:
                break
        if kept:
            places[place] = kept
    if not places:
        return None
    learned = {"places": places}
    if "start" in edges:
        # Where this programme really started - see MARKER_HEAD_MARGIN.
        learned["start"] = round(float(edges["start"]), 2)
    return learned


def place_programme_markers(breaks, cards, times, projects, events, duration,
                            report, exclude=None):
    """Refine the lead-in's and the tail's inner edges from learned markers.

    `breaks` holds today's placement; the lead-in is a break from the start
    of the file and the tail one to its end.  For each, the marker sightings
    near today's edge each predict an edge (sighting onset minus the median
    learned onset offset); the prediction nearest today's edge is taken if it
    is within MARKER_SEARCH of it, and snapped to the strongest black/silence
    within MARKER_SNAP, weighed against distance as refine_edge() does.

    `exclude` names a project whose markers must not be used - the recording
    being scanned.  A corpus run scans recordings whose own corrections are in
    the store; matching a recording against itself would line up perfectly
    and report a result far better than the truth.

    Returns (breaks, number of edges moved).
    """
    projects = [p for p in projects if p.get("project") != exclude]
    if not projects or cards is None or not len(times):
        return breaks, 0
    cards = np.asarray(cards, dtype=np.float32)
    breaks = sorted(tuple(b) for b in breaks)
    end = float(duration or times[-1])
    # Which break holds each padding edge - see MARKER_HEAD_REACH.  The
    # reach comes from this channel's own learned programme starts where the
    # projects record them, never beyond the ceiling.
    starts = [float(p["start"]) for p in projects if p.get("start") is not None]
    reach = (min(MARKER_HEAD_REACH, max(starts) + MARKER_HEAD_MARGIN)
             if starts else MARKER_HEAD_REACH)
    heads = [i for i, b in enumerate(breaks) if b[0] <= reach]
    head_i = max(heads, key=lambda i: breaks[i][1]) if heads else None
    tail_i = (len(breaks) - 1
              if breaks and end - breaks[-1][1] <= MARKER_TAIL_REACH else None)
    # A side nothing placed: the markers may place it - MARKER_TAIL_PLACE.
    # A lead-in only where projects say where this channel's programmes
    # start, which a user who never pads never teaches.
    place_new = {}
    if head_i is None and starts:
        place_new["start"] = (0.0, reach)
    if tail_i is None:
        place_new["end"] = (max(0.0, end - MARKER_TAIL_PLACE), end)
    if head_i is not None and head_i == tail_i:
        # One break from the start to the end: no programme between them.
        report.append("programme edges: one break covers the recording - "
                      "unchanged")
        return breaks, 0
    moved = 0
    for side in ("start", "end"):
        index = head_i if side == "start" else tail_i
        if index is None and side not in place_new:
            report.append(f"programme {side}: no "
                          f"{'lead-in' if side == 'start' else 'tail'} "
                          f"placed - unchanged")
            continue
        if index is None:
            win_lo, win_hi = place_new[side]
            today = (win_lo + win_hi) / 2
        else:
            today = breaks[index][1] if side == "start" else breaks[index][0]
        # One list of (fingerprint, offset) per stored project.
        sources = []
        for project in projects:
            src = [(_fp_decode(m["fp"]), float(m["offset"]))
                   for place, (pside, _lo, _hi) in MARKER_PLACES.items()
                   if pside == side
                   for m in project.get("places", {}).get(place, [])]
            if src:
                sources.append(src)
        if not sources:
            continue
        every = np.stack([fp.reshape(-1) for src in sources for fp, _ in src])
        if index is None:
            idx = np.where((times >= win_lo - MARKER_WINDOW)
                           & (times <= win_hi + MARKER_WINDOW))[0]
        else:
            reach = max(MARKER_SEARCH, MARKER_SEARCH_KEEP) + MARKER_WINDOW
            idx = np.where(np.abs(times - today) <= reach)[0]
        hit = [i for i in idx
               if float(np.abs(every - cards[i].reshape(-1)).mean(axis=1).min())
               < CARD_MATCH]
        runs = []
        for i in hit:
            if runs and times[i] - times[runs[-1][-1]] <= MARKER_RUN_GAP:
                runs[-1].append(i)
            else:
                runs.append([i])
        predictions = []
        for run in runs:
            first = cards[run[0]]
            onsets = []
            for src in sources:
                offs = [off for fp, off in src
                        if float(np.abs(fp - first).mean()) < CARD_MATCH]
                if offs:
                    onsets.append(min(offs))
            if onsets:
                predictions.append(float(times[run[0]] - np.median(onsets)))
        if index is None:
            moved += _place_new_edge(breaks, side, predictions, events,
                                     place_new[side], end, len(sources),
                                     report)
            continue
        def keeps(p):
            # Heads only - see MARKER_SEARCH_KEEP.
            return side == "start" and p < today
        near = [p for p in predictions
                if abs(p - today) <= MARKER_SEARCH
                or (keeps(p) and abs(p - today) <= MARKER_SEARCH_KEEP)]
        if not near:
            report.append(f"programme {side}: no marker sighting within "
                          f"{MARKER_SEARCH:.0f}s of {today:.1f}s (or "
                          f"{MARKER_SEARCH_KEEP:.0f}s keeping more) - "
                          f"unchanged")
            continue
        predicted = min(near, key=lambda p: abs(p - today))
        snaps = [(m, sc) for m, sc in events if abs(m - predicted) <= MARKER_SNAP]
        edge = (max(snaps, key=lambda ms: ms[1] - EDGE_DISTANCE_COST
                    * abs(ms[0] - predicted))[0] if snaps else predicted)
        # Never across a neighbouring break, never inside out.
        a, b = breaks[index]
        if side == "start":
            limit = breaks[index + 1][0] if index + 1 < len(breaks) else end
            if not (a < edge < limit):
                report.append(f"programme start: {edge:.1f}s would cross a "
                              f"neighbouring break - unchanged")
                continue
            breaks[index] = (a, edge)
        else:
            limit = breaks[index - 1][1] if index > 0 else 0.0
            if not (limit < edge < b):
                report.append(f"programme end: {edge:.1f}s would cross a "
                              f"neighbouring break - unchanged")
                continue
            breaks[index] = (edge, b)
        moved += 1
        report.append(f"programme {side}: {today:.1f}s -> {edge:.1f}s "
                      f"(marker predicted {predicted:.1f}s, "
                      f"{len(sources)} project(s))")
    return breaks, moved


def _place_new_edge(breaks, side, predictions, events, window, end,
                    n_projects, report):
    """Add a lead-in or tail the markers found where nothing else had one.

    See MARKER_TAIL_PLACE.  Edits `breaks` in place; returns 1 if it did.
    """
    win_lo, win_hi = window
    inside = [p for p in predictions if win_lo < p < win_hi]
    if not inside:
        report.append(f"programme {side}: nothing placed, and no marker "
                      f"sighting to place one - unchanged")
        return 0
    # The reading that cuts least.
    predicted = min(inside) if side == "start" else max(inside)
    # Snapped to black or silence where there is one, as a refined edge
    # is; otherwise the prediction itself.  Requiring one was tried first and
    # threw away five good readings of ten on BBC Three - its programmes
    # often start straight out of the continuity - every one within 6 s of
    # the real edge and on the side that keeps programme (leave-one-out,
    # 2026-10-28, dev/logs/bbc3-loo).
    snaps = [(m, sc) for m, sc in events if abs(m - predicted) <= MARKER_SNAP]
    edge = (max(snaps, key=lambda ms: ms[1] - EDGE_DISTANCE_COST
                * abs(ms[0] - predicted))[0] if snaps else predicted)
    if side == "start":
        if breaks and edge >= breaks[0][0]:
            report.append(f"programme start: {edge:.1f}s would cross a "
                          f"break - not placed")
            return 0
        breaks.insert(0, (0.0, edge))
    else:
        if breaks and edge <= breaks[-1][1]:
            report.append(f"programme end: {edge:.1f}s would cross a "
                          f"break - not placed")
            return 0
        breaks.append((edge, end))
    report.append(f"programme {side}: placed at {edge:.1f}s where nothing "
                  f"else had (marker predicted {predicted:.1f}s, "
                  f"{n_projects} project(s))")
    return 1


def cards_set(store, key, cards):
    channels = store.setdefault("channels", [])
    for entry in channels:
        if key in entry.get("keys", []):
            entry["cards"] = list(cards)
            return store
    channels.append({"keys": [key], "cards": list(cards)})
    return store


def card_distances(frames, fingerprint):
    """Mean absolute difference of each card frame from a fingerprint."""
    diff = np.abs(np.asarray(frames, dtype=np.float32)
                  - np.asarray(fingerprint, dtype=np.float32))
    return diff.reshape(len(diff), -1).mean(axis=1)


def _offset_side(offsets):
    """Median and spread of one side's offsets, or None with none to go on."""
    if not offsets:
        return None
    return {"offset": round(float(np.median(offsets)), 3),
            "spread": round(float(max(offsets) - min(offsets)), 3),
            "n": len(offsets)}


def learn_edge_card(cards, times, cuts, report):
    """Learn a channel's edge card from a corrected project, or None.

    Tries every frame just inside every middle break's edges as a
    fingerprint, keeps the one that matches at the most break edges, and
    accepts it only if it matches
    at max(3, half the edges) AND the kept programme never comes within
    CARD_CLEAR of it - the rule that rejects a "card" which is really black
    or a colour the programmes also show.  Then measures, separately for
    break starts and ends, where the card sits relative to the cut: Film4's
    sits on it, ITV1's a steady second inside.
    """
    t = np.asarray(times)
    frames = np.asarray(cards, dtype=np.float32)
    end = float(t[-1]) if len(t) else 0.0
    middle = [(a, b) for a, b in cuts if a > 5.0 and b < end - 5.0]
    if len(middle) < 2:
        report.append("edge card: fewer than two breaks in the middle of "
                      "the recording")
        return None

    def window(a, b):
        return np.where((t >= a) & (t < b))[0]

    edges = []
    for a, b in middle:
        edges.append(window(a, a + CARD_EDGE_WINDOW))
        edges.append(window(b - CARD_EDGE_WINDOW, b))

    # Every single frame near every break edge, on both sides, is tried as
    # the fingerprint.  Taking a fixed window just after each break's start
    # assumed the card begins ON the cut, as Film4's does; ITV1's begins a
    # second inside, so that window mixed adverts into the fingerprint and
    # it matched too few edges - and ITV1's cards are often at break ENDS
    # only.  The frame matching the most edges wins (ties to the closer
    # match), and its matches are averaged into the final fingerprint.
    candidates = [i for e in edges for i in e]
    if not candidates:
        report.append("edge card: no frames at the break edges")
        return None
    best = None
    for i in candidates:
        probe = frames[i]
        hits = []
        for e in edges:
            if len(e):
                d = card_distances(frames[e], probe)
                j = int(np.argmin(d))
                if d[j] < CARD_MATCH:
                    hits.append((e[j], float(d[j])))
        score = (len(hits), -sum(d for _j, d in hits))
        if best is None or score > best[0]:
            best = (score, hits)
    (matched, _closeness), hits = best
    if not hits:
        report.append(f"edge card: none - no frame matched at more than "
                      f"one break edge")
        return None
    fp = frames[[j for j, _d in hits]].mean(axis=0)

    programme = np.ones(len(t), dtype=bool)
    for a, b in cuts:
        programme &= ~((t >= a - CARD_EDGE_MARGIN) & (t <= b + CARD_EDGE_MARGIN))
    clearance = (float(card_distances(frames[programme], fp).min())
                 if programme.any() else float("inf"))

    needed = max(3, len(edges) // 2)
    if matched < needed:
        report.append(f"edge card: none - the best candidate matched "
                      f"{matched} of {len(edges)} break edges, needs {needed}")
        return None
    if clearance <= CARD_CLEAR:
        report.append(f"edge card: rejected - it matched {matched} of "
                      f"{len(edges)} break edges, but the programme comes "
                      f"within {clearance:.1f} of it, so it is not a card")
        return None

    step = 1.0 / FPS
    starts, ends = [], []
    for a, b in middle:
        near = window(a - CARD_OFFSET_REACH, a + CARD_EDGE_WINDOW)
        hit = near[card_distances(frames[near], fp) < CARD_MATCH]
        if len(hit):
            starts.append(float(t[hit[0]] - a))
        near = window(b - CARD_EDGE_WINDOW, b + CARD_OFFSET_REACH)
        hit = near[card_distances(frames[near], fp) < CARD_MATCH]
        if len(hit):
            ends.append(float(t[hit[-1]] + step - b))

    card = {
        "fingerprint": np.rint(fp).astype(int).tolist(),
        "edges": len(edges),
        "matched": int(matched),
        "clearance": round(clearance, 1),
        "start": _offset_side(starts),
        "end": _offset_side(ends),
    }

    def describe(side, name):
        if side is None:
            return f"{name}: not seen"
        where = ("on the cut" if abs(side["offset"]) <= step
                 else f"{side['offset']:+.1f}s from the cut")
        steady = ("steady" if side["spread"] <= CARD_SPREAD_MAX
                  else f"varies {side['spread']:.1f}s")
        return f"{name} {where}, {steady} ({side['n']})"

    report.append(f"edge card: matched {matched} of {len(edges)} break "
                  f"edges, programme no closer than {clearance:.1f}; "
                  f"{describe(card['start'], 'starts')}, "
                  f"{describe(card['end'], 'ends')}")
    return card


# How far a card may move a break's edge - and it is not symmetric.
#
# GROWING a break toward a card is safe at any reach: the card itself lies in
# the stretch being claimed, and a learned card never appears in programme
# (the rule it was learned by).  Run 37 needed more than 10 s for that: on
# film4-3 a break's end was found 14 s early, its closing ident out of reach.
#
# SHRINKING a break is not.  The stretch it hands back holds no card - but
# the lead-in and the tail are PADDING, trailers and continuity, which hold
# no card either.  "Not the card" is not "programme".  With a 30 s reach both
# ways, run 38 shrank three lead-in/tail breaks by 18.5, 25.0 and 29.9 s
# (itv1-3, itv4, rewindtv-2), leaving padding in; every shrink under 10 s in
# runs 37 and 38 was a correction (the largest 7.4 s, on Film4).  So a card
# may grow a break by up to CARD_REACH and shrink it by up to
# CARD_SHRINK_MAX, the ordinary refinement error it was built to correct.
#
# 60 s, not the 30 it was: on ITV2 (2026-10-11) the channel's ident sat at
# exactly the true start, 2103.5, but a ClearScore advert's white wordmark
# over the logo straight after it kept the logo "present", so the break was
# found at 2137.47 - 34 s late, just out of reach.  Run 48 (with cards and
# markers - runs 43-47 had neither) made exactly one move beyond 30 s in 37
# recordings, that one, to 2104.05 against a corrected 2103.48.  Growing is
# the safe direction (above), and the shortest programme stretch between
# breaks in the corpus is 388 s, so a 60 s reach cannot claim a neighbour.
CARD_REACH = 60.0
CARD_SHRINK_MAX = 10.0
CARD_SCENE_SNAP = 0.75    # a scene change this close marks the exact frame


def card_sightings(cards, times, held):
    """Every run of frames matching one of a channel's learned cards.

    Returns [(start, end, card)] in seconds, end exclusive at the analysis
    step, sorted by start.  A run is at least one analysis frame long.
    """
    t = np.asarray(times)
    if not held or len(t) == 0:
        return []
    frames = np.asarray(cards, dtype=np.float32)
    step = 1.0 / FPS
    runs = []
    for card in held:
        hit = card_distances(frames, card["fingerprint"]) < CARD_MATCH
        i, n = 0, len(hit)
        while i < n:
            if hit[i]:
                j = i
                while j + 1 < n and hit[j + 1]:
                    j += 1
                runs.append((float(t[i]), float(t[j]) + step, card))
                i = j + 1
            else:
                i += 1
    runs.sort(key=lambda r: r[0])
    return runs


def _snap_to_scene(when, scenes):
    """The scene change nearest `when`, if within CARD_SCENE_SNAP."""
    best = None
    for s in scenes:
        d = abs(s - when)
        if d <= CARD_SCENE_SNAP and (best is None or d < abs(best - when)):
            best = s
    return best if best is not None else when


CARD_EDGE_RUN = 2.0       # a card this long can open or close a break


def propose_card_breaks(sightings, existing, report):
    """Breaks found from a channel's card ALONE (item 1u, stage 3 part 2).

    For the case nothing else can see: a full-screen Film4 film has no logo,
    no picture-shape change, no black frames and no silence at its breaks -
    every technique proposes nothing - but each break opens and closes with
    the red ident, and the film never comes near it (43.9 on film4-4, against
    a match threshold of 8).

    A break is a card sighting of at least CARD_EDGE_RUN seconds followed,
    MIN_BREAK to MAX_BREAK later, by another; the last such sighting closes
    it.  The short idents INSIDE a break (1 s, after the sponsor card) can
    neither open nor close one.  Only cards whose starts AND ends are both
    steady may do this - the same test that lets a side place an edge - so
    ITV1's (often end-only) and Sky Mix's (unsteady starts) never do.  A break
    overlapping one already found is left to place_card_edges().  Edges are
    the sightings less the learned offsets; place_card_edges() then snaps
    them to the frame.
    """
    def steady(card):
        return all((card.get(side) or {}).get("spread", 99.0)
                   <= CARD_SPREAD_MAX for side in ("start", "end"))

    edge = [r for r in sightings
            if r[1] - r[0] >= CARD_EDGE_RUN and steady(r[2])]
    found = []
    i = 0
    while i < len(edge):
        opening = edge[i]
        closing = [r for r in edge[i + 1:]
                   if MIN_BREAK <= r[1] - opening[0] <= MAX_BREAK]
        if not closing:
            i += 1
            continue
        last = max(closing, key=lambda r: r[1])
        a = opening[0] - opening[2]["start"]["offset"]
        b = last[1] - last[2]["end"]["offset"]
        if not any(x < b and a < y for x, y in existing):
            found.append((a, b))
            report.append(f"card break: {a:.2f}-{b:.2f} ({b - a:.1f}s), "
                          f"opened and closed by the channel's card")
        i = edge.index(last) + 1
    return found


def place_card_edges(breaks, sightings, scenes, report):
    """Move each break's edges to where the channel's card puts them.

    For a break START, the EARLIEST sighting whose start is within CARD_REACH
    of it; for an END, the LATEST sighting whose end is.  Earliest and latest
    rather than nearest, because a break can hold the card more than once -
    Film4 shows its ident again, briefly, just after each sponsor card - and
    the break begins at its first card and ends at its last.  A side is only
    used when the card's learned offset for that side is steady (spread
    within CARD_SPREAD_MAX); the edge is the sighting less that offset,
    snapped to a scene change within CARD_SCENE_SNAP - the card begins and
    ends on a hard cut, which the full-rate scene detection has to the frame.

    Never lets a break shrink below MIN_BREAK_STRONG, turn inside out, or
    run into its neighbour; an edge that would is left where it was.
    """
    out = []
    moves = 0
    for k, (a, b) in enumerate(breaks):
        new_a, new_b = a, b
        starts = [r for r in sightings
                  if abs(r[0] - a) <= CARD_REACH
                  and (r[2].get("start") or {}).get("spread", 99.0)
                  <= CARD_SPREAD_MAX]
        if starts:
            first = min(starts, key=lambda r: r[0])
            new_a = _snap_to_scene(first[0] - first[2]["start"]["offset"],
                                   scenes)
        ends = [r for r in sightings
                if abs(r[1] - b) <= CARD_REACH
                and (r[2].get("end") or {}).get("spread", 99.0)
                <= CARD_SPREAD_MAX]
        if ends:
            last = max(ends, key=lambda r: r[1])
            new_b = _snap_to_scene(last[1] - last[2]["end"]["offset"],
                                   scenes)
        # Shrinking is limited to CARD_SHRINK_MAX; growing to CARD_REACH.
        if new_a - a > CARD_SHRINK_MAX:
            new_a = a
        if b - new_b > CARD_SHRINK_MAX:
            new_b = b
        prev_end = out[-1][1] if out else 0.0
        next_start = breaks[k + 1][0] if k + 1 < len(breaks) else float("inf")
        if new_a < prev_end or new_b - new_a < MIN_BREAK_STRONG:
            new_a = a
        if new_b > next_start or new_b - new_a < MIN_BREAK_STRONG:
            new_b = b
        if new_a != a or new_b != b:
            moves += (new_a != a) + (new_b != b)
            report.append(f"card edges: break {a:.2f}-{b:.2f} -> "
                          f"{new_a:.2f}-{new_b:.2f} "
                          f"(start {new_a - a:+.2f}s, end {new_b - b:+.2f}s)")
        out.append((new_a, new_b))
    return out, moves


def add_card(existing, card, project=""):
    """A channel's card list with `card` added.

    A card matching one already held replaces it - the same ident relearned
    from a newer project - so the list holds DIFFERENT cards, up to
    CARD_HISTORY_MAX, oldest dropped first.
    """
    card = dict(card)
    if project:
        card["learned_from"] = project
    kept = [c for c in existing
            if card_distances(np.asarray([c["fingerprint"]], dtype=np.float32),
                              card["fingerprint"])[0] >= CARD_MATCH]
    kept.append(card)
    return kept[-CARD_HISTORY_MAX:]


# ---------------------------------------------------------------------------
# Scoring against a hand-corrected project
# ---------------------------------------------------------------------------

# A leap in the recording's clock longer than this is closed up, as smartcut
# closes it when cutting (smartcut.smart_cut.CLOCK_JUMP_MIN_SECONDS).
CLOCK_LEAP_MIN = 60.0


def clock_leaps(video):
    """Forward leaps in the recording's video clock: [(analysis, source, amount)].

    Chalkline's own timeline has no leaps in it - its frames are counted
    (np.arange(n) / FPS) and ffmpeg closes a transport stream's timestamp
    jumps in the black, scene and silence events too.  Snipwright's timeline
    keeps them: a frame's seconds are its own timestamp, so a project's cut
    times and the times the editor turns back into frames are on the
    recording's clock.  A Tvheadend recording of ITV2 leapt 50,663 s at
    4:37; learning from it compared the corrected cuts, 14 hours out after
    the leap, with what it had measured, and reported a logo that "does not
    fit at all" (2026-10-21).  `analysis` and `source` are where each leap
    happens on the two timelines, in seconds from the first picture; `amount`
    is the gap less one ordinary frame step.  Empty for an ordinary
    recording, which then converts to exactly itself.
    """
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "quiet", "-select_streams", "v:0",
             "-show_entries", "packet=pts_time", "-of", "csv=p=0", video],
            capture_output=True, text=True, timeout=300,
        ).stdout
    except Exception:
        return []
    pts = []
    for line in out.split():
        try:
            pts.append(float(line.strip(",")))
        except ValueError:
            continue
    if len(pts) < 3:
        return []
    pts = np.sort(np.asarray(pts))
    steps = np.diff(pts)
    big = np.nonzero(steps > CLOCK_LEAP_MIN)[0]
    if not len(big):
        return []
    usual = float(np.median(steps))
    leaps, closed = [], 0.0
    for i in big:
        source = float(pts[i] - pts[0])
        amount = float(steps[i]) - usual
        leaps.append((source - closed, source, amount))
        closed += amount
    return leaps


def to_source_time(t, leaps):
    """A time on Chalkline's timeline, on the recording's own clock."""
    return t + sum(a for ap, _sp, a in leaps if t > ap)


def to_analysis_time(t, leaps):
    """A time on the recording's own clock, on Chalkline's timeline.  A time
    inside a leap's gap - where nothing is shown - lands on the leap."""
    closed = 0.0
    for ap, sp, a in leaps:
        if t >= sp + a:
            closed += a
        elif t > sp:
            return ap
    return t - closed


def project_cuts(path, video=None):
    """parse_vprj(), on Chalkline's timeline: a recording whose clock leaps
    has its cuts and duration moved across the leaps (see clock_leaps).
    Without `video`, or with no leaps, exactly parse_vprj()."""
    cuts, duration = parse_vprj(path)
    if video is None:
        return cuts, duration
    leaps = clock_leaps(video)
    if not leaps:
        return cuts, duration
    cuts = [(to_analysis_time(a, leaps), to_analysis_time(b, leaps))
            for a, b in cuts]
    return cuts, to_analysis_time(duration, leaps)


def parse_vprj(path):
    """Cuts in seconds, and the recording's duration, from a project.

    Named for the .vprj it was written for; it also reads Snipwright's own
    .swproj, which carries the same two things - so logo learning, the
    batch scoring and `--learn-logo` work whichever format the user saves.
    """
    if str(path).lower().endswith(".swproj"):
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
            cuts = sorted(
                (max(0.0, float(c.get("start", 0))), float(c.get("end", 0)))
                for c in data.get("cuts") or [] if isinstance(c, dict))
            source = data.get("source") or {}
            return cuts, float(source.get("duration") or 0.0)
        except (OSError, ValueError, TypeError):
            return [], 0.0
    text = open(path, encoding="utf-8", errors="replace").read()
    cuts = []
    for m in re.finditer(r"<[Cc]ut\b[^>]*>(.*?)</[Cc]ut>", text, re.S):
        a = re.search(r"CutTimeStart>(\d+)", m.group(1))
        b = re.search(r"CutTimeEnd>(\d+)", m.group(1))
        if a and b:
            cuts.append((int(a.group(1)) / 1e7, int(b.group(1)) / 1e7))
    m = re.search(r"<Duration>(\d+)</Duration>", text)
    duration = int(m.group(1)) / 1e7 if m else 0.0
    return sorted(cuts), duration


def split_truth(cuts, duration):
    """Separate real advert breaks from the recording padding.

    The PVRs pad by about three minutes at the start and ten at the end, so
    the first and last cuts are almost always that padding rather than
    adverts.  Counting them as missed detections makes any detector look
    terrible, which has already cost one round of work.
    """
    if not cuts:
        return [], []
    duration = max(duration, max(b for _a, b in cuts))
    padding, adverts = [], []
    for a, b in cuts:
        if a <= PADDING_TOLERANCE or b >= duration - PADDING_TOLERANCE:
            padding.append((a, b))
        else:
            adverts.append((a, b))
    return adverts, padding


def _padding_edges(found, padding, duration):
    """How accurately the head and tail trims were placed.

    `score()` deliberately excludes padding from found/false - counting the
    PVR's three-minute head and ten-minute tail as missed breaks makes any
    detector look terrible, and that exclusion is load-bearing.  But it also
    meant trim accuracy was never measured AT ALL, on any recording, in any
    batch run.  A whole class of defect was invisible: the U&Dave infomercial
    that two rounds of work have targeted lives entirely in the head trim, and
    the polarity gate's one clear success - taking u&dave2 from 121 seconds
    short to 0.26 - did not move a single number in the summary.

    Only the INNER edge of each padding region is scored.  A head trim runs
    from 0, and a tail trim to the end of the recording; those outer edges are
    right by construction and scoring them would dilute the figure with two
    guaranteed zeros per recording.  What is worth knowing is where the trim
    STOPS at the head, and where it STARTS at the tail.

    A padding region with no bracket OVERLAPPING it counts as missed rather
    than as an error of zero, because "trimmed nothing" and "trimmed
    perfectly" are opposite outcomes and averaging them together would hide
    the worse one.

    Candidates are found by OVERLAP with the padding region, not by starting
    within PADDING_TOLERANCE of the recording's edge.  The first version of
    this did the latter and was badly wrong: refine_edge() snaps a bracket's
    outer edge to the nearest black frame or silence, which on a real
    recording is typically several seconds in - itv1-3 refined to 6.59,
    itv1-4 to 11.91, more4 to 14.83, itv4 to 19.58.  All four had their head
    trimmed correctly and all four were scored "never cut", which made the
    detector look as though it ignored padding on three quarters of the
    corpus when it does nothing of the kind.  The same tolerance was cutting
    off tails ending 7 to 35 seconds short.

    Overlap also keeps the case that matters most.  A bracket running from
    the recording's start straight through the padding and into the
    programme - 5star's 0.00 to 1988.74 against a true head of 389.20 - is
    not contained in the padding and would vanish under a containment test,
    taking the +1599.54 reading with it.  That reading is the only thing that
    showed the programme being destroyed, so it has to survive.
    """
    errors, missed, unswept = [], 0, []
    for a, b in padding:
        head = a <= PADDING_TOLERANCE
        tail = b >= duration - PADDING_TOLERANCE
        if head and tail:
            # One cut covering the whole recording - nothing was kept, so
            # there is no meaningful inner edge to measure.
            continue
        # Anything overlapping this padding region at all.
        over = [d for d in found if min(d[1], b) - max(d[0], a) > 0]
        if not over:
            missed += 1
            continue

        # The INNER EDGE and the LEFTOVER are two different questions, and
        # reporting one number for both was badly misleading.
        #
        # The inner edge is the boundary with the PROGRAMME, so it is the
        # bracket FURTHEST FROM the recording's edge that defines it: the
        # latest-ending bracket for a head, the earliest-starting one for a
        # tail.  Getting this backwards is what produced the misleading
        # figures - the tail was measured from the LATEST-ending bracket's
        # start, which is the inner edge only if the tail was cut in one
        # piece.  Cut in two, it reported the start of the SECOND fragment:
        # tptv-2 scored +781.94 when its trim actually begins 0.4s from
        # truth, itv1-3 +395.14 against a real +0.8, u&dave3 +391.67 against
        # +10.8.  Three conclusions were drawn from those figures and all
        # three were wrong - that tails are six times worse than heads, that
        # shape data would fix the worst of them, and that u&dave3 was beyond
        # reach.  None survived checking the brackets themselves.
        #
        # So measure the edge from the bracket nearest the programme, and
        # report what is LEFT INSIDE the padding separately.  A trim that is
        # accurate but fragmented now reads as accurate but fragmented.
        if head:
            edge_br = max(over, key=lambda d: d[1])
            errors.append(edge_br[1] - b)
            lo, hi = a, min(b, edge_br[1])
        else:
            edge_br = min(over, key=lambda d: d[0])
            errors.append(edge_br[0] - a)
            lo, hi = max(a, edge_br[0]), b

        # Padding this region still holds: the part between the recording's
        # edge and the inner edge that no bracket removes.
        left = max(0.0, hi - lo)
        for d in over:
            left -= max(0.0, min(d[1], hi) - max(d[0], lo))
        if left > PADDING_TOLERANCE:
            unswept.append(left)

    return errors, missed, unswept


def score(found, vprj, video=None):
    truth, duration = project_cuts(vprj, video)
    adverts, padding = split_truth(truth, duration)
    real = [d for d in found
            if not any(p[0] - PADDING_TOLERANCE <= d[0]
                       and d[1] <= p[1] + PADDING_TOLERANCE for p in padding)]
    matched, errors = 0, []
    used = set()
    for a, b in adverts:
        best, bi = None, None
        for i, (c, d) in enumerate(real):
            if i in used:
                continue
            overlap = min(b, d) - max(a, c)
            if overlap > 0.5 * (b - a) and (best is None or overlap > best):
                best, bi = overlap, i
        if bi is not None:
            used.add(bi)
            matched += 1
            errors += [real[bi][0] - a, real[bi][1] - b]
    within5 = sum(1 for e in errors if abs(e) <= 5.0)
    mean = sum(abs(e) for e in errors) / len(errors) if errors else 0.0
    # Measured against the FULL detected list, not `real`: the head and tail
    # brackets are precisely the ones `real` has just thrown away.
    pad_errors, pad_missed, pad_unswept = _padding_edges(
        found, padding, max(duration, max((b for _a, b in truth), default=0.0)))
    pad_mean = (sum(abs(e) for e in pad_errors) / len(pad_errors)
                if pad_errors else 0.0)
    return {
        "breaks": len(adverts), "found": matched,
        "false": len(real) - matched,
        "edges": len(errors), "within5": within5, "mean_error": mean,
        "errors": errors,
        "pad_edges": len(pad_errors),
        "pad_within5": sum(1 for e in pad_errors if abs(e) <= 5.0),
        "pad_mean_error": pad_mean,
        "pad_missed": pad_missed,
        "pad_errors": pad_errors,
        # Padding regions whose trim is FRAGMENTED - the edge is right but
        # material survives inside.  Reported apart from the edge error
        # because they are different faults with different fixes, and
        # conflating them produced three wrong conclusions in one session.
        "pad_unswept": pad_unswept,
        "pad_unswept_total": sum(pad_unswept),
    }


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------

def write_edl(breaks, path):
    with open(path, "w", encoding="utf-8") as fh:
        for a, b in breaks:
            fh.write(f"{a:.2f}\t{b:.2f}\t0\n")


def _write_vprj(path, video, breaks, duration, fps):
    """Write a genuine Snipwright/VideoReDo project selecting the detected
    breaks as cuts.

    Reuses save_vprj_from_cuts() from the application's own project code
    (src/project/vprj.py) rather than duplicating it - this is the same
    function the Watcher already calls with Comskip's output, and `breaks`
    is already exactly the (start, end) REMOVE regions in seconds it
    expects, no inversion needed.

    A recording with no detected breaks writes an empty <CutList>, which is
    not a special case: an empty cut list already means "the whole
    recording is one kept range" to load_vprj()'s own inversion, so nothing
    extra is needed here to get that behaviour - confirmed by reading
    _invert_ranges() directly rather than assumed.

    The path walks up TWO levels, not one.  This module used to sit in the
    repository root, where `dirname(__file__)/src` was correct; it now lives
    in src/repair/, where that would resolve to src/repair/src and the
    import would fail with nothing to explain why.  Harmless when Snipwright
    imports this normally - src is already on the path by then - and needed
    only when the file is run directly from the command line.
    """
    src_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if src_dir not in sys.path:
        sys.path.insert(0, src_dir)
    from project.vprj import save_vprj_from_cuts
    save_vprj_from_cuts(path, video, breaks, duration, fps)


# ---------------------------------------------------------------------------
# Running Chalkline from the application
# ---------------------------------------------------------------------------

# Chalkline's passes, in the order they run, so a per-pass percentage can be
# reported the way ComskipWorker reports Comskip's re-scans.
#
# A recording reports two passes or three, not always three: the sample
# aspect ratio pass only runs when the shape technique proposed nothing -
# see sar_brackets() - because it is the only technique with a decode pass of
# its own and it earns that on three recordings in eighteen.  Comskip is
# open-ended in the same way for its own reasons, so the caller already
# copes with not knowing the total in advance.
_PASS_NUMBERS = {
    "audio signals": 1,
    "video signals": 2,
    "sample aspect ratio": 3,
    # Not a pass over the recording: the analysis after them.  The window
    # names it rather than numbering it - see main._on_detect_progress.
    "working out the breaks": 4,
}


def run_chalkline(source_path, out_dir, progress_cb=None, cancel_cb=None,
                  store_path=LOGO_STORE, channel=None):
    """Detect breaks in source_path, writing an EDL into out_dir.

    Returns (edl_path, info).  `info` carries what the detector worked out
    along the way - which technique fired, whether a remembered logo was
    used, and `reason` when nothing was found - so the caller can say
    something more useful than "no breaks" if it wants to.

    progress_cb(percent, pass_number) is called as detection proceeds.  The
    percentage restarts at each pass, which is why the pass number is given
    alongside it rather than the caller being left to wonder why the bar
    went backwards.

    This lives here rather than in chalkline_worker.py because the Watcher
    calls it too, and watch/engine.py is deliberately free of Qt so it can
    be tested headlessly.  The worker adds the QThread around it; this
    function is the detection itself and imports nothing beyond the standard
    library and numpy, the same as the rest of this file.
    """
    if not os.path.isfile(source_path):
        raise ChalklineError("The recording could not be found.")

    last_pass = [1]

    def on_progress(pct, label):
        if progress_cb is None:
            return
        pass_no = _PASS_NUMBERS.get(label, last_pass[0])
        last_pass[0] = pass_no
        # Held below 100 so the bar only completes when the whole detection
        # does, not when the first of three passes finishes.
        progress_cb(int(max(0, min(99, pct))), pass_no)

    try:
        breaks, info = detect(
            source_path,
            verbose=False,
            store_path=store_path,
            channel_override=channel,
            progress_cb=on_progress,
            cancel_cb=cancel_cb,
        )
    except ChalklineError:
        raise
    except Exception as exc:
        # Anything else is a genuine fault rather than a cancellation, and
        # the caller should see it as a detector failure rather than a
        # traceback.
        raise ChalklineError(f"Advert detection failed:\n{exc}")

    if info.get("mask_fit") is not None:
        record_logo_fit(source_path, info["mask_fit"], store_path)

    # Back onto the recording's own clock, which is the one the editor
    # turns these times into frames with - see clock_leaps().
    leaps = clock_leaps(source_path)
    if leaps:
        breaks = [(to_source_time(a, leaps), to_source_time(b, leaps))
                  for a, b in breaks]
        info["clock_leaps"] = len(leaps)

    base = os.path.splitext(os.path.basename(source_path))[0]
    edl_path = os.path.join(out_dir, base + ".edl")
    try:
        write_edl(breaks, edl_path)
    except OSError as exc:
        raise ChalklineError(f"Could not write the detection result:\n{exc}")

    # An empty EDL is a real result, not a failure: it means the recording
    # has no advert breaks, which is the right answer for a BBC recording and
    # the one this detector is built to give rather than inventing something.
    # The caller's existing parser reads it as no cuts, which is correct.
    if progress_cb:
        progress_cb(100, last_pass[0])
    return edl_path, info


# ---------------------------------------------------------------------------
# Learning from a corrected project
# ---------------------------------------------------------------------------

# An edit has to look like a real one before anything is learned from it.
# The store is keyed on the channel, so one bad lesson poisons every future
# recording from that channel until it is deleted by hand - which makes a
# refusal to learn much cheaper than a wrong thing learned.
#
# The cuts are not trusted just because a human saved them.  A project saved
# halfway through an edit, or one where the user was trimming a single scene
# rather than removing adverts, is a perfectly ordinary thing to save and a
# useless thing to learn from.
MAX_ADVERT_FRACTION = 0.5


def check_learnable(cuts, duration):
    """Decide whether a saved project is fit to learn a logo from.

    Returns (breaks, reason).  `breaks` is the advert breaks with any
    recording padding removed, or None when the project should not be
    learned from at all - in which case `reason` says why, in a form fit for
    a log line.

    Padding is stripped where it exists and NOT required: see the note at the
    end of this function.  A recording made without it is perfectly
    learnable, and most PVRs do not pad by default.
    """
    if not cuts:
        return None, "the project has no cuts"

    adverts, _padding = split_truth(cuts, duration)
    if not adverts:
        return None, "the only cuts are the recording's own padding"

    # Every break must be a plausible length.  One bad break is enough to
    # reject the project: a break of the wrong length means the boundaries
    # are somewhere other than where this thinks they are, and learning
    # compares logo presence either side of exactly those boundaries.
    #
    # MIN_BREAK_STRONG, not MIN_BREAK: a channel that genuinely runs short
    # breaks - U&Dave's are 40 seconds - would otherwise have every
    # corrected project refused, and so could never improve the very mask
    # that lets those breaks be found in the first place.
    for a, b in adverts:
        length = b - a
        if length < MIN_BREAK_STRONG or length > MAX_BREAK:
            return None, (f"a {length:.0f}s cut is outside the "
                          f"{MIN_BREAK_STRONG:.0f}-{MAX_BREAK:.0f}s range a "
                          f"real advert break falls in")

    # A recording that is more advert than programme is not a recording, it
    # is a mistake - most likely an edit made against a different video, or
    # one where the kept and removed regions have ended up the wrong way
    # round.
    if duration > 0:
        removed = sum(b - a for a, b in adverts)
        if removed > duration * MAX_ADVERT_FRACTION:
            return None, (f"the cuts remove {removed / duration:.0%} of the "
                          f"recording, which is too much to be adverts")

    # NO padding requirement.  A recording without it is not suspect.
    #
    # This used to refuse any project where neither end was padded, on the
    # grounds that "both PVRs pad every recording" - meaning the two the
    # author uses, set up the way he sets them up.  All three PVRs the user
    # has run (Tvheadend, Plex, Jellyfin) offer pre- and post-episode padding
    # and NONE enable it by default, so anyone on default settings recorded
    # without it, cut their adverts, saved, and was told their raw recording
    # "looks like an already-cut file".  They could never teach Snipwright a
    # logo, and nothing said why in terms they could act on.
    #
    # The padding contributes nothing to what is learned in any case: this
    # function strips it and returns only the adverts, so a padded and an
    # unpadded edit of the same recording learn from the identical
    # boundaries.  It was a proxy for "this is a raw recording", and a wrong
    # one.
    #
    # The risk it was guarding is real - learning compares logo presence
    # either side of each boundary, so an ALREADY CUT file has joins rather
    # than transitions there and would teach nonsense.  The checks above
    # cover it far better than padding did, and they test the cuts rather
    # than the user's PVR settings: every break a plausible length, and under
    # half the recording removed.  A cut file would have to pass both while
    # still being a cut file.
    #
    # If a better test for "already cut" is ever wanted, look for it in the
    # video rather than in the cut list - a join leaves no logo transition,
    # which is the thing that actually matters here.

    return adverts, ""


def learn_from_project(video, vprj_path, store_path=LOGO_STORE, channel=None,
                       only_if_unknown=True, corrected=True, progress_cb=None,
                       cancel_cb=None, on_start=None):
    """Learn this channel's logo from a project the user has corrected.

    This is the same work `--learn-logo` does, in a form the editor can call
    when a project is saved.  The saved project is the ground truth: it says
    where the breaks really are, and the logo is learned by comparing what
    the corner looks like inside them against outside them.

    Only ever call this for an edit a person made.  Learning from an
    unattended detection would teach Chalkline from its own guesses, and a
    wrong mask is worse than no mask - the corner search that runs without
    one is at least honest about knowing nothing.

    Returns an info dict.  `learned` is the pixel count when a logo was
    stored; `skipped` says why nothing was learned when it wasn't, and is
    the ordinary outcome rather than an error - most projects cannot teach
    it anything, and that is fine.  Raises ChalklineError only for a genuine
    fault.

    `on_start(channel)` is called once every cheap guard has passed and the
    decode is about to begin - the only point at which this is known to be
    about to take minutes rather than milliseconds.  Everything before it
    costs an ffprobe, so a caller that announced the work any earlier would
    be announcing it for every save.

    A channel that already has a logo is no longer skipped: its masks are
    SCORED against this project (each was learned from another recording, so
    the test is fair) and the candidate learned here joins the history
    untested.  `corrected` says whether the saved cuts differ from what the
    detector proposed - False means the user agreed with it, which teaches a
    settled channel nothing and is not worth a decode.
    """
    info = {}
    if not os.path.isfile(video):
        raise ChalklineError("The recording could not be found.")
    if not os.path.isfile(vprj_path):
        raise ChalklineError("The saved project could not be found.")

    try:
        cuts, duration = project_cuts(vprj_path, video)
    except OSError as exc:
        raise ChalklineError(f"The saved project could not be read:\n{exc}")

    # What this edit says about the channel's adverts (see NO_ADVERTS_AFTER),
    # before any of the guards below can return: a project that teaches no
    # logo - every BBC one - is exactly the evidence wanted.  An edit with no
    # cuts at all says nothing either way.
    # Not for a channel the user has switched learning off for.
    early_key = channel or channel_key(video)
    if early_key and cuts and learning_enabled(early_key, store_path):
        _mid, _pad = split_truth(cuts, duration)
        was, _n = no_adverts(early_key, store_path)
        marked, clean = note_adverts_seen(early_key, video, bool(_mid),
                                          store_path)
        info["no_adverts"] = marked
        info["adfree_clean"] = clean
        info["channel"] = early_key
        # The end padding, from a recording the EPG could not have trimmed.
        try:
            src_dir = os.path.dirname(os.path.dirname(os.path.abspath(
                __file__)))
            if src_dir not in sys.path:
                sys.path.insert(0, src_dir)
            from repair.epg import has_present_following
            if not has_present_following(video):
                info["tails_held"] = note_end_padding(
                    early_key, video, cuts, duration, store_path)
        except Exception:
            pass
        if marked and not was:
            info["adfree_now"] = True
        elif was and not marked:
            info["adfree_cleared"] = True

    adverts, reason = check_learnable(cuts, duration)
    # Padding alone still teaches the edge card and the programme markers -
    # a channel with no adverts (BBC Three) has nothing else to learn from,
    # and skipping it left both ends of every recording untrimmed
    # (2026-10-28).  No logo is learned from it: see detect().
    markers_only = False
    if adverts is None:
        _adv, pad = split_truth(cuts, duration)
        if cuts and not _adv and pad:
            adverts, markers_only = [], True
        else:
            info["skipped"] = reason
            return info

    key = early_key
    if not key:
        # A file that has been through an encoder carries neither an SDT nor
        # a usable service id, so there is nothing to file the mask under.
        # See channel_key().
        info["skipped"] = "the recording does not say which channel it is from"
        return info
    info["channel"] = key
    # What to call it in messages: the name when the key is a service id the
    # user has paired with one.  `channel` stays the key - it is what the
    # stores are searched by.
    label = channel_label(key, store_path)
    info["label"] = label

    # Switched off by the user for this channel (item 1x).  Checked before
    # anything else about the channel, because skipping the decode is the
    # whole point - see learning_enabled().
    if not learning_enabled(key, store_path):
        info["skipped"] = (f"learning is switched off for {label} in "
                           f"Remembered logos")
        return info

    # Settled (see SETTLE_AFTER): skip the decode, except on every
    # RECHECK_EVERY-th corrected project.  Counted here, before the decode,
    # because skipping it is the point.
    # Whether to skip is decided by the logo's fit on this recording where
    # detection recorded one - see FIT_DROP_RATIO - and by the old schedule
    # where it did not.
    lstore = load_store(store_path)
    lentry = store_get(lstore, key)
    fit = recorded_fit(video, store_path)
    settle = dict((lentry or {}).get("settle") or {})
    fits = list(settle.get("fits", []))
    drops = list(settle.get("drops", []))
    dropped = fit_dropped(fit, fits)
    info["logo_fit"] = fit
    if lentry is not None and is_settled(lentry):
        streak, since = settle_state(lentry)
        since += 1
        if dropped is not None:
            drops = (drops + [bool(dropped)])[-FIT_DROPS_WINDOW:]
        # A fit joins the normal ones unless it is a drop - including while
        # the history is still too short to judge, or a channel settled
        # before fits were recorded would never build one.
        if fit is not None and not dropped:
            fits = (fits + [fit])[-FIT_HISTORY:]
        skip = (since < BACKSTOP_EVERY if dropped is False
                else since < RECHECK_EVERY if dropped is None
                else False)
        if dropped and sum(drops) >= FIT_DROPS_UNSETTLE:
            # The logo is failing more than once: learn on every save again
            # until it earns settled afresh.
            streak = 0
            info["unsettled"] = True
        settle.update(streak=streak, since=since, fits=fits, drops=drops)
        store_set(lstore, key, dict(lentry, settle=settle))
        save_store(lstore, store_path)
        if skip:
            if dropped is False:
                info["skipped"] = (
                    f"{label}'s logo is settled and read normally on this "
                    f"recording ({100 * fit:.0f}% of it, usually "
                    f"{100 * float(np.median(fits)):.0f}%) - nothing to learn")
            else:
                info["skipped"] = (
                    f"{label}'s logo is settled - confirmed by {streak} "
                    f"corrected projects in a row - so it is re-checked on "
                    f"every {RECHECK_EVERY}th; {RECHECK_EVERY - since} to go")
            info["settled"] = True
            return info
        info["recheck"] = True
        if dropped:
            info["fit_dropped"] = True
        # This recording's fit is accounted for above (a drop is never
        # added to the normal ones); the pass below must not add it again.
        fit = None

    # A channel that already has a logo used to stop here, so one poor edit
    # could not quietly undo a good mask.  It cannot now either: the masks
    # are scored against this project and a candidate only takes over on its
    # record, never on the recording it came from (see pick_active()).  What
    # is still worth avoiding is the decode itself, so a channel with
    # nothing left to decide is skipped.
    existing = store_get(load_store(store_path), key)
    if only_if_unknown and existing is not None:
        history = mask_history(existing)
        on = history[0]["record"].get("on", {}) if history else {}
        settled = (
            len(history) == 1
            and len(on) >= MASK_TRIALS_ENOUGH
            and all(r.get("fit", True) for r in on.values())
        )
        if settled and not corrected:
            info["skipped"] = (f"{label}'s logo is settled and this project "
                               f"agrees with what was proposed")
            return info

    # A programme segment starts where the head padding ends and where each
    # break ends - those are the moments the logo appears, which is what an
    # intermittent logo is found by.  Same derivation as the command line's.
    _adverts, padding = split_truth(cuts, duration)
    starts = [b for _a, b in adverts]
    starts += [b for a, b in padding if a <= PADDING_TOLERANCE]
    learn = {"starts": sorted(starts), "cuts": cuts, "breaks": adverts,
             "markers_only": markers_only}

    # Past every cheap check now, so this is about to be the expensive part.
    if on_start is not None:
        on_start(label)

    started = time.monotonic()
    try:
        _breaks, detected = detect(
            video,
            verbose=False,
            learn=learn,
            store_path=store_path,
            channel_override=key,
            progress_cb=progress_cb,
            cancel_cb=cancel_cb,
        )
    except ChalklineError:
        raise
    except Exception as exc:
        raise ChalklineError(f"Learning the channel logo failed:\n{exc}")

    # What the pass actually cost and what it looked at.  Learning runs the
    # whole of detect() - ffmpeg over the audio, a full decode, shape_track
    # and logo_track - before it ever reaches the mask, so a figure that
    # looks too fast for the recording's length means something was skipped
    # and is worth knowing about.  A user's log reporting 30 seconds for a
    # three-hour HD recording is what prompted this: without the length and
    # the elapsed time side by side there was no way to tell an unexpectedly
    # quick machine from a pass that never really ran.
    info["elapsed"] = time.monotonic() - started
    info["duration"] = detected.get("duration")
    info["fps"] = detected.get("fps")
    info["analysis_frames"] = detected.get("analysis_frames")
    info["analysis_expected"] = detected.get("analysis_expected")

    # Apply what the masks scored on this project.  detect() has already put
    # any candidate into the history (untested), so reload and record against
    # what is there now; the active mask is re-chosen as the records change.
    trials = detected.get("mask_trials") or []
    if trials:
        store = load_store(store_path)
        entry = store_get(store, key)
        if entry:
            before = mask_fields(entry)
            project = os.path.basename(video)
            for trial in trials:
                entry = record_result(entry, trial["mask"], trial["prog"],
                                      trial["false"], trial["fitted"],
                                      project=project,
                                      bright=trial.get("bright"))
            store_set(store, key, entry)
            save_store(store, store_path)
            info["trials"] = [
                {"count": t["mask"].get("count"), "prog": round(t["prog"], 3),
                 "false": t["false"], "fitted": t["fitted"]}
                for t in trials
            ]
            info["masks_held"] = len(mask_history(entry))
            info["active_count"] = entry.get("count")
            info["active_changed"] = not same_mask(before, entry)

            # Settling: did this pass confirm the mask in use?
            active_fit = any(same_mask(t["mask"], entry) and t["fitted"]
                             for t in trials)
            streak, _since = settle_state(entry)
            streak = streak + 1 if (active_fit and not info["active_changed"]) \
                else 0
            # The fit history and drops ride along - see FIT_DROP_RATIO.
            # Reread, since the settled check above may have just saved
            # them; this recording's fit joins the normal ones unless it
            # was a drop.
            settle = dict(entry.get("settle") or {})
            fits = list(settle.get("fits", []))
            if fit is not None and fit_dropped(fit, fits) is not True:
                fits = (fits + [fit])[-FIT_HISTORY:]
            settle.update(streak=streak, since=0, fits=fits)
            entry = dict(entry, settle=settle)
            store_set(store, key, entry)
            save_store(store, store_path)
            info["settle_streak"] = streak
            info["now_settled"] = streak == SETTLE_AFTER

    # An edge card, reported whatever became of the logo: Film4 learns a
    # card and no logo at all.  detect() has already filed it, in its own
    # store beside the logo store - see card_store_path().
    info["card_report"] = detected.get("card_report", [])
    if detected.get("card_learned") is not None:
        info["card"] = detected["card_learned"]
        info["cards_held"] = detected.get("cards_held", 1)
    # Programme markers (item 1z), likewise filed by detect() already.
    if detected.get("markers_learned"):
        info["markers_learned"] = detected["markers_learned"]
        info["marker_projects"] = detected.get("marker_projects", 1)

    info["report"] = detected.get("learn_report", [])
    if detected.get("learned"):
        info["learned"] = detected["learned"]
        info["kind"] = detected.get("learned_kind")
        info["contrast"] = detected.get("learned_contrast")
        # Whether the new mask is the one the channel will now use, or is
        # waiting behind a mask that has already proved itself.
        info["learned_active"] = bool(detected.get("learned_active"))
    else:
        # Which explanation is the useful one depends on how far it got.
        #
        # detect() sets `reason` for its own outcome, and that is the right
        # thing to report when it gave up BEFORE the mask was ever looked at
        # - "no analysis frames" being the case that mattered, where a
        # Windows decode never ran and the user was told their logo was not
        # clear enough.
        #
        # But "no technique proposed a break" is also a `reason`, and it is
        # set when detect ran to completion and simply found nothing.
        # Learning can have run perfectly well in that case and rejected the
        # mask on its own terms, and saying "no technique proposed a break"
        # then points at advert detection when the answer is in the logo.
        # The learn report existing is what tells the two apart: if
        # learn_mask() produced lines, it ran, and its verdict is the one to
        # give.
        if info["report"]:
            info["skipped"] = "no logo clear enough to remember"
        else:
            info["skipped"] = (detected.get("reason")
                               or "no logo clear enough to remember")
    return info


def main():
    ap = argparse.ArgumentParser(
        description="Detect advert breaks in a UK broadcast recording.")
    ap.add_argument("video")
    ap.add_argument("--score", help="hand-corrected .VPrj to score against")
    ap.add_argument("--edl", help="write the result as an EDL")
    ap.add_argument("--vprj", metavar="PATH",
                    help="write a Snipwright/VideoReDo project selecting "
                         "the detected breaks as cuts; a recording with no "
                         "breaks found correctly selects the whole video, "
                         "not an empty project")
    ap.add_argument("--keep", help="keep analysis frames in this directory")
    ap.add_argument("--learn-logo", metavar="VPRJ",
                    help="learn this channel's logo from a hand-corrected "
                         "project and remember it")
    ap.add_argument("--logo-store", default=LOGO_STORE,
                    help=f"where remembered logos live (default {LOGO_STORE})")
    ap.add_argument("--channel", metavar="NAME",
                    help="use this channel name instead of the one read from "
                         "the recording, for both learning and lookup; needed "
                         "when two PVRs key the same channel differently - "
                         "see channel_key()")
    ap.add_argument("--polarity-ab", action="store_true",
                    help="also report what the MASK_POLARITY_GATE setting "
                         "would have produced the other way round, derived "
                         "from the same decode; with --score both are "
                         "scored.  The reported breaks are unaffected - see "
                         "MASK_POLARITY_GATE")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    learn = None
    if args.learn_logo:
        cuts, vdur = project_cuts(args.learn_logo, args.video)
        adverts, padding = split_truth(cuts, vdur)
        # A programme segment starts where the head padding ends and where
        # each break ends - those are the moments the logo appears.
        starts = [b for _a, b in adverts]
        starts += [b for a, b in padding if a <= PADDING_TOLERANCE]
        learn = {"starts": sorted(starts), "cuts": cuts,
                 "breaks": adverts, "markers_only": not adverts}

    breaks, info = detect(args.video, args.verbose, args.keep, learn,
                          args.logo_store, args.channel,
                          polarity_ab=args.polarity_ab)

    if info.get("learned"):
        print(f"learned {info.get('learned_kind')} logo for "
              f"{info.get('channel')}: {info['learned']} pixels, "
              f"contrast {info.get('learned_contrast')}, "
              f"saved to {args.logo_store}")
    elif args.learn_logo:
        print("no logo could be learned from this recording")
        for line in info.get("learn_report", []):
            print(f"  {line}")

    if info.get("tail_swept"):
        print(f"tail swept to the end of the recording: "
              f"{info['tail_swept']:.1f}s of continuity after the last break "
              f"trimmed as padding")
    if info.get("mask_unfit") is not None:
        print(f"remembered {info.get('mask_pixels')}px {info.get('mask_kind')} "
              f"mask not used: it reads the logo in only "
              f"{100 * info['mask_unfit']:.1f}% of this recording")
    if info.get("mask_brackets"):
        print(f"remembered {info.get('mask_pixels')}px {info.get('mask_kind')} "
              f"mask supplied {info['mask_brackets']} brackets")
    if info.get("marks"):
        print(f"logo marks ({info.get('mask_pixels')}px mask, "
              f"{len(info['marks'])} appearances):")
        for a, b in info["marks"]:
            print(f"  logo {a:8.2f} - {b:8.2f}  ({b - a:5.1f}s)")
    print(f"technique: logo corner {info.get('logo_corner')} "
          f"cluster {info.get('logo_cluster')} "
          f"({info.get('logo_brackets')} brackets), "
          f"shape ({info.get('shape_brackets')} brackets), "
          f"sar ({info.get('sar_brackets', 0)} brackets), "
          f"anchors ({info.get('anchor_brackets', 0)} brackets), "
          f"coincidence ({info.get('coincidence_brackets', 0)} brackets)")
    if info.get("reason"):
        print(f"no breaks reported: {info['reason']}")
    for a, b in breaks:
        print(f"  break {a:8.2f} - {b:8.2f}  ({b - a:6.1f}s)")

    # Written out on the recording's own clock - see clock_leaps().  The
    # printout and the score above stay on Chalkline's.
    leaps = clock_leaps(args.video) if (args.edl or args.vprj) else []
    written = [(to_source_time(a, leaps), to_source_time(b, leaps))
               for a, b in breaks] if leaps else breaks

    if args.edl:
        write_edl(written, args.edl)

    if args.vprj:
        try:
            _write_vprj(args.vprj, args.video, written,
                        info.get("duration", 0.0), info.get("fps", 25.0))
            print(f"wrote project: {args.vprj}")
        except Exception as e:
            print(f"could not write .vprj: {e}", file=sys.stderr)

    def _report_score(found, label=None):
        r = score(found, args.score, args.video)
        tag = f"[{label}] " if label else ""
        print(f"  {tag}found {r['found']}/{r['breaks']}, "
              f"false {r['false']}, "
              f"{r['within5']}/{r['edges']} edges within 5s, "
              f"mean {r['mean_error']:.2f}s")
        if r["errors"]:
            print(f"  {tag}errors: " +
                  "  ".join(f"{e:+.2f}" for e in r["errors"]))
        # Head and tail trims, on their own line and never folded into the
        # figures above.  They are a different question - how much padding was
        # removed, not which breaks were found - and averaging the two would
        # let a good trim mask a missed break or the reverse.
        if r["pad_edges"] or r["pad_missed"]:
            miss = (f", {r['pad_missed']} not trimmed"
                    if r["pad_missed"] else "")
            left = (f", {len(r['pad_unswept'])} fragmented "
                    f"({r['pad_unswept_total']:.0f}s left inside)"
                    if r["pad_unswept"] else "")
            print(f"  {tag}padding {r['pad_within5']}/{r['pad_edges']} "
                  f"edges within 5s, mean {r['pad_mean_error']:.2f}s"
                  f"{miss}{left}")
            if r["pad_errors"]:
                print(f"  {tag}padding errors: " +
                      "  ".join(f"{e:+.2f}" for e in r["pad_errors"]))
        return r

    if args.polarity_ab:
        # Name the arms by what they ARE rather than by "live" and "other",
        # so a log stays readable if the shipped default is ever flipped.
        live_name = "gate on" if info.get("polarity_gate_live") else "gate off"
        alt_name = "gate off" if info.get("polarity_gate_live") else "gate on"
        alt = info.get("polarity_alt")
        if alt is None:
            print("polarity A/B: no persistent mask applied - "
                  "both arms are the same run")
        else:
            dropped = info.get("mask_polarity_dropped")
            print(f"polarity A/B: {live_name} reported {len(breaks)} break(s), "
                  f"{alt_name} reported {len(alt)}"
                  + (f"; gate removed {dropped} present frame(s)"
                     if dropped is not None else ""))
            for a, b in alt:
                print(f"  [{alt_name}] break {a:8.2f} - {b:8.2f} "
                      f"({b - a:6.1f}s)")
            if info.get("polarity_alt_reason"):
                print(f"  [{alt_name}] no breaks reported: "
                      f"{info['polarity_alt_reason']}")

    if args.score:
        if args.polarity_ab and info.get("polarity_alt") is not None:
            live_name = "gate on" if info.get(
                "polarity_gate_live") else "gate off"
            alt_name = "gate off" if info.get(
                "polarity_gate_live") else "gate on"
            _report_score(breaks, live_name)
            _report_score(info["polarity_alt"], alt_name)
        else:
            _report_score(breaks)
    return 0


if __name__ == "__main__":
    sys.exit(main())
