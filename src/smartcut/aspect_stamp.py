"""Setting the display aspect (4:3 / 16:9) in a video stream as it is copied.

The shape is held in one small header at the head of each group of pictures:
MPEG-2's sequence header, or the SPS in H.264 and HEVC.  AspectStamp changes
that header in each copied packet and touches nothing else, so the pictures,
their number and their times cannot change.  The cutter gives its own encoder
the same shape for the frames it re-encodes at a cut.

Written for 2.20.11.  Before it the exporter rewrote a copy of the whole
recording with ffmpeg and was meant to cut that; from 2.2.0 it went on cutting
the original, so the setting did nothing for .ts and .mp4.  ffmpeg's filters
cannot be run over the finished cut either: h264_metadata loses the stream at
the first re-encoded join.
"""
import logging
import re
from fractions import Fraction

import av.bitstream
from av import Packet

logger = logging.getLogger(__name__)

ASPECTS = {"4:3": (4, 3), "16:9": (16, 9)}

# The header's start code and first byte: H.264 NAL type 7 whatever its
# importance bits, HEVC NAL type 33.
_SPS = {"h264": re.compile(rb"\x00\x00\x01[\x07\x27\x47\x67]"),
        "hevc": re.compile(rb"\x00\x00\x01\x42\x01")}
_MPEG2_CODES = {"4:3": 2, "16:9": 3}
SUPPORTED = ("h264", "hevc", "mpeg2video")


def sample_aspect(aspect: str, width: int, height: int) -> Fraction | None:
    """The pixel shape that shows a width x height picture as `aspect`: PAL
    720x576 needs 16:15 for 4:3."""
    dar = ASPECTS.get(aspect)
    if not dar or not width or not height:
        return None
    return Fraction(dar[0] * height, dar[1] * width)


class AspectStamp:
    """Stamps one stream.  `stamped` and `missed` count the headers changed
    and the ones that could not be."""

    def __init__(self, aspect: str, codec: str, width: int, height: int,
                 in_stream=None) -> None:
        self.codec = codec
        self.in_stream = in_stream
        # An .mp4 or .mkv packs its headers with a length in front, where a
        # broadcast has a start code, and the filter goes by the stream's own
        # setup data.  The packets here always have start codes.
        self._length = 0
        extra = bytes((in_stream.codec_context.extradata or b"")
                      if in_stream is not None else b"")
        at = {"h264": 4, "hevc": 21}.get(codec)
        starts = (b"\x00\x00\x01", b"\x00\x00\x00\x01")
        if at and len(extra) > at and not extra.startswith(starts):
            self._length = (extra[at] & 3) + 1
        self.sar = sample_aspect(aspect, width, height)
        self.usable = codec in SUPPORTED and self.sar is not None
        self._code = _MPEG2_CODES.get(aspect, 0)
        self._done: dict[bytes, bytes | None] = {}
        self.stamped = 0
        self.missed = 0

    def packet(self, packet: Packet) -> Packet:
        """`packet` with its header stamped, or the same packet when it
        carries none."""
        if not self.usable:
            return packet
        data = bytes(packet)
        new = self._mpeg2(data) if self.codec == "mpeg2video" else self._sps(data)
        if new is data:
            return packet
        out = Packet(new)
        out.pts, out.dts, out.duration = packet.pts, packet.dts, packet.duration
        if packet.time_base is not None:
            out.time_base = packet.time_base
        if packet.stream is not None:
            out.stream = packet.stream
        out.is_keyframe = packet.is_keyframe
        for side_data in packet.iter_sidedata():
            out.set_sidedata(side_data)
        return out

    def _mpeg2(self, data: bytes) -> bytes:
        # Sequence header: start code, 12 bits of width, 12 of height, then
        # the aspect code in the top half of the next byte.
        at = data.find(b"\x00\x00\x01\xb3")
        if at < 0:
            return data
        new = bytearray(data)
        while at >= 0 and at + 7 < len(new):
            new[at + 7] = (self._code << 4) | (new[at + 7] & 0x0F)
            self.stamped += 1
            at = data.find(b"\x00\x00\x01\xb3", at + 4)
        return bytes(new)

    def _sps(self, data: bytes) -> bytes:
        parts, done = [], 0
        for m in _SPS[self.codec].finditer(data):
            start = m.start() + 3
            end = data.find(b"\x00\x00\x01", start)
            sps = data[start:end if end >= 0 else len(data)].rstrip(b"\x00")
            new = self._stamp_sps(sps)
            if new is None:
                self.missed += 1
                continue
            self.stamped += 1
            parts += [data[done:start], new]
            done = start + len(sps)
        return b"".join(parts + [data[done:]]) if parts else data

    def _stamp_sps(self, sps: bytes) -> bytes | None:
        """One SPS through ffmpeg's own filter, which knows how to add the
        field where there was none.  A recording repeats the same one or two
        throughout, so each is worked out once."""
        if sps not in self._done:
            new = None
            try:
                bsf = av.bitstream.BitStreamFilterContext(
                    "%s_metadata=sample_aspect_ratio=%d/%d"
                    % (self.codec, self.sar.numerator, self.sar.denominator),
                    self.in_stream)
                head = (len(sps).to_bytes(self._length, "big") if self._length
                        else b"\x00\x00\x00\x01")
                out = b"".join(bytes(p) for p in bsf.filter(Packet(head + sps)))
                # Given lengths, the filter may still answer in start codes.
                if self._length and not _SPS[self.codec].match(out[1:]):
                    size = int.from_bytes(out[:self._length], "big")
                    out = b"\x00\x00\x01" + out[self._length:self._length + size]
                m = _SPS[self.codec].search(out)
                got = out[m.start() + 3:].rstrip(b"\x00") if m else b""
                # The same header plus one field: anything else would spoil
                # every picture that follows, so the original is kept.
                if got[:4] == sps[:4] and abs(len(got) - len(sps)) <= 16:
                    new = got
            except Exception as exc:
                logger.warning("Could not set the display aspect in a %s "
                               "header: %s", self.codec, exc)
            self._done[sps] = new
        return self._done[sps]
