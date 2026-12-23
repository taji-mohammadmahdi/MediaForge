"""Shared codec-name recognition and alias normalization.

Both extractor stream-presence classification and diagnostics need the same
definition of a recognized codec token. Keeping the mapping in a small
dependency-free module prevents the two layers from silently drifting apart.
"""

from __future__ import annotations

__all__ = [
    "CODEC_ALIASES",
    "canonical_codec",
    "codec_is_absent",
    "codec_token",
    "is_recognized_codec",
]

CODEC_ALIASES: dict[str, str] = {
    "avc": "h264",
    "avc1": "h264",
    "avc3": "h264",
    "x264": "h264",
    "h264": "h264",
    "hevc": "hevc",
    "h265": "hevc",
    "hvc1": "hevc",
    "hev1": "hevc",
    "x265": "hevc",
    "av1": "av1",
    "av01": "av1",
    "vp8": "vp8",
    "vp08": "vp8",
    "vp9": "vp9",
    "vp09": "vp9",
    "mpeg4": "mpeg4",
    "mp4v": "mpeg4",
    "xvid": "mpeg4",
    "divx": "mpeg4",
    "mpeg2": "mpeg2video",
    "mpeg2video": "mpeg2video",
    "mjpeg": "mjpeg",
    "theora": "theora",
    "prores": "prores",
    "vc1": "vc1",
    "vc-1": "vc1",
    "wmv3": "wmv3",
    "aac": "aac",
    "aac_latm": "aac",
    "mp4a": "aac",
    "he-aac": "aac",
    "mp3": "mp3",
    "mp3float": "mp3",
    "libmp3lame": "mp3",
    "opus": "opus",
    "libopus": "opus",
    "vorbis": "vorbis",
    "flac": "flac",
    "ac3": "ac3",
    "ac-3": "ac3",
    "eac3": "eac3",
    "ec-3": "eac3",
    "alac": "alac",
    "dts": "dts",
    "truehd": "truehd",
    "wmav2": "wmav2",
    "pcm_s16le": "pcm_s16le",
    "pcm_s24le": "pcm_s24le",
    "pcm_s32le": "pcm_s32le",
    "pcm_f32le": "pcm_f32le",
    "pcm_f64le": "pcm_f64le",
    "pcm_u8": "pcm_u8",
    "pcm_s16be": "pcm_s16be",
    "pcm_s24be": "pcm_s24be",
    "pcm_f32be": "pcm_f32be",
}


def codec_token(codec: str) -> str:
    """Return the lowercase base token of a codec string."""
    return codec.strip().lower().split(".", 1)[0].strip()


def canonical_codec(codec: str) -> str:
    """Normalize a codec name through the shared alias table."""
    token = codec_token(codec)
    return CODEC_ALIASES.get(token, token)


def codec_is_absent(value: str) -> bool:
    """Whether a codec expectation explicitly means stream absence."""
    return value.strip().lower() == "none"


def is_recognized_codec(codec: str | None) -> bool:
    """Whether a codec value names a recognized codec or alias."""
    if not isinstance(codec, str):
        return False
    token = codec_token(codec)
    return bool(token) and token in CODEC_ALIASES
