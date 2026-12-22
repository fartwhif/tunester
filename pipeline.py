"""Core pipeline: dirty name -> verified uncensored MP3 (160 kbps CBR, 44.1 kHz, stereo).

Stages:
  1. discover   LLM (or heuristic) resolves the dirty name to artist/title/year
  2. search     sources best-to-worst, censored/altered uploads filtered out
  3. verify     ffprobe sanity + optional AcoustID content check + LLM gate
                that the download is the original uncensored studio recording
  4. transcode  ffmpeg -> MP3 160 kbps CBR / 44.1 kHz / stereo
  5. name       "ARTIST - TITLE (YEAR).mp3", output re-verified against spec
"""
import collections
import difflib
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zlib
from dataclasses import dataclass, field
from pathlib import Path

import lookups
from llm import LLM, LLMError
from sources import (BROWSER_UA, HTTP_TIMEOUT, NNTP_HOST, NNTP_PASS,
                     NNTP_PORT, NNTP_USER, NZB_API, NZB_APIKEY, NZB_I,
                     SOURCES, YTDLP, Candidate, _norm, _nzb_get,
                     browser_user_agent, make_bad_filter, nzb_artist_releases,
                     nzb_configured, pick, search_candidates, title_present)

FFMPEG = os.environ.get("TUNESTER_FFMPEG", "ffmpeg")
FFPROBE = os.environ.get("TUNESTER_FFPROBE", "ffprobe")
OUTDIR_DEFAULT = Path(os.environ.get("TUNESTER_OUTDIR") or Path.cwd() / "downloads")

# Two stores under one directory, neither of them under TUNESTER_OUTDIR: the
# delivered files in /data stay the user's downloads, this is pipeline state
# (compose binds the tunester-cache volume here; unset on a bare host ->
# ~/.cache/tunester).
#   deliveries/  the finished MP3, keyed on the song identity that was
#                verified: a later tune of that same song is copied straight
#                out and never searches or fetches again.
#   sources/     the verified SOURCE bytes, keyed on (source URL, fetched
#                file name): a later tune that selects the same candidate
#                skips the fetch - the slow, quota-spending part of a run
#                (the NNTP multi-part pull, yt-dlp, the archive.org GET).
# Sources are cached raw, never as a re-encode, so a hit re-runs the gates
# and the transcode and reproduces the delivery exactly.
CACHE_DEFAULT = Path(os.environ.get("TUNESTER_CACHE")
                     or Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
                     / "tunester")
CACHE_MAX_BYTES = int(os.environ.get("TUNESTER_CACHE_MAX_MB", "30720")) * 1024 * 1024

# The attempt ledger (`ATTEMPTS_SUB`, below `_delivery_put`) records what one
# tune FETCHED for a song and which gate decided each candidate. It is bookkeep-
# ing for a human, not a fourth store of verdicts - nothing in the pipeline ever
# reads it back - so `ATTEMPTS_CAP` is only a safety valve: a run attempts at
# most TRIALS_PER_SOURCE releases per source plus the compilation browse and the
# manifest sweep, i.e. a few hundred rows' worth of a few hundred bytes each.
ATTEMPTS_SUB = "attempts"
NAME_SUB = "attempts/names"  # raw query -> song key: the ledger must be findable
                             # by the dirty name a library row actually holds,
                             # not only by the identity discovery made of it
ATTEMPTS_CAP = max(8, int(os.environ.get("TUNESTER_ATTEMPTS", "40")))
TRIALS_PER_SOURCE = int(os.environ.get("TUNESTER_TRIALS", "5"))
DOWNLOAD_TIMEOUT = int(os.environ.get("TUNESTER_DOWNLOAD_TIMEOUT", "900"))

# Optional audio-content gate (needs TUNESTER_ACOUSTID_KEY): fingerprint the
# download with chromaprint and look it up on AcoustID (v2 API,
# api.acoustid.org/v2/lookup); a confident identification that is NOT the
# target song rejects the file - mislabeled articles (a "Loser" file
# containing a different track) pass every name/duration/LLM gate, so the
# content itself is checked. Confidence is 0..1 (v2 scale). The same
# lookup is also the reuse store's re-verification oracle: it runs on
# every cache hit and on --seed-cache, not just on fresh downloads. A
# MusicBrainz-catalogued song whose bytes match NO catalogued recording
# on AcoustID is not neutral - a famous recording always carries
# submissions, so zero coverage on a catalogued target means the file is
# a cover, an altered take, or a mislabeled file, and REJECTS. Set
# TUNESTER_ACOUSTID_REQUIRE=0 to downgrade that outcome back to a
# warning (identity mismatches stay rejections either way).
ACOUSTID_KEY = os.environ.get("TUNESTER_ACOUSTID_KEY", "")
ACOUSTID_HOST = os.environ.get("TUNESTER_ACOUSTID_HOST", "api.acoustid.org")
ACOUSTID_MIN_CONF = float(os.environ.get("TUNESTER_ACOUSTID_MIN_CONF", "0.7"))
# The duration gate's slack around the anchor, as a FRACTION of the anchor:
# a candidate must land within +/-30% of the expected studio length. Owner's
# call 2026-12-21 (was a flat +/-15 s, which vetoed legitimate long-form
# cuts - extended album versions, live-ish edits - of short songs).
DURATION_TOL_FRAC = 0.30
ACOUSTID_REQUIRE = os.environ.get(
    "TUNESTER_ACOUSTID_REQUIRE", "1").strip().lower() not in (
    "0", "false", "no", "off")

COOKIES_CANDIDATES = [
    Path("/shared-cookies/cookies.txt"),  # container shared mount (compose)
    # host-side run: the sibling ytcookies export, relative to this repo
    Path(__file__).resolve().parent.parent / "ytcookies" / "data" / "cookies.txt",
    Path("data/cookies.txt"),
]


class TuneError(RuntimeError):
    """Pipeline failure. ``target`` carries the discovered artist/title/year
    when song discovery succeeded but no verified file could be delivered."""
    def __init__(self, msg, target=None):
        super().__init__(msg)
        self.target = target


@dataclass
class Target:
    artist: str
    title: str
    year: str = ""
    cd_year: str = ""  # first standard CD release year = the tag year
    album: str = ""
    mb_duration: float = 0.0  # seconds; 0.0 = no reliable anchor


@dataclass
class Result:
    artist: str
    title: str
    year: str
    source: str
    url: str
    file: Path
    gate: str  # "cache" | "probe" | "duration" | "acoustid" | "llm" | "filter-only"
    duration: float


@dataclass
class Options:
    outdir: Path = field(default_factory=lambda: OUTDIR_DEFAULT)
    cookies: Path | None = None
    source: str | None = None
    keep_source: bool = False
    use_llm: bool = True
    use_cache: bool = True


DISCOVER_SYSTEM = """You identify a single specific song from a user's rough, possibly dirty description
(misspellings, vague references, wrong artist names, slang).

Reply with ONLY a JSON object, no other text:
{"artist":"canonical artist name","title":"canonical song title",
 "year":"original studio release year as 4 digits, or empty string if unknown",
 "cd_year":"year the song first appeared on a standard commercial CD, as 4 digits, or empty string if unknown",
 "album":"name of the album the song first appeared on, or empty string if unknown"}

Rules:
- Use the canonical names as released; keep original casing.
- year is the original studio release year, not a remaster or cover year.
- cd_year is the FIRST standard commercial CD release of the song: for
  songs originally released on CD (mid-1980s onward) that is the
  original release year; for pre-CD songs it is the year the original
  album or single was first issued on CD - not a remaster, reissue,
  greatest-hits, remix or promo release. "" if genuinely unknown.
- album is the original album the song first appeared on (not a compilation,
  greatest-hits, or remix album); "" if it was a standalone single or unknown.
- If the input is already in "Artist - Title" form, parse it verbatim.
- If the input names an artist, that is the artist the user wants:
  normalize spelling and casing only, never re-attribute the song to a
  different artist, even if that artist does not appear to have a song
  by that title (a same-titled song by another artist is a different
  song).
- If the input names a title, that is the song the user wants: normalize
  spelling and casing only, never substitute a different (more famous)
  song by the same artist with a similar title.
- Do not substitute a different song. If the year is genuinely unknown, leave it ""."""

VERIFY_SYSTEM = """You are the QC gate of a music download pipeline. The pipeline must only deliver the
original, unaltered STUDIO recording of a target song, uncensored (the explicit release is what is wanted;
"(Explicit)" tags are good).

Reject (match=false) anything that is: a clean / explicit-removed edit, radio edit, live performance,
cover, remix, slowed/reverb, sped-up / nightcore, karaoke, instrumental, or lyric video.
A LIVE performance is never acceptable even when it is the correct song by the correct
artist and matches in length: the deliverable is the original uncensored studio
recording as it appears on the standard commercial CD. If the source is a live album,
a "Live at ..." release, or a concert/festival recording, match=false and version="live".
A music-video release is judged by its audio track (normally the studio recording);
scene tags (DDC, 1080p, x264, group names) describe the video, not the audio.
A multi-track release (12" single, sampler, compilation) is judged by the
specific source_file named below; if that file is a different track, match=false.
A source_collection names the album / upload the specific file was taken from: a dated
venue recording ("... 1993-01-08 ... The Warfield ...", a "*.aud" taper) or a "Live at ..."
upload is a concert even if the named file is the right song at the right length - match=false.

Reply with ONLY a JSON object, no other text:
{"match":true,"version":"studio|explicit|clean|radio|live|cover|remix|unknown","reason":"one short sentence"}

match=true ONLY when the downloaded item is the studio recording of exactly that song by exactly that artist.
When unsure, match=false."""


def find_cookies(explicit: Path | None) -> Path | None:
    for c in ([explicit] if explicit else []) + COOKIES_CANDIDATES:
        if c and c.exists() and c.stat().st_size > 0:
            return c
    return None


def _requested_artist(raw: str) -> str:
    """The artist the user explicitly typed in 'Artist - Title' form,
    or '' for free-form descriptions (where the LLM picks the artist)."""
    m = re.match(r"^\s*(?:the\s+)?(.+?)\s+[-\u2013\u2014:]\s+(.+?)\s*$", raw.strip())
    return m.group(1).strip() if m else ""


# --- Wrapper-junk engine: one rule for every bracket family ----------------
# YouTube / Spotify / archive uploaders wrap label junk in the title slot,
# and they use ANY bracket family to do it: '(Radio Edit)', '[HD]',
# '{Remastered}', '"Video"', «Live», 『Official Music Video』, 【320 kbps】.
# The wrapper characters are NOT the rule (owner's decisions, 2026-11-13);
# the group's CONTENT is: quality/format tags, remaster labels, rendition
# markers, co-artist credits, venue/date-live groups and bare years are
# noise and drop wherever they sit; anything else - '(Shove It)',
# '(To Party!)', '(A Deal with God)', '(Kurayamino Variation)',
# '(Explicit)' - is recording identity and stays unless MusicBrainz
# (see `_mb_confirm_title`) says the artist has no recording titled that.
# Curly single quotes are deliberately NOT wrapper characters: an
# apostrophe inside a title ("Don't Stop Me Now", "(I've Got You)") must
# never be read as an opened group.
_OPEN = {"(": ")", "[": "]", "{": "}", "<": ">", "«": "»", "‹": "›",
         "“": "”", "„": "“", "「": "」", "『": "』",
         "（": "）", "［": "］", "【": "】"}
_CLOSERS = {v: k for k, v in _OPEN.items()}
_CLOSERS.setdefault("\"", "\"")


def _groups_with_cuts(text: str) -> tuple[list[tuple[int, int, str]], str]:
    """Balanced wrapper groups as (start, end, content) - outermost first,
    positions into `text` - plus the text with every group's CHARACTERS
    removed (contents keep their places). Stack scanner: a closer only
    matches its own family's opener, and an opener of any family inside a
    group makes that group family-tangled (its content is kept verbatim,
    which is the safe outcome). Unclosed openers are ignored."""
    stack: list[tuple[int, str]] = []
    out: list[tuple[int, int, str]] = []
    cleaned: list[str] = []
    last = 0
    for i, ch in enumerate(text):
        if ch in _OPEN:
            stack.append((i, ch))
            cleaned.append(ch)
        elif ch in _CLOSERS:
            if stack and _OPEN[stack[-1][1]] == ch:
                s, _ = stack.pop()
                if not stack:
                    out.append((s, i + 1, text[s + 1:i]))
                keep = "" if stack else text[s + 1:i]
                cleaned.append(text[last:s])
                cleaned.append(keep)
                last = i + 1
            else:
                cleaned.append(ch)
        else:
            cleaned.append(ch)
    return out, "".join(cleaned)


def _is_wrapper(text: str) -> bool:
    """True when `text` is exactly one wrapper group, e.g. '(Everything
    I Do)' or '«Song»'; its content is then the real title."""
    t = text.strip()
    return bool(t) and t[0] in _OPEN and _groups_with_cuts(t)[0] == [(0, len(t), t[1:-1])]


# Tokens a label group may contain. A group is pure noise only when EVERY
# token is here (or in `_QUAL_WORDS` / `_REISSUE_WORDS`); 'live' counts, so
# '(Live 1985 Remastered)' drops. A group is never stripped when that would
# leave nothing (see `_strip_groups`), so '(Live)' survives as the band /
# song title it really is.
_STRIP_WORDS = frozenset("""acoustic a an and at audio cappella cd clip clean cover covers
duet dubs dub edit edited edits extended ft full hd hq karaoke live megamix mix mixed mixes
nightcore parody preview remake remakes remix remixed remixes rework reworked single singles
slowed sped speed tribute tributes unplugged vip version versions video videos""".split())
# A group whose LAST token is here names a RENDITION whatever came before
# it - named remixes are open-ended, the marker word is not:
# '(Hot Rod Herman Remix)', '(Roop INPURU Dub)', '(Boingo Alive Version)',
# '(24 Carat Bootleg)'.
_REND_LAST = frozenset(_STRIP_WORDS | {
    "acapella", "bootleg", "cover", "demo", "flip", "megamix", "mix",
    "parody", "preview", "remake", "remix", "slowed", "snippet",
    "unplugged", "vip"})
# Reissue noise: a remaster label may mix these, but MUST mention a
# remaster ('(2011 Remastered)', '(Remastered HD)', '(Original Recording)')
# so '(The Remastered Master)' - a name genuinely carrying the word -
# stays.
_REISSUE_WORDS = frozenset(_STRIP_WORDS) | {
    "anniversary", "deluxe", "digital", "edition", "expanded", "mastered",
    "mono", "original", "recording", "reissue", "remaster", "remasters",
    "remastered", "remastering", "stereo", "the", "of"}
# Quality/format words. A group is a format tag only when every token is
# one of these AND at least one is an anchor ('kbps', 'hd', 'video'...) -
# so '(320 kbps)', '(Official Video)', '(1080p)' drop while '(Official)'
# alone (nobody's noise) stays.
_QUAL_WORDS = frozenset("""128 256 320 480p 4k 576p 720p 8k aac ac3 adts aiff alac audio
audioflac audioonly avi bitrate bluray codec ddc divx dvd dts flac full hd hq kbps lossless
lyric lyrics mkv mov mp3 mp4 mpeg mpeg2 mpg mv music ntsc ogg only opus official pal raw
rem song stereo surround tv uhd vevo video videos visualizer visualizers webm webrip x264
x265 xvid 1080p 1080i h264 h265""".split())
_ANCHOR_WORDS = frozenset("""1080i 1080p 128 256 320 480p 4k 576p 720p 8k audio audioflac
audioonly avi bluray dvd flac full hd hq kbps lossless lyric lyrics mkv mov mp3 mp4 mv ogg
only song vevo video videos visualizer visualizers webm""".split())


def _num_word(tok: str) -> bool:
    """'2011', '320', '20th' - digits and digit-ordinals are reissue/format
    filler, never identity by themselves ('(20th Anniversary
    Remastered)', '(320 kbps)')."""
    return bool(re.fullmatch(r"\d+(?:st|nd|rd|th)?", tok))


def _group_tokens(content: str) -> list[str]:
    return [w for w in re.split(r"[^\w']+", content.lower()) if w]


def _group_verdict(content: str) -> str:
    """'year' | 'format' | 'rendition' | 'credit' | 'venue' | 'remaster' |
    'keep' for a group's CONTENT - the wrapper family is irrelevant by
    design (owner's decision, 2026-11-13).

    'keep' does NOT mean protected: it means the group may BE part of the
    recording's real title, and `_mb_confirm_title` decides that against
    MusicBrainz - the same MusicBrainz rule that gates the tracklist
    scrub."""
    toks = _group_tokens(content)
    if not toks:
        return "format"  # '()', '[]': literally nothing
    if toks == ["explicit"]:
        return "keep"  # the explicit cut IS the deliverable
    if set(toks) & {"live", "concert", "recorded", "performance",
                    "performances", "festival", "session", "sessions"}:
        return "venue"  # '(Live at the Apollo)', '(Live 1985)': strip -
        # the deliverable is the studio recording, and a live-only song
        # carries the bare title on its own tracklists anyway (owner,
        # 2026-11-13). A bare 'from'/'at' group without a live marker is
        # NOT called venue - '(From the Motown Story)' goes to the
        # MusicBrainz ladder like any other unrecognized group.
    if (toks[0] in {"feat", "ft", "featuring", "duet", "vs"}
            or toks[1:2] == ["with"]) \
            and not (set(toks) <= _STRIP_WORDS | _QUAL_WORDS
                     | _REISSUE_WORDS):
        return "credit"  # co-artist credit: target the bare song (owner).
        # 'with' counts ONLY as the SECOND token: '(Duet with Phil
        # Collins)' and '(Song with X)' are credits, but '(A Deal with
        # God)' is a title that merely contains the word and stays
        # (owner decision #4, 2026-11-13).
    if ({"remaster", "remasters", "remastered", "remastering", "mastered"}
            & set(toks) and all(t in _REISSUE_WORDS or _num_word(t)
                                for t in toks)):
        return "remaster"  # '(2011 Remastered)', '(Remastered HD)'
    if set(toks) <= _QUAL_WORDS and set(toks) & _ANCHOR_WORDS:
        return "format"  # '(HD)', '(320 kbps)', '(Official Music Video)'
        # BEFORE the rend-last rule: 'hd' is itself a marker word, so a
        # group checked against _REND_LAST first reads as a 'mix'.
    if toks[-1] in _REND_LAST:
        return "rendition"  # '(Kurayamino Mix)', '(Boingo Alive Version)',
        # '(Hot Rod Herman Remix)', '(Radio Edit)': the deliverable is the
        # studio recording, so ANY group ending in a rendition marker drops
        # whatever named remix before it (owner, 2026-11-13). '(Kurayamino
        # Variation)' / '(Y2K Reload)' / '(Extended Play)' end in ordinary
        # nouns and go to the MusicBrainz ladder instead.
    if len(toks) == 1 and re.fullmatch(r"(?:1[92]|20)\d\d", toks[0]):
        return "year"
    return "keep"


def _is_tangled(content: str) -> bool:
    """True when a group's own content opens another group: '(Live at
    the Apollo (2025))', '"Song (Live)"'. Verdict words inside such a
    group describe the INNER structure, not this wrapper - judging the
    whole content would eat a quoted song name whose quotes happen to
    read as a group of another family. Tangled groups are never
    verdict-dropped; `_mb_confirm_title` peels them like any identity
    group."""
    return any(ch in _OPEN or ch in _CLOSERS for ch in content)


def _strip_groups(text: str) -> str:
    """`text` with every noise group dropped, wherever it sits (owner:
    labels drop ANYWHERE), one group at a time - rightmost first - until
    stable, so inner and newly-exposed groups get judged too. Guards:
      - a group that is all that is left unwraps to its CONTENT instead
        of vanishing: 'Song (Live)' -> 'Song', '(Live)' -> 'Live' ('Live'
        is a band and a song title), '(Everything I Do)' -> 'Everything
        I Do', '[Song]' -> 'Song';
      - separator junk a strip leaves behind collapses ('Song  -  ' ->
        'Song');
      - '(Explicit)', identity groups and TANGLED groups survive by the
        verdict (see `_is_tangled`)."""
    for _ in range(8):
        if _is_wrapper(text):
            inner = text.strip()[1:-1]
            stripped = _strip_groups(inner)
            return stripped if _norm(stripped) else inner.strip()
        groups, _ = _groups_with_cuts(text)
        drop = [(s, e, c) for s, e, c in groups
                if _group_verdict(c) != "keep" and not _is_tangled(c)]
        if not drop:
            break  # what is left is recording identity
        s, e, c = max(drop, key=lambda g: g[0])
        rest = text[:s] + text[e:]
        if not _norm(re.sub(r"[-\u2013\u2014:(){}\[\]<>«»“”‘’]", "", rest)):
            inner = _strip_groups(c)  # drop would leave nothing: unwrap
            text = inner if _norm(inner) else c.strip()
        else:
            text = rest
        text = re.sub(r"\s{2,}", " ", text).strip()
        text = text.strip(",;\u2013\u2014- ")  # NEVER '.': 'Feel Good Inc.'
    return re.sub(r"\s{2,}", " ", text).strip(",;\u2013\u2014- ")


_GROUP_DROP_RE = re.compile(
    r"\((?:[^()]|\((?:[^()]|\([^()]*\))*\))*\)"
    r"|\[(?:[^\[\]]|\[[^\[\]]*\])*\]"
    r"|\{(?:[^{}]|\{[^{}]*\})*\}"
    r"|«[^«»]*»|‹[^‹›]*›|“[^“”]*”|『[^『』]*』"
    r"|（[^（）]*）|［[^［］]*］|【[^【】]*】|「[^「」]*」")


def _drop_groups_keep_content(text: str) -> str:
    """`text` with every balanced group removed - contents included -
    peeled inward-out across all families (MusicBrainz-admission
    comparison and the file-name core both need the bare stem)."""
    prev = None
    while text != prev:
        prev = text
        text = _GROUP_DROP_RE.sub(" ", text)
    return text


def _unwrap_junk(name: str) -> tuple[str, str]:
    """(cleaned name, typed year) for a whole raw query or one slot of it.
    A bare year group at the END of the name - '(1994)', '[1994]', '«1994»' -
    is the typed release year (owner: only the TRAILING one counts; a year
    group anywhere else is just noise and drops with the rest); label
    groups drop from anywhere; identity groups stay, for
    `_mb_confirm_title` to judge against MusicBrainz."""
    year = ""
    groups, _ = _groups_with_cuts(name)
    if groups:
        s, e, c = max(groups, key=lambda g: g[0])
        toks = _group_tokens(c)
        if (len(toks) == 1 and re.fullmatch(r"(?:1[92]|20)\d\d", toks[0])
                and not name[e:].strip(" .,;:")):
            year = toks[0]
            name = name[:s] + name[e:]
    return _strip_groups(name), year


def _strip_noise_tags(title: str) -> str:
    """`title` with label junk dropped per the verdict engine (see
    `_group_verdict`): format tags, remaster labels, renditions, credits,
    venue/date groups and stray years - any bracket family, any position
    (owner's decisions, 2026-11-13). Identity groups survive: they may BE
    the recording's real title, and MusicBrainz confirms them
    (`_mb_confirm_title`). Never strips a name down to nothing."""
    return _strip_groups(title)


def _all_group_contents(text: str) -> list[str]:
    """Every wrapper group's content, outermost first, recursing inwards."""
    out: list[str] = []
    for _s, _e, c in _groups_with_cuts(text)[0]:
        out.append(c)
        out.extend(_all_group_contents(c))
    return out


def _rec_title_ok(rec_title: str, target: str) -> bool:
    """Does MusicBrainz recording title `rec_title` name the target song?

    Exact normalized match, OR - only when the target is BARE (credits and
    venue groups already dropped by the verdict engine) - the target plus
    CREDIT groups: 'Dark Horse' admits MusicBrainz's 'Dark Horse
    (feat. Juicy J)', because the co-artist credit is noise the owner wants
    dropped from the target while MusicBrainz titles the recording WITH it.
    A rec that differs from a bare target by a REMASTER / RENDITION / VENUE
    / YEAR group is a DIFFERENT recording (the 12", the remix, the live
    take) and is rejected - that is what keeps the studio anchor off the
    remix. When the target itself carries identity groups (kept by
    `_mb_confirm_title` because MusicBrainz titles the recording that way)
    only the exact match is allowed."""
    tn, rn = _norm(target), _norm(rec_title)
    if rn == tn:
        return True
    if _groups_with_cuts(target)[0]:
        return False  # target keeps identity groups -> exact only
    if not tn:
        return False
    if _norm(_drop_groups_keep_content(rec_title)) != tn:
        return False  # a different song under the parentheticals
    return all(_group_verdict(c) == "credit"
               for c in _all_group_contents(rec_title))


def _mb_confirm_title(artist: str, title: str, log=print) -> str:
    """`title` trimmed until MusicBrainz has a recording that this artist
    titles exactly that way (owner's rule: a group our vocabulary did not
    recognize survives ONLY if MusicBrainz confirms it names the
    recording).

    The verdict engine already dropped every recognizable label; what is
    left in brackets is either a real recording title - '(Shove It)',
    '(Kurayamino Variation)', '(To Party!)', '(Everything I Do)' - or a
    fake our vocabulary missed - '(Y2K Reload)', '(Tall Paul Bootleg)'.
    Ask MusicBrainz: exact-titled recording for this artist -> keep; none
    -> peel the rightmost group and ask again (a fake peels down to the
    bare song the studio recording IS titled). Stops at the bare stem, on
    the first confirmed form, and when MusicBrainz never answers (keep
    what the verdict engine left)."""
    t = title.strip()
    for _ in range(5):
        groups = _groups_with_cuts(t)[0]
        if not groups:
            return t  # bare stem: nothing to confirm, nothing to peel
        recs = _mb_recordings(artist, t, log, limit=25)
        if recs is None:
            return t  # MusicBrainz unreachable: trust the verdict engine
        if any(_rec_title_ok(str(r.get("title") or ""), t) for r in recs):
            return t
        s, e, c = max(groups, key=lambda g: g[0])
        rest = t[:s] + t[e:]
        if not _norm(_drop_groups_keep_content(rest)):
            return t  # peeling would leave no song name
        log(f"      MusicBrainz has no recording titled {t!r} for "
            f"{artist!r}; dropping unrecognized group {c!r}")
        t = _strip_groups(rest)
    return t


# Double quotes only: an apostrophe must NEVER close a quoted title, or
# 'Queen - Don't Stop Me Now' would read as a quoted title plus a tail.
_QUOTE = "[\"\u201c\u201d\u201e\u201f]"
_QUOTED = re.compile(_QUOTE + r"(?=\s*\S)(.+?)" + _QUOTE, re.S)


def _requested_title(raw: str) -> str:
    """The title the user explicitly typed in 'Artist - Title' form,
    cleaned by the verdict engine (any bracket family, any position), of
    a repeated artist prefix ("Gorillaz - Gorillaz - Feel Up"), and of a
    bare trailing year group. A LISTING-style title whose song sits in
    quotes ('"Bad Blood" Ministry', '"Lonesome Dove" Live at ... 2025')
    yields the QUOTED CORE plus any GROUPS sitting right behind the
    quote: what trails the quote is either an artist credit - in which
    case `_scrub_tracklist` already rewrote the whole name and this never
    sees it - or unbracketed venue/date noise no group rule can see (the
    quoted text IS the song either way), while a bracketed tail
    ('"Guaranteed" (From Into the Wild)') is an identity candidate the
    MusicBrainz ladder must still judge, so it stays. '' for free-form
    descriptions (where the LLM picks the title)."""
    m = re.match(r"^\s*(?:the\s+)?(.+?)\s+[-\u2013\u2014:]\s+(.+?)\s*$", raw.strip())
    if not m:
        return ""
    artist, title = m.group(1).strip(), m.group(2).strip()
    title = _strip_noise_tags(title)
    if artist:
        title = re.sub(rf"^{re.escape(artist)}\s+[-\u2013\u2014:]\s*",
                       "", title, flags=re.I)
        title = _strip_noise_tags(title)
    q = _QUOTED.match(title)
    if q:
        core = re.sub(r"\s+", " ", q.group(1)).strip().strip(",;:\u2013\u2014- ")
        tail = title[q.end():]
        groups = "".join(tail[s:e] for s, e, _c in _groups_with_cuts(tail)[0])
        title = f"{core} {groups}".strip() if groups else core
        title = _strip_noise_tags(title)
    return title


def _requested_year(raw: str) -> str:
    """The release year the user typed as a bare trailing year group -
    '(1994)', '[1994]', '«1994»' - or ''. Only the TRAILING group counts
    (owner's rule); a year group anywhere else is noise the verdict
    engine already drops, and a year written inside free-form text has
    no wrapper group, so the LLM's year still applies there."""
    return _unwrap_junk(raw)[1]



# --- Tracklist-form upload names (YouTube compilations / film soundtracks) ---
# Such uploads name themselves like the LISTING they were taken from, not
# like a song: the uploader's channel takes the artist slot and the real
# song sits in quotes with the real artist right behind it. Naive 'Artist -
# Title' parsing therefore hands discovery 'Flix Soundtracks' as the artist
# and 'The Matrix Soundtrack Track 9. "My Own Summer (Shove It)" Deftones'
# as the title - and because discover PINS whatever the user typed, that
# junk propagates through the LLM, the nzb/archive queries and every gate.
# Scrubbing to the canonical 'Artist - Title' BEFORE any parsing fixes the
# whole chain (pins, MusicBrainz lookups, gates, cache keys) at once.
_TRACKLIST_TAG = re.compile(
    r"(?i)\b(?:track|cut|song|disc|cd|part|side)\s*(?:no\.?|num\.?|#)?\s*\d+\b")
# A tail that is really a venue/date/credit is not an artist name:
# 'Live at the Dripping Springs Songwriter Festival 2025', '(Explicit)',
# 'feat. X'. A 4-digit year anywhere in the tail is a date, never part of a
# name - the quoted-title form carries no typed '(YYYY)' for _requested_year
# to trust. 'live' disqualifies only when it introduces a recording ('live
# at'/'live from'); a bare 'Live' IS an artist (the band), mirroring the
# make_bad_filter artist-word exemption.
_TAIL_NOT_ARTIST = re.compile(
    r"(?i)\blive (?:at|from|with)\b|\bfeat\.?\b|\bfeaturing\b|\bwith\b"
    r"|\bvarious\b|\bofficial\b|\b(?:video|mv|audio|lyrics?)\b"
    r"|\b(?:cover|remix|remaster|edit|version|explicit|instrumental)\b"
    r"|1[9]\d{2}|20\d{2}")
# Letters first, then the punctuation an artist name actually uses. This
# alone rejects '(1975)', '(Explicit)', '"Short One" X' and empty tails.
_ARTIST_SHAPE = re.compile(r"^[^\W\d_][\w .&'\u2019\u2013\-]*$")


def _tail_is_artist_name(tail: str) -> bool:
    """Could the text directly after a quoted title be one artist credit?"""
    if not tail or len(tail) > 40 or len(tail.split()) > 5:
        return False
    return not _TAIL_NOT_ARTIST.search(tail) and bool(_ARTIST_SHAPE.match(tail))


def musicbrainz_listing_artist(title: str, tail: str,
                               log=print) -> str | None:
    """Canonical MusicBrainz artist credit for `title` among the recordings
    credited to someone matching `tail`; '' when MusicBrainz knows no such
    recording, None when MusicBrainz never answered.

    The corroboration is what makes the scrub safe: the tail is only trusted
    as an artist when MusicBrainz credits an artist matching it for THAT
    exact title. Matching is per artist-credit NAME (not the joined credit),
    so a duet or featured track still resolves, and a short/misspelled tail
    resolves to the canonical spelling - the Matrix listing's 'Rob D' is
    MusicBrainz's 'RoB-D', the name every source names the rip by.
    limit 100 is required: 'Rock Is Dead' has 100+ MusicBrainz recordings
    and Marilyn Manson's are not in the first 25, so a small limit reads as
    'no such recording' and silently skips the scrub.
    """
    data = _mb_recordings(tail, title, log, limit=100,
                          inc="artist-credit")
    if data is None:
        return None
    t, a = _norm(title), _norm(tail)
    if not t or not a:
        return ""
    loose = ""
    for r in data:
        if not _rec_title_ok(str(r.get("title") or ""), title):
            continue
        for cred in r.get("artist-credit", []):
            name = str(cred.get("name") or "").strip()
            n = _norm(name)
            if not n:
                continue
            if n == a:
                return name
            if not loose and (n in a or a in n):
                loose = name  # 'Rob D' ~ 'RoB-D' after normalization
    return loose


def _scrub_tracklist(raw: str, log=print) -> str:
    """Canonical 'Artist - Title' for a tracklist-form upload name; '' when
    `raw` is not that shape, so the caller leaves it alone.

    All three conditions must hold, because a false scrub retargets the
    whole pipeline at the wrong song:
      1. a quoted title with a plausible artist credit IMMEDIATELY behind it
         (the user's own '(1994)' year tag, '(Explicit)' and a live
         'Live at ...' credit all fail the tail test);
      2. the name also identifies itself as a listing - a 'Track 3.'/'Disc
         2:'/'Side A' marker, or a label ending in '-' / ':' before the
         quote, which is how the channel puts its own name in front;
      3. MusicBrainz confirms that artist for that exact title.
    The quoted text is the title VERBATIM except for the trailing technical
    tags `_strip_noise_tags` removes for everyone else: '(Shove It)' and
    '(Kurayamino Mix)' ARE part of the MusicBrainz recording, a '(2005
    Remastered)' label is not.
    """
    m = _QUOTED.search(raw)
    if not m:
        return ""
    # \s+ also flattens the nbsp YouTube puts inside these names.
    title = re.sub(r"\s+", " ", m.group(1)).strip().strip(".,;:\u2013\u2014-")
    tail = raw[m.end():].strip().strip("\u2013\u2014-:.")
    prefix = raw[:m.start()]
    if not title or not tail:
        return ""
    if prefix.strip() and not (_TRACKLIST_TAG.search(prefix)
                               or re.search(r"[-\u2013\u2014:]\s*$", prefix)):
        return ""
    if not _tail_is_artist_name(tail):
        return ""
    # A remaster label INSIDE the quotes is the same reissue noise as a
    # typed one (verdict 'remaster'): the listing copied it from the
    # reissue, MusicBrainz titles the recording without it, so the
    # confirmation and the scrubbed name both use the stripped form -
    # '"Bad Blood (2005 Remastered)" Ministry' scrubs to 'Ministry - Bad
    # Blood'. Identity groups survive the strip untouched.
    title = _strip_noise_tags(title)
    artist = musicbrainz_listing_artist(title, tail, log)
    if artist is None:
        # MusicBrainz unreachable: the shape is still a better guess than
        # the listing, and every MusicBrainz lookup downstream is off anyway.
        return f"{tail} - {title}"
    if not artist:
        return ""
    return f"{artist} - {title}"


def _title_matches(a: str, b: str) -> bool:
    """Fuzzy title identity: misspellings and casing variants are the same
    song ('Feel Goud Inc' ~ 'Feel Good Inc.'); a different song never is
    ('Feel Up' !~ 'Feel Good Inc.'). Deliberately stricter than
    title_present (a recall-oriented candidate matcher): no containment
    shortcut, because song titles share words ('Summer' in 'Cruel
    Summer')."""
    na, nb = _norm(a), _norm(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    return difflib.SequenceMatcher(None, na, nb).ratio() >= 0.8


def _artist_matches(a: str, b: str) -> bool:
    """Fuzzy artist identity: misspellings, casing, and punctuation
    variants are the same artist ('Rihana' ~ 'Rihanna'); a different
    artist never is ('Ace of Base' !~ 'Roy Orbison')."""
    na, nb = _norm(a), _norm(b)
    if not na or not nb:
        return False
    if na == nb or na in nb or nb in na:
        return True
    return difflib.SequenceMatcher(None, na, nb).ratio() >= 0.8


def discover(raw: str, llm: LLM, use_llm: bool, log=print) -> Target:
    # A tracklist-form upload name (quoted title + the artist right after
    # it) is rewritten to the canonical 'Artist - Title' BEFORE anything
    # else reads it, so the pins, the MusicBrainz lookups, the search
    # queries and every gate work on the real song instead of on
    # 'Flix Soundtracks - The Matrix Soundtrack Track 9. "…" Deftones'.
    scrubbed = _scrub_tracklist(raw, log)
    if scrubbed:
        log(f"      tracklist name {raw!r} -> {scrubbed!r}")
        raw = scrubbed
    # Wrapper junk - label groups of any bracket family anywhere in the
    # name, plus a bare trailing year group as the typed year - comes out
    # of the name here, ONCE, before the LLM, the pins, the MusicBrainz
    # lookups, the search queries and the cache key ever see it (owner's
    # decision: clean before everything, identification included).
    raw, req_year = _unwrap_junk(raw)
    cd_year = ""
    if use_llm:
        d = llm.chat_json(DISCOVER_SYSTEM, raw)
        artist = str(d.get("artist") or "").strip()
        # A remaster label is noise wherever it came from - the LLM echoes
        # '(Remastered)' from the input just as happily as YouTube writes it
        # (verdict 'remaster'), and a title carrying it names no
        # MusicBrainz recording.
        title = _strip_noise_tags(str(d.get("title") or ""))
        year = _clean_year(str(d.get("year") or ""))
        cd_year = _clean_year(str(d.get("cd_year") or ""))
        album = str(d.get("album") or "").strip()
        if not artist or not title:
            raise TuneError(f"LLM could not identify the song "
                            f"(artist={artist!r} title={title!r})")
        # The prompt licenses the LLM to fix "wrong artist names" and it
        # can re-attribute a song to a DIFFERENT artist with the same
        # title ("Ace of Base - Cruel Summer" -> "Roy Orbison - Cruel
        # Summer (1964)"); every downstream gate then targets the wrong
        # artist consistently and passes it. An explicitly typed artist
        # wins: pin it, and drop the LLM's year/cd_year/album (they
        # describe the substituted song) so the MB lookups below
        # re-derive them for the requested artist.
        req_artist = _requested_artist(raw)
        if req_artist and not _artist_matches(artist, req_artist):
            log(f"      LLM re-attributed '{artist}'; pinning requested "
                f"artist '{req_artist}'")
            artist, year, cd_year, album = req_artist, "", "", ""
        req_title = _requested_title(raw)
        if req_title and not _title_matches(title, req_title):
            # The artist swap one field over: the LLM substitutes a more
            # famous same-artist song ("Feel Up" -> "Feel Good Inc.");
            # every downstream gate then targets the wrong song
            # consistently and passes it. The typed title wins.
            log(f"      LLM substituted title '{title}'; pinning requested "
                f"title '{req_title}'")
            title, year, cd_year, album = req_title, "", "", ""
        # The typed release year is ground truth for the song the user
        # named. The LLM's year is nondeterministic - the same pinned
        # "Oingo Boingo - Just Another Day (1985)" query returned 1982 -
        # and a wrong year both zeroes the duration anchor (musicbrainz_-
        # duration needs a year-dated cluster) and empties the album-
        # derivation +/-1-year window, so the studio album-pluck and the
        # studio-length veto silently skip and only concert tapers remain.
        # The trailing "(YYYY)" is only ever present in the explicit
        # 'Artist - Title (YYYY)' form, so honoring it cannot touch a
        # free-form description (where the LLM's year still applies).
        if req_year:
            year = req_year
    else:
        # heuristic fallback: the SAME parsers the LLM branch pins with, on
        # the already-unwrapped name (a trailing year group was captured
        # into req_year above, so nothing is left here to strip).
        artist = _requested_artist(raw)
        title = _requested_title(raw)
        if not artist or not title:
            raise TuneError("cannot parse 'Artist - Title' without the LLM; "
                            "rerun without --no-llm")
        year = req_year
        album = ""
    # A bracket group the verdict engine did not recognize survives only
    # when MusicBrainz titles one of this artist's recordings exactly that
    # way (owner's rule); otherwise peel down to the confirmed song. Runs
    # BEFORE the year/album/duration lookups so they all query the final
    # title.
    if title:
        title = _mb_confirm_title(artist, title, log)
    # Without a typed year the only year driving musicbrainz_album's
    # +/-1 window and musicbrainz_duration's cluster is the discover LLM's
    # guess - nondeterministic (the same pinned "Oingo Boingo - Just
    # Another Day" returned 1982 AND 1990) and wrong often enough to
    # empty the album window so the studio rip (reachable ONLY through the
    # album query) is never found and a concert take wins instead. MB's
    # first-studio-album date is objective, so when the user typed no
    # year (GrabbyTube sends plain "Artist - Title"), trust it.
    if not req_year:
        mb_year = musicbrainz_studio_year(artist, title, log)
        if mb_year:
            if year and str(mb_year) != year:
                log(f"      search year {year} (LLM guess) -> {mb_year} "
                    f"(first studio album, MusicBrainz)")
            year = str(mb_year)
    # The tally - the release title carrying the most pressings of
    # exact-title recordings, live groups excluded - IS "the original
    # album the song first appeared on" by construction: only albums the
    # recording actually appears on are tallied. It therefore beats the
    # LLM's guess whenever MB returns one, and by a robust margin:
    # "release titled X exists" (the old check) cannot catch a WRONG-BUT-
    # EXISTING album, e.g. the LLM put "Just Another Day" on "Weird
    # Science" - the OST is a real Oingo Boingo release, so exists()
    # passed, yet it never contained the song, the album pluck found
    # nothing, and only SoundCloud uploads were left. An empty tally
    # (standalone single, API failure) keeps the LLM's album.
    mb_album = musicbrainz_album(artist, title, year, log)
    if mb_album:
        if album and _norm(album) != _norm(mb_album):
            log(f"      album {album!r} (guess) -> {mb_album!r} "
                f"(most-pressed, MusicBrainz)")
        album = mb_album
    # The tag year is the first standard CD release year: CD-era rips
    # of a pre-CD album carry the CD pressing's date, not the studio
    # year (Men Without Hats "Rhythm of Youth": 1982 vinyl, 1984
    # Statik CD). A CD cannot predate the studio recording, so an
    # earlier answer is a slip and is dropped.
    if year and cd_year and int(cd_year) < int(year):
        cd_year = ""
    if not cd_year:
        cd_year = musicbrainz_cd_year(artist, title, log)
    # cd_year sits between year and album, so pass album BY NAME: a bare
    # positional 4th arg would land in cd_year (added 2026-10-22) and drop
    # the derived album - which is what made the studio-album pluck silently
    # stop running and every song fall back to concert tapers.
    target = Target(artist, title, year, album=album)
    target.cd_year = cd_year
    # Album first: the derived original album is what defines "the
    # standard CD version", and the recording median below is out-voted
    # by radio-edit reissues (see musicbrainz_duration).
    target.mb_duration = musicbrainz_duration(artist, title, year, log,
                                              album=album)
    if target.mb_duration:
        log(f"      duration anchor (MusicBrainz): {target.mb_duration:.0f}s")
    if cd_year and cd_year != year:
        log(f"      tag year (first standard CD): {cd_year}")
    return target


def _clean_year(s: str) -> str:
    m = re.search(r"(1[9]\d{2}|20\d{2})", s)
    return m.group(1) if m else ""


MB_BASE = "https://musicbrainz.org/ws/2"
MB_UA = "tunester/1.0 (music QC pipeline)"
MB_MIN_INTERVAL = 1.2          # MB's documented ~1 req/s budget per IP
_MB_LOCK = threading.Lock()
_MB_LAST = [0.0]               # wall time of the previous MB request

def _mb_get(path: str, log) -> dict | None:
    """One MusicBrainz Web Service call (JSON); None on any failure.
    Served from the answer cache when this box has asked for the same URL
    inside the reference TTL - one tune chains an album + cd_year + duration
    lookup and, per candidate, a recording query, so a re-tune of a song a
    GrabbyTube batch already asked about used to pay the API latency AND the
    per-IP rate budget again for identical bytes.

    A live entry short-circuits BEFORE the spacing gate: the interval exists
    to keep real requests off MusicBrainz's 1 req/s budget, and a cache hit
    is no request at all. Only a miss runs the spaced, retried fetch."""
    url = f"{MB_BASE}{path}"

    def fetch() -> bytes | None:
        for attempt in range(4):
            with _MB_LOCK:
                wait = MB_MIN_INTERVAL - (time.time() - _MB_LAST[0])
                if wait > 0:
                    time.sleep(wait)
                _MB_LAST[0] = time.time()
            try:
                req = urllib.request.Request(
                    url, headers={"User-Agent": MB_UA,
                                  "Accept": "application/json"})
                with urllib.request.urlopen(req, timeout=20) as r:
                    return r.read()
            except urllib.error.HTTPError as e:
                if e.code in (429, 500, 502, 503, 504) and attempt + 1 < 4:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                log(f"      musicbrainz: HTTP {e.code}")
                return None
            except Exception as e:
                log(f"      musicbrainz unreachable: "
                    f"{e.__class__.__name__}")
                return None
        return None

    hit, body = lookups.cached("reference", ("mb", url), fetch, log,
                               source=url)
    if body is None:
        return None
    try:
        parsed = json.loads(body.decode("utf-8", "replace"))
    except (ValueError, UnicodeDecodeError):
        # A hit that will not parse is a damaged entry, not an answer; a
        # fresh body that will not parse is a broken server. Either way the
        # entry is dropped so the NEXT call re-fetches instead of trusting
        # the same bytes forever.
        log("      musicbrainz: reply was not JSON")
        lookups.drop(lookups.API_STORE, lookups.key("mb", url))
        return None
    return parsed


# MusicBrainz matches its `artist:` clause against the CREDIT TEXT stored
# on each recording, not against the artist ENTITY the recording is linked
# to, so a recording credited 'Offspring' is INVISIBLE to
# artist:"The Offspring" although it belongs to that entity: three of the
# recordings titled "Self Esteem" are (2026-11-13: 41 recordings for the
# text clause, 44 with the entity union), and the studio master
# 5a57b450-fecd-4ab5-a400-1e4b5d22dfbc - the 257 s track 8 of "Smash" -
# is one of them. Every derivation in this file then saw only the alias
# siblings: studio_year 1995, album 'Come Out and Play' (the 240 s single,
# which Smash never appears on), a 240 s anchor - so the duration gate
# vetoed every genuine Smash CD rip and the album pluck searched an album
# that never carried the song. Unioning the entity ids back in restores
# 1994 / 'Smash' / 257 s; verified by replaying the real functions over
# both query forms, where six control songs with no alias credits
# (Nena, a-ha, Men Without Hats, Oingo Boingo, Phil Collins, Deep Blue
# Something) return identical payloads and identical answers.
_MB_IDS: dict[str, list[str]] = {}
_MB_IDS_LOCK = threading.Lock()


def _artist_ids(artist: str, log) -> list[str]:
    """MusicBrainz entity ids whose NAME is exactly `artist`; [] when the
    name resolves to no entity or MusicBrainz does not answer.

    Only NAME-equal entities qualify: the point is the artist the user
    typed, as an ENTITY, whose own recordings carry other credit text.
    `exact=on` still returns near-matches ('The Offspring M.D' comes back
    for "The Offspring"), so the names are compared here. A differently
    named band sharing the name ('Phil Collins Trio') is excluded here and
    stays excluded downstream by the credit-text containment filter every
    consumer already applies. Cached per normalized name, so the union
    costs one lookup per artist per process, not one per query."""
    key = _norm(artist)
    if not key:
        return []
    with _MB_IDS_LOCK:
        if key in _MB_IDS:
            return _MB_IDS[key]
    q = urllib.parse.urlencode({"query": f'artist:"{artist}"',
                                "fmt": "json", "limit": 8, "exact": "on"})
    ids = [str(a["id"]) for a in (_mb_get(f"/artist?{q}", log) or {}).get(
        "artists") or [] if a.get("id")
        and _norm(str(a.get("name") or "")) == key][:4]
    with _MB_IDS_LOCK:
        if len(_MB_IDS) > 256:
            _MB_IDS.clear()
        _MB_IDS[key] = ids
    return ids


def _mb_recordings(artist: str, title: str, log, *, limit: int,
                   inc: str = "") -> list[dict] | None:
    """Recordings a title search returns for `artist`, or None when
    MusicBrainz never answered. Most consumers treat "no answer" and "no
    match" alike (an empty tally is simply no album) and take the list;
    `_mb_confirm_title` and `musicbrainz_listing_artist` must keep the
    distinction, because an unreachable MusicBrainz means TRUST what the
    verdict engine left, not peel or skip the scrub.

    The artist clause is the credit text OR the entities `_artist_ids`
    resolves (see the note above them) - every derivation here reads this
    one recording set (studio year, album, tag year, duration anchor,
    album-artist names, the title ladder), so a query blind to the
    artist's own alias-credited recordings gets all of them wrong at once.
    `limit` and `inc` pass through unchanged: each consumer's own cap and
    embed decide its answer, so a shared helper must not restate them."""
    who = f'artist:"{artist}"'
    ids = _artist_ids(artist, log)
    if ids:
        who = "(" + " OR ".join([who] + [f'arid:"{i}"' for i in ids]) + ")"
    params = {"query": f'recording:"{title}" AND {who}',
              "fmt": "json", "limit": limit}
    if inc:
        params["inc"] = inc
    data = _mb_get(f"/recording?{urllib.parse.urlencode(params)}", log)
    if data is None:
        return None
    return data.get("recordings") or []


def _cluster_median(durs: list[float]) -> float:
    """Median of the largest within-15s cluster; 0.0 when <2 agree."""
    if len(durs) < 2:
        return 0.0
    durs = sorted(durs)
    best: list[float] = []
    for d in durs:
        cluster = [x for x in durs if abs(x - d) <= 15.0]
        if len(cluster) > len(best):
            best = cluster
    if len(best) < 2:
        return 0.0
    best = sorted(best)
    return float(best[len(best) // 2])

# Release-group types that are never "the album the song first appeared
# on" in the sense the search needs. Live/bootleg is excluded even by the
# permissive rule below (a concert album is not the studio cut);
# Compilation/DJ-mix/Remix are excluded only by the STRICT pass: a
# compilation appearance carries the COMP's edit and date, and the
# pipeline's whole search (album pluck, duration anchor, year window)
# then chases the comp instead of the original album.
_NON_ORIGINAL_RG_TYPES = ("compilation", "dj-mix", "remix")


def _rg_type(rel: dict) -> tuple[str, set[str]]:
    rg = rel.get("release-group") or {}
    return (str(rg.get("primary-type") or "").lower(),
            {str(s).lower() for s in (rg.get("secondary-types") or [])})


def _on_original_album_release(rel: dict, song_title: str,
                               strict: bool) -> bool:
    """True when this release puts the recording on a genuine ORIGINAL
    album: not the single the song was extracted from (a release titled
    exactly like the song), not a live album or concert bootleg, and -
    when `strict` - not a compilation/DJ-mix/remix set. `strict` also
    requires the group be typed Album, because MB types real albums
    consistently; the permissive pass keeps the old loose rule for
    artists whose MB data is patchy."""
    if _norm(str(rel.get("title") or "")) == _norm(song_title):
        return False  # the single, not the album
    primary, secondary = _rg_type(rel)
    if primary == "live" or "live" in secondary:
        return False  # live album/bootleg
    if strict:
        return (primary == "album"
                and not (secondary & set(_NON_ORIGINAL_RG_TYPES)))
    return True


def _earliest_studio_album_year(recs: list[dict], artist: str, title: str,
                                strict: bool) -> int:
    """Earliest recording date whose artist-matched exact-title recording
    sits on an original-album release (see
    `_on_original_album_release`); 0 when no recording qualifies."""
    a, t = _norm(artist), _norm(title)
    best = 0
    for r in recs:
        if not _rec_title_ok(str(r.get("title") or ""), title):
            continue
        ac = _norm(" ".join(x.get("name", "")
                            for x in r.get("artist-credit", [])))
        if not (a in ac or ac in a):
            continue
        fd = str(r.get("first-release-date") or "")
        if not re.match(r"\d{4}", fd):
            continue
        year = int(fd[:4])
        if best and year >= best:
            continue  # only an earlier candidate can win
        if any(_on_original_album_release(rel, title, strict)
               for rel in (r.get("releases") or [])):
            best = year
    return best


def musicbrainz_studio_year(artist: str, title: str,
                            log=print) -> int:
    """Year of the ORIGINAL studio album the song first appeared on, from
    MusicBrainz; 0 when it cannot be established.

    Among exact-title recordings (artist match enforced), a recording
    counts when it carries at least one NON-LIVE album release whose title
    differs from the song (a live album or a dated concert bootleg —
    "Boingo Alive", "13 January 1993, Universal Amphitheatre", "Farewell:
    Live from the Universal Amphitheater" — is not a studio album, and a
    release titled exactly like the song is the single, not the album).
    The earliest such recording's release date is the studio album year.
    The original album always predates its own compilations and live
    reissues, so earliest is the original, not a greatest-hits.

    STRICT pass first: release-groups typed Compilation or DJ-mix are
    excluded too, because a compilation appearance is NOT the album the
    song first appeared on in the sense the whole pipeline needs — the
    comp's edit, date and pressings hijack every downstream stage.
    'The Crystal Method - Keep Hope Alive' rode trip-hop compilations in
    1995 (earliest: 'Total Trip Hop' 1995), two years before the band's
    own debut album, so the permissive rule dated the song 1995, named a
    2-pressing compilation as its album and anchored the duration on the
    comp's 316 s edit — which then vetoes the 373 s album cut the whole
    pipeline exists to deliver. With comps excluded the earliest genuine
    studio-album appearance is 1996 and the album tally lands on 'Vegas'.
    If NO recording has a non-compilation album release (the song really
    did first appear on a compilation, or MB's album data is patchy), the
    permissive pass below reproduces the old rule — a comp-dated year
    still beats year 0."""
    recs = _mb_recordings(artist, title, log, limit=100,
                          inc="release-groups")
    if recs is None:
        return 0
    for strict in (True, False):
        y = _earliest_studio_album_year(recs, artist, title, strict)
        if y:
            return y
    return 0



def musicbrainz_duration(artist: str, title: str, year: str,
                         log=print, album: str = "") -> float:
    """Canonical studio length (seconds) from MusicBrainz, 0.0 when it
    cannot be established.

    With a known album, anchor on the length the track carries on that
    album's pressings - "the standard CD version" literally. The
    recording-median below is NOT safe when a shorter single/radio edit
    exists: the edit is reissued on dozens of compilations that out-vote
    the handful of album pressings (Weird Science: the 368 s album cut
    on Dead Man's Party pressings vs a 229 s edit on ~25 compilation
    releases - the median picked 229 s and vetoed every genuine album
    rip). An original-album pressing IS the standard cut, so ONE such
    length is already decisive; the within-15s cluster only adds
    robustness across pressings. Live release-groups are excluded (the
    album query feeds on the same album, and its live siblings -
    "Boingo Alive" - carry long takes).

    Without an album (or when no pressing reports a length), fall back
    to recording-level clusters: only recordings whose title is exactly
    the target (no parenthesised version suffix) count - MB indexes
    every remix/edit as its own recording. With a known year the cluster
    must be dated within ±1/±3 of it: an undated or remix-era length is
    NOT the studio length, so the gate is skipped (0.0) rather than
    trust it."""
    a, t = _norm(artist), _norm(title)
    if album:
        al = _norm(album)
        lens: list[int] = []
        for r in _mb_recordings(artist, title, log, limit=60,
                                inc="releases") or []:
            if not _rec_title_ok(str(r.get("title") or ""), title):
                continue
            ac = _norm(" ".join(x.get("name", "")
                                for x in r.get("artist-credit", [])))
            if not (a in ac or ac in a):
                continue
            for rel in r.get("releases") or []:
                if _norm(str(rel.get("title") or "")) != al:
                    continue
                rg = rel.get("release-group") or {}
                if str(rg.get("primary-type") or "").lower() == "live" or any(
                        str(s).lower() == "live"
                        for s in (rg.get("secondary-types") or [])):
                    continue
                for media in rel.get("media") or []:
                    for tr in media.get("track") or []:
                        if _rec_title_ok(str(tr.get("title") or ""), title) and tr.get("length"):
                            try:
                                lens.append(int(tr["length"]) // 1000)
                            except (TypeError, ValueError):
                                pass
        m = _cluster_median([float(x) for x in lens])
        if m:
            return m
        if lens:
            lens.sort()
            return float(lens[len(lens) // 2])
    dated: list[tuple[int | None, int]] = []
    for r in _mb_recordings(artist, title, log, limit=30) or []:
        try:
            length = int(r.get("length") or 0) // 1000
        except (TypeError, ValueError):
            continue
        if length <= 30:
            continue
        if not _rec_title_ok(str(r.get("title") or ""), title):
            continue
        ac = _norm(" ".join(x.get("name", "") for x in r.get("artist-credit", [])))
        if not (a in ac or ac in a):
            continue
        fd = str(r.get("first-release-date") or "")
        y = int(fd[:4]) if re.match(r"\d{4}", fd) else None
        dated.append((y, length))
    if not dated:
        return 0.0
    if year:
        ty = int(year)
        for w in (1, 3):
            m = _cluster_median([L for y, L in dated
                                 if y is not None and abs(y - ty) <= w])
            if m:
                return m
        return 0.0
    return _cluster_median([L for _, L in dated])


def musicbrainz_album(artist: str, title: str, year: str = "",
                      log=print) -> str:
    """Original album name from MusicBrainz, "" when unknown.

    The search API is nondeterministic about which recordings it returns
    and never reports release-group types, so selection is by a robust
    signal instead: the original album has BY FAR the most pressings in
    MB (worldwide reissues), while one-off compilations, radio promos
    and live bootlegs appear once or twice. Tally release titles across
    every exact-title recording match; releases titled exactly like the
    song are the single (whose 12" rips are the classic nzb false front -
    the VLS "Loser") and are excluded. With a known year, titles with a
    pressing dated within +/-1 of it are preferred (the album's own era -
    otherwise a later greatest-hits can out-press the original); the
    most-pressed title wins, ties by earliest date.

    A live-typed release-group - a live album or dated concert bootleg
    (MB marks even an "Album" primary-type with the "Live" secondary
    type) - is never the studio album a song "first appeared on", so it is
    dropped from the tally: Oingo Boingo's 30-pressing "13 January 1993,
    Universal Amphitheatre, Los Angeles" bootleg otherwise ties/outscores
    the real studio album (Bone / Nothing to Fear / Dark at the End of the
    Tunnel) inside a +/-1-year window around a mistyped 1994 and becomes
    the searched "album", so only concert rips are found.

    Compilation/DJ-mix/Remix groups are dropped by the SAME mechanism but
    with a fallback (see `_on_original_album_release`): a song that rode
    compilations before its own album existed gets comp-tally votes from
    every comp pressing, and one comp with two pressings beat the 14-
    pressing album outright for 'The Crystal Method - Keep Hope Alive'
    ('Trip Hop Acid Phunk 3: The Hard Edition', 2 pressings, beat 'Vegas').
    The strict tally (Album-typed, non-comp groups only) is used when it
    is not empty; the permissive tally - the old rule, live still
    excluded - only answers when NO recording sits on a clean Album-typed
    release, i.e. the song genuinely first appeared on a compilation or
    MB's album typing is patchy.

    `year` narrows to titles pressed within +/-1 of it - but only if the
    chosen tally has ANY such pressing; 'Vegas' pressed 1997 wins with or
    without a window because 14 >> 2."""
    recs = _mb_recordings(artist, title, log, limit=100,
                          inc="release-groups")
    if not recs:
        return ""
    a, t = _norm(artist), _norm(title)
    display: dict[str, str] = {}   # norm title -> first-seen surface form
    earliest: dict[str, str] = {}  # norm title -> earliest date
    counts: dict[bool, dict[str, int]] = {True: {}, False: {}}
    window: dict[bool, dict[str, int]] = {True: {}, False: {}}
    for r in recs:
        if not _rec_title_ok(str(r.get("title") or ""), title):
            continue
        ac = _norm(" ".join(x.get("name", "") for x in r.get("artist-credit", [])))
        if not (a in ac or ac in a):
            continue
        for rel in r.get("releases", []):
            rt = str(rel.get("title") or "").strip()
            if not rt:
                continue
            n = _norm(rt)
            d = str(rel.get("date") or "")
            in_window = bool(year) and bool(re.match(r"\d{4}", d)) \
                and abs(int(d[:4]) - int(year)) <= 1
            for strict in (True, False):
                if not _on_original_album_release(rel, title, strict):
                    continue
                display.setdefault(n, rt)
                c = counts[strict]
                c[n] = c.get(n, 0) + 1
                if d and (n not in earliest or d < earliest[n]):
                    earliest[n] = d
                if in_window:
                    w = window[strict]
                    w[n] = w.get(n, 0) + 1
    for strict in (True, False):
        c, w = counts[strict], window[strict]
        if not c:
            continue
        keys = w.keys() if (year and w) else c.keys()
        best = min(keys, key=lambda n: (-c[n], earliest.get(n, "9999")))
        return display[best]
    return ""


def musicbrainz_cd_year(artist: str, title: str, log=print) -> str:
    """Earliest standard CD release year from MusicBrainz, "" when
    unknown. Fallback when the LLM gives no cd_year: the recording
    search (inc=releases) lists every release carrying an exact-title
    match; a release counts when a medium has format CD and a dated
    official (else non-bootleg) status, and the earliest official year
    wins. MB's early-CD coverage is patchy (an early pressing can be a
    label-less stub, or missing entirely), so the LLM's answer is
    preferred when it has one."""
    a, t = _norm(artist), _norm(title)
    official, other = "", ""
    for r in _mb_recordings(artist, title, log, limit=100,
                            inc="releases") or []:
        if not _rec_title_ok(str(r.get("title") or ""), title):
            continue
        ac = _norm(" ".join(x.get("name", "")
                            for x in r.get("artist-credit", [])))
        if not (a in ac or ac in a):
            continue
        for rel in r.get("releases", []):
            d = str(rel.get("date") or "")
            if not re.match(r"\d{4}", d):
                continue
            if not any(m.get("format") == "CD" for m in rel.get("media", [])):
                continue
            status = str(rel.get("status") or "").lower()
            if status == "bootleg":
                continue
            y = d[:4]
            if status == "official":
                official = y if not official or y < official else official
            else:
                other = y if not other or y < other else other
    return official or other


def probe(path: Path) -> dict | None:
    """ffprobe a file: duration / sample_rate / channels / bit_rate, or None."""
    cmd = [FFPROBE, "-v", "quiet", "-print_format", "json",
           "-show_format", "-show_streams", str(path)]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=60)
        data = json.loads(proc.stdout.decode(errors="replace"))
    except Exception:
        return None
    audio = next((s for s in data.get("streams", [])
                  if s.get("codec_type") == "audio"), None)
    if not audio:
        return None
    fmt = data.get("format") or {}
    dur = 0.0
    for src in (fmt.get("duration"), audio.get("duration")):
        try:
            dur = float(src)
            if dur > 0:
                break
        except (TypeError, ValueError):
            pass
    return {
        "duration": dur,
        "sample_rate": int(audio.get("sample_rate") or 0),
        "channels": int(audio.get("channels") or 0),
        "bit_rate": int(fmt.get("bit_rate") or 0),
    }


def _cache_dir(sub: str, log) -> Path | None:
    """One subtree of the cache (`sources` / `deliveries`), or None when the
    cache is unusable. A cache problem must never fail a tune."""
    try:
        d = CACHE_DEFAULT / sub
        d.mkdir(parents=True, exist_ok=True)
        return d
    except OSError as e:
        log(f"        cache dir {CACHE_DEFAULT / sub} unavailable: {e}")
        return None


def _cache_key(url: str, name: str) -> str:
    """Key of one cached source file: sha1(source URL, fetched file name).

    A nzb release URL serves several different songs (album rips, 12"
    maxis), so the URL alone cannot identify bytes and the file's own name is
    part of the key. Single-file sources (archive.org direct link, SoundCloud
    /YouTube track page) pass name="", where the URL IS the whole identity.
    Unlike a song-name key, this one is exact: what is stored under a key is
    byte-identical to what that URL served, so re-running the gates and the
    transcode on it reproduces the delivery exactly."""
    return hashlib.sha1(f"{url}\x1f{name}".encode("utf-8")).hexdigest()


def _cache_read(d: Path, key: str) -> tuple[Path, dict] | None:
    """(blob, meta) of a cached source, or None. The JSON sidecar keeps the
    source URL, the fetched file's name and its extension: the name is what
    the QC gate judges on a multi-track release, and the extension is what
    the video/audio handling keys off, so both must survive the cache."""
    blob = d / f"{key}.bin"
    try:
        if blob.stat().st_size <= 1024:
            return None
        meta = json.loads((d / f"{key}.json").read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(meta, dict):
        return None
    return blob, meta


def _cache_hydrate(blob: Path, meta: dict, tmp: Path, log) -> Path | None:
    """Copy a cached blob into tmp as src.<ext>, so the pipeline works on a
    private file and can delete it (a rejected candidate is unlinked) without
    ever touching the cache entry."""
    ext = str(meta.get("ext") or "")
    dst = tmp / (f"src.{ext}" if ext else "src")
    try:
        shutil.copyfile(blob, dst)
        os.utime(blob, None)  # a hit refreshes the entry: LRU keeps what is used
    except OSError as e:
        log(f"        cache read failed: {e}")
        return None
    return dst


def _cache_hit(url: str, name: str, tmp: Path, log) -> Path | None:
    """Cached source bytes for (url, name) as a fresh file in tmp, or None
    when uncached. The copy is ffprobe-checked first, so a damaged entry
    costs a re-download instead of a bad delivery."""
    d = _cache_dir("sources", log)
    if d is None:
        return None
    rec = _cache_read(d, _cache_key(url, name))
    if rec is None:
        return None
    blob, meta = rec
    dst = _cache_hydrate(blob, meta, tmp, log)
    if dst is None:
        return None
    if not probe(dst):
        log("        cache entry not decodable - re-fetching")
        _cache_drop(d, _cache_key(url, name))
        dst.unlink(missing_ok=True)
        return None
    return dst


def _cache_release_hit(url: str, target: Target, tmp: Path,
                       log) -> tuple[Path, str] | None:
    """Cache hit for a whole-release pluck, where the plucked file's name is
    not yet known: scan the cache for a source recorded from this release URL
    whose name names the target title at the SAME tier the pluck would have
    used (see `_title_hit`) - exactly the file the pluck would have
    selected. A different song from the same release is a miss."""
    d = _cache_dir("sources", log)
    if d is None:
        return None
    # The SAME title-hit tiers the pluck ranks on: the cached file is
    # whatever this release's pluck would have selected, so a release whose
    # audio files carry the parenthetical-stripped title (`07 - Fight For
    # Your Right.flac`) must hit here too, not only exact-title names.
    def _rank_of(name: str, size: int, ext: str):
        fmt = {"flac": 3, "wav": 2, "aiff": 2, "aif": 2,
               "mp3": 1, "ogg": 1, "m4a": 1}.get(ext, 0)
        return (_title_hit(name, target), fmt, size)
    best: tuple[tuple[int, int, int], dict, Path] | None = None
    try:
        metas = list(d.glob("*.json"))
    except OSError:
        return None
    for mj in metas:
        key = mj.stem
        rec = _cache_read(d, key)
        if rec is None:
            continue
        blob, meta = rec
        name = str(meta.get("name") or "")
        if meta.get("url") != url or not _title_hit(name, target):
            continue
        ext = str(meta.get("ext") or "")
        rank = _rank_of(name, blob.stat().st_size, ext)
        if best is None or rank > best[0]:
            best = (rank, meta, blob)
    if best is None:
        return None
    _rank, meta, blob = best
    name = str(meta.get("name") or "")
    dst = _cache_hydrate(blob, meta, tmp, log)
    if dst is None:
        return None
    if not probe(dst):
        log("        cache entry not decodable - re-fetching")
        _cache_drop(d, _cache_key(str(meta.get("url") or ""), name))
        dst.unlink(missing_ok=True)
        return None
    log(f"        download cache hit: {name} "
        f"({dst.stat().st_size // 1024} KB); whole-set NNTP fetch skipped")
    return dst, name


def _cache_drop(d: Path, key: str) -> None:
    for p in (d / f"{key}.bin", d / f"{key}.json"):
        try:
            p.unlink()
        except OSError:
            pass


def _blob_known(d: Path, key: str) -> bool:
    """True when one cache entry is already published under `key`."""
    try:
        return (d / f"{key}.bin").stat().st_size > 1024
    except OSError:
        return False


def _cache_write(d: Path, key: str, src: Path, meta: dict, log) -> bool:
    """Publish one entry (blob + JSON sidecar) under `key`; False when
    nothing was written.

    Blob and sidecar go to temp files in the cache dir and are os.replace'd
    onto their names: a run killed mid-copy, or two workers finishing the
    same song at once, can never expose a partial blob, and a reader never
    sees an entry half-mutated. A cache failure never fails the delivery."""
    blob, side = d / f"{key}.bin", d / f"{key}.json"
    if _blob_known(d, key):
        return False  # already cached
    tmp_blob = tmp_side = None
    try:
        fd, tmp_blob = tempfile.mkstemp(dir=str(d), prefix=key + ".",
                                        suffix=".blob.part")
        with os.fdopen(fd, "wb") as f:
            with open(src, "rb") as fh:
                shutil.copyfileobj(fh, f)
        os.chmod(tmp_blob, 0o644)
        fd, tmp_side = tempfile.mkstemp(dir=str(d), prefix=key + ".",
                                        suffix=".json.part")
        with os.fdopen(fd, "w") as f:
            json.dump(meta, f)
        os.replace(tmp_blob, blob)
        tmp_blob = None
        os.replace(tmp_side, side)
        tmp_side = None
    except OSError as e:
        log(f"        cache write failed: {e}")
        for stray in (tmp_blob, tmp_side):
            if stray:
                try:
                    os.unlink(stray)
                except OSError:
                    pass
        return False
    _cache_evict(log)
    return True


def _cache_put(path: Path, url: str, name: str, log) -> None:
    """Publish a verified source file under (url, name) so a later tune that
    selects the same candidate skips the fetch."""
    d = _cache_dir("sources", log)
    if d is None:
        return
    key = _cache_key(url, name)
    if _cache_write(d, key, path,
                    {"url": url, "name": name,
                     "ext": path.suffix.lstrip(".").lower()}, log):
        log(f"        cached source {name or path.name} "
            f"({(d / f'{key}.bin').stat().st_size // 1024} KB) -> {key[:12]}")


def _cache_evict(log) -> None:
    """Keep the cache under TUNESTER_CACHE_MAX_MB (default 30 GB), dropping
    the least-recently-used entries first. EVERY subtree counts against the cap -
    the source blobs, the finished MP3s, and the three answer stores `lookups.py`
    writes (`lookups/`, `nzb-text/`, `llm/`), since this walks `*.bin` under the
    whole cache root - and a hit refreshes an entry's mtime, so what is used
    survives. Source files are big (a FLAC album pluck is tens to hundreds of MB),
    so an unbounded store would eventually cost more than the fetches it saves;
    the KB-sized answers occupy only the margin the media leaves."""
    try:
        entries = {b: [b, b.with_suffix(".json")]
                   for b in CACHE_DEFAULT.rglob("*.bin")}
        files = [p for v in entries.values() for p in v if p.is_file()]
        total = sum(p.stat().st_size for p in files)
        if total <= CACHE_MAX_BYTES:
            return
        stale = sorted(
            entries.items(),
            key=lambda kv: max((p.stat().st_mtime for p in kv[1] if p.is_file()),
                               default=0.0))
    except OSError:
        return
    for blob, group in stale:
        group = [p for p in group if p.is_file()]
        freed = sum(p.stat().st_size for p in group)
        for p in group:
            try:
                p.unlink()
            except OSError:
                pass
        log(f"        cache over {CACHE_MAX_BYTES // (1024 * 1024)} MB: "
            f"evicted {blob.stem[:12]} ({freed // (1024 * 1024)} MB)")
        total -= freed
        if total <= CACHE_MAX_BYTES:
            return


def _delivery_key(target: Target) -> str:
    """Key of one verified delivery: sha1(normalized artist, normalized
    title) - the song identity the gates actually verified.

    The tag year is deliberately NOT part of it. Which year a pre-CD song
    first appeared on CD is fuzzy and discovery does not answer it the same
    way twice (observed: "Nena - 99 Luftballons" came back as 1983, 1984 and
    1986 inside an hour, and the same song landed in `downloads/` three
    times), so a year in the key would turn almost every repeat tune of a
    pre-CD song into a fresh download. The year still rides in the sidecar
    and is what the delivered file is named for (see `_delivery_get`)."""
    return hashlib.sha1("\x1f".join([_norm(target.artist), _norm(target.title)])
                        .encode("utf-8")).hexdigest()


def _delivery_name(meta: dict, target: Target) -> str:
    """Name a cached delivery is written out under: the name it was delivered
    with, so the file name and its ID3 date always agree. Falls back to this
    run's name for an entry whose sidecar has none."""
    name = str(meta.get("name") or "") or target_filename(target)
    return sanitize_name(Path(name).stem) + ".mp3"


def _delivery_get(target: Target, outdir: Path,
                  log) -> tuple[Path, dict, float] | None:
    """Copy the stored delivery of `target` into `outdir` and return
    (file, sidecar, duration), or None when uncached.

    The bytes land on a temp name in the output dir and are only moved into
    place once they pass the output spec again - so a corrupt or truncated
    entry costs a full re-tune instead of a bad delivery (and the bad entry
    is dropped). A hit writes the file the same way a fresh run would.
    The duration is also compared with this run's MusicBrainz anchor: a
    same-title entry that is a different cut (a 12" mix stored before the
    anchor existed) is a miss, not a substitution. The bytes are finally
    fingerprint-checked with the SAME objection rules the download gate
    uses - an entry can enter the store through --seed-cache from a library
    file that was never content-checked (the Blink-182 "I Miss You" seeded
    from a swapped Vevo master, 2026-11-11), and a rule that only gated
    fresh downloads would serve such an entry forever. "Unavailable"
    (no key, no fpcalc, service failure/queued) serves the hit: an outage
    must not evict good entries. Dropping is self-healing - the re-tune
    this run goes on to do stores the verified replacement."""
    d = _cache_dir("deliveries", log)
    if d is None:
        return None
    key = _delivery_key(target)
    rec = _cache_read(d, key)
    if rec is None:
        return None
    blob, meta = rec
    dst = outdir / _delivery_name(meta, target)
    part = dst.with_name(dst.name + ".tunester-part")
    try:
        shutil.copyfile(blob, part)
    except OSError as e:
        log(f"        cache copy failed: {e}")
        part.unlink(missing_ok=True)
        return None
    problems = check_output(part, 0.0)
    dur = (probe(part) or {}).get("duration", 0.0)
    wrong_cut = (not problems and target.mb_duration and dur
                 and abs(dur - target.mb_duration)
                 > DURATION_TOL_FRAC * target.mb_duration)
    if problems or wrong_cut:
        log("        cached delivery rejected - re-tuning: "
            + ("; ".join(problems) if problems
               else f"cached copy is {dur:.0f}s, this run's "
                    f"MusicBrainz anchor is ~{target.mb_duration:.0f}s"))
        part.unlink(missing_ok=True)
        # Drop what the store cannot serve, so this run's verified delivery
        # replaces it: a spec failure in the blob, or a stored cut that this
        # run's duration anchor rules out, is no use to the next run either.
        # A damaged COPY of a sound blob is the one case to keep - the entry
        # is fine, only the read failed.
        if not problems or check_output(blob, 0.0):
            _cache_drop(d, key)
        return None
    # The same content check, run on the copy about to be delivered. An
    # entry may have entered the store through --seed-cache from a library
    # file that was never fingerprint-checked, and a rule that only gated
    # fresh downloads would serve such an entry forever.
    ident = _acoustid_identify(part, target, log)
    if ident is not None:
        objection = _acoustid_objection(ident, target, target.mb_duration)
        if objection:
            log(f"        cached delivery rejected - re-tuning: {objection}")
            part.unlink(missing_ok=True)
            _cache_drop(d, key)
            return None
    try:
        os.replace(part, dst)
        os.utime(blob, None)  # a hit refreshes the entry: LRU keeps what is used
    except OSError as e:
        log(f"        cache copy failed: {e}")
        part.unlink(missing_ok=True)
        return None
    return dst, meta, dur


def _delivery_put(path: Path, target: Target, source: str, url: str,
                  log) -> bool:
    """Keep a copy of the finished MP3 under the song's identity, so the next
    tune of that song is served from the store instead of hunting for and
    re-encoding the recording all over again. True when a new entry was
    written."""
    d = _cache_dir("deliveries", log)
    if d is None:
        return False
    meta = {"name": path.name, "artist": target.artist, "title": target.title,
            "year": str(target.cd_year or target.year),
            "source": source, "url": url}
    if _cache_write(d, _delivery_key(target), path, meta, log):
        log(f"        cached delivery {path.name}")
        return True
    return False



# --- Attempt ledger: what a run fetched, and what each gate said -------------
# The tuner's reasoning is invisible to the person whose library it rewrites: a
# fixup row says "no usable file", not which releases were fetched, who uploaded
# them, or whether the copy they would have chosen died at a 99% fingerprint or
# at a length anchor off by twenty seconds. This is that record: one JSON entry
# per SONG IDENTITY (the delivery store's own key, `_delivery_key`), holding every
# candidate the run fetched with the gate and reason that decided it, the key its
# source bytes are cached under (so a human can listen to exactly those bytes),
# and the answer-store provenance of the verdicts that judged them
# (`lookups.record_scope`) - the difference between "the fingerprint says live
# take" and "the fingerprint said live take on 2026-11-18 and nobody has asked it
# since", which is what a rejection needs in front of it before a human can
# overrule one. Written by every tune, including the runs that deliver nothing
# (those are exactly the ones a human has to read) and OVERWRITTEN by each,
# because it is an operator's log: it always describes the LAST run of that name,
# and never feeds a decision back into one.


def _acoustid_brief(ident: dict | None) -> dict | None:
    """One fingerprint verdict in ledger shape; None = the gate was skipped
    (no key, no fpcalc, or the service did not answer) rather than passed."""
    if ident is None:
        return None
    matched = ident["matched"]
    return {"best": round(float(ident["best"]), 4),
            "nrecs": int(ident["nrecs"]), "top": ident["top"],
            "matched": None if not matched else
            [matched[0], matched[1], matched[2], round(float(matched[3]), 4)]}


def _blob_in(sub: str, key: str) -> tuple[Path, dict] | None:
    """(blob, sidecar) of one cache entry, or None when it is absent or torn."""
    d = _cache_dir(sub, print)
    if d is None:
        return None
    return _cache_read(d, key)


def source_blob(key: str) -> tuple[Path, dict] | None:
    """The cached SOURCE bytes one candidate was made from, for auditioning.
    `_cache_read`'s rules, so a torn or stub entry is simply not offered."""
    return _blob_in("sources", key)


def delivery_blob(key: str) -> tuple[Path, dict] | None:
    """The stored DELIVERY (the finished MP3) of one song key: what a cache-hit
    run hands back, which is the thing to audition for a `gate: "cache"` row."""
    return _blob_in("deliveries", key)


def _source_facts(cand: Candidate, fname: str) -> dict:
    """Ledger fields naming one candidate's source bytes: the key the source
    store holds (or would have held) them under, plus size and extension when
    this box still has them. `bytes` None means there is nothing to audition -
    a `--no-cache` run published nothing."""
    out = {"key": _cache_key(cand.url, fname), "bytes": None, "ext": ""}
    got = source_blob(out["key"])
    if got is not None:
        out["bytes"] = got[0].stat().st_size
        out["ext"] = str(got[1].get("ext") or "")
    return out


def _answers_brief(rows: list) -> list:
    """Recorded lookups trimmed to what an operator reads (see `lookups.report`):
    which service answered, whether this run ASKED it or READ the disk, and how
    long the answer has been sitting here. The key hash is dropped - store + kind
    already say what was asked, and a hash is not readable."""
    return [{k: info.get(k) for k in ("state", "kind", "source", "store",
                                      "saved", "age", "bytes")}
            for info in rows[-24:]]


def _ledger_read(d: Path, key: str) -> dict | None:
    """Parse one ledger payload, or None when absent, torn or not an object.
    `_cache_read` is the wrong reader here: it refuses blobs under a kilobyte,
    which most attempt ledgers are, and a log entry has no freshness contract to
    enforce (no expiry, no TTL to invalidate against)."""
    try:
        got = json.loads((d / f"{key}.bin").read_bytes())
    except (OSError, ValueError):
        return None
    return got if isinstance(got, dict) else None


def _ledger_key_ok(key: str) -> bool:
    return bool(re.fullmatch(r"[0-9a-f]{40}", key or ""))


def attempts_by_key(key: str) -> dict | None:
    """The attempt ledger stored under one exact song key, or None."""
    if not _ledger_key_ok(key):
        return None
    d = _cache_dir(ATTEMPTS_SUB, print)
    return None if d is None else _ledger_read(d, key)


def _identity_of(name: str) -> Target | None:
    """The Target an explicit "Artist - Title (YEAR)" query parses to, using the
    SAME pin rules `discover` applies (wrapper junk out of any bracket family,
    quoted-listing cores, a repeated artist prefix) but WITHOUT discovery: no
    LLM, no MusicBrainz, no network. None for a free-form description, where
    only the LLM knows who the artist is."""
    unwrapped, year = _unwrap_junk(name)
    artist, title = _requested_artist(unwrapped), _requested_title(unwrapped)
    if not artist or not title:
        return None
    return Target(artist, title, year=year)


def attempts_for(name: str) -> dict | None:
    """The attempt ledger for one song NAME, or None when no tune has ever
    recorded evidence under it.

    Two cheap lookups and no discovery, because a library panel polls this:
    first the raw-query index - the exact string a tune was run with, which is
    what a library row holds for a track the tuner FAILED on - then the identity
    the typed name parses to, for a row the tuner already renamed to its own
    canonical spelling. A name that resolved to a differently spelled identity is
    therefore found by the string the library holds rather than by a guess at
    what discovery made of it. Never raises: "no evidence recorded for this name"
    is itself an answer the panel has to show."""
    name = (name or "").strip()
    if not name:
        return None
    keys: list[str] = []
    dn = _cache_dir(NAME_SUB, print)
    if dn is not None:
        hit = _ledger_read(dn, hashlib.sha1(_norm(name).encode("utf-8")).hexdigest())
        if hit and isinstance(hit.get("key"), str) and _ledger_key_ok(hit["key"]):
            keys.append(hit["key"])
    ident = _identity_of(name)
    if ident is not None:
        k2 = _delivery_key(ident)
        if k2 not in keys:
            keys.append(k2)
    d = _cache_dir(ATTEMPTS_SUB, print)
    if d is None:
        return None
    for k in keys:
        got = _ledger_read(d, k)
        if got is not None:
            return got
    return None


def _attempts_write(d: Path, key: str, payload: bytes, meta: dict, log,
                    evict: bool = True) -> bool:
    """Publish one ledger entry, replacing the previous run's.

    `_cache_write` is deliberately NOT reused: it never overwrites a published
    blob, which is right for audio nobody may silently change and wrong for a log
    that must describe the LAST run. The same discipline, though - temp file in
    place, then `os.replace` - so a reader never sees a half-written ledger and a
    failed write leaves the old entry intact."""
    blob, side = d / f"{key}.bin", d / f"{key}.json"
    tmp_blob = tmp_side = None
    try:
        fd, tmp_blob = tempfile.mkstemp(dir=str(d), prefix=key + ".",
                                        suffix=".blob.part")
        with os.fdopen(fd, "wb") as f:
            f.write(payload)
        os.chmod(tmp_blob, 0o644)
        fd, tmp_side = tempfile.mkstemp(dir=str(d), prefix=key + ".",
                                        suffix=".json.part")
        with os.fdopen(fd, "w") as f:
            json.dump(meta, f)
        os.replace(tmp_blob, blob)
        tmp_blob = None
        os.replace(tmp_side, side)
        tmp_side = None
    except OSError as e:
        log(f"        attempt ledger write failed: {e}")
        for stray in (tmp_blob, tmp_side):
            if stray:
                try:
                    os.unlink(stray)
                except OSError:
                    pass
        return False
    if evict:
        _cache_evict(log)
    return True


@dataclass
class RunLog:
    """What one tune tried, collected as it went (see `_attempts_put`).

    `answers` is the run-level answer-store sink, open around everything that is
    NOT a candidate's verification (discovery, each source's search, the
    compilation and manifest fallbacks); each candidate run opens a nested sink of
    its own, so the provenance of a fingerprint verdict is attached to the release
    it judged and not to the run. `target` is filled by `_tune` once discovery has
    an identity to key the ledger by; a run that fails before then has nothing to
    record it under, and records nothing."""
    raw: str
    started: float
    attempts: list = field(default_factory=list)
    answers: list = field(default_factory=list)
    target: Target | None = None

    def note(self, row: dict, cand: Candidate, answers: list, result: str,
             gate: str, why: str) -> None:
        """Finish one candidate's ledger row (what it was, what was cached of it,
        which verdicts inside it came from the answer store) and append it."""
        row.update({"result": result, "gate": gate, "why": why or None})
        row.update(_source_facts(cand, str(row.get("file") or "")))
        row["answers"] = _answers_brief(answers)
        self.attempts.append(row)

    def record(self, outcome: str, error: str, log) -> None:
        """Write this run's ledger. Never raises: a tune that delivered (or
        already failed honestly) is not undone by its own log entry."""
        if self.target is None:
            return
        try:
            _attempts_put(self.target, self.raw, self.attempts, self.answers,
                          self.started, outcome, error, log)
        except Exception as e:  # a log must not be the reason a run throws
            log(f"        attempt ledger failed: {e}")


def _attempts_put(target: Target, raw: str, attempts: list, answers: list,
                  started: float, outcome: str, error: str, log) -> None:
    d = _cache_dir(ATTEMPTS_SUB, log)
    if d is None:
        return
    key = _delivery_key(target)
    now = time.time()
    payload = {
        "key": key,
        "artist": target.artist, "title": target.title,
        "year": str(target.cd_year or target.year or ""),
        "album": target.album, "anchor": target.mb_duration or None,
        "raw": raw,
        "started": started, "finished": now,
        "outcome": outcome, "error": error or None,
        "answers": _answers_brief(answers),
        "attempts": attempts[-ATTEMPTS_CAP:],
    }
    if not _attempts_write(d, key, json.dumps(payload).encode("utf-8"),
                           {"kind": "attempts", "ttl": None,
                            "source": f"{target.artist} - {target.title}",
                            "saved": now}, log):
        return
    # The panel asks with the NAME its own row holds. For a track the tuner
    # failed on that is the dirty upload name the tune was sent as, which may
    # have resolved to a differently spelled identity - so the ledger is indexed
    # by the raw query too. No eviction pass for the index: it is a few hundred
    # bytes per name and the ledger write above already bounded the store.
    dn = _cache_dir(NAME_SUB, log)
    if dn is not None and _norm(raw):
        nkey = hashlib.sha1(_norm(raw).encode("utf-8")).hexdigest()
        _attempts_write(dn, nkey,
                        json.dumps({"raw": raw, "key": key}).encode("utf-8"),
                        {"kind": "attempt-name", "ttl": None, "source": raw,
                         "saved": now}, log, evict=False)


def apply_cached(key: str, source: str, outdir: Path, log=print) -> Result:
    """Deliver cached source bytes on a human's say-so: the search and the
    version gates are skipped because a person just listened.

    `key` is the song key of the ledger the panel was showing and `source` the
    blob key of one attempt in it; both are RE-READ here rather than trusted from
    the request, and the source must be one the recorded run actually attempted -
    this is not a general "encode any blob" endpoint. What still runs: the probe,
    the transcode and the output re-verify, because whoever picked the audio the
    delivered file still has to meet the spec. What does not: discovery, the
    search, the MusicBrainz length anchor, the AcoustID attribution and live veto,
    the LLM version gate. The DELIVERY store is not written either: the tuner
    keeps its own verdict, so the next automatic tune of that name re-decides
    exactly as it did (a human's pick is a library decision, not new evidence
    about the recording), and re-applying it costs one ffmpeg pass and no fetch,
    because the source bytes are still cached."""
    ledger = attempts_by_key(key)
    if ledger is None:
        raise TuneError(f"no attempt ledger for song key {key[:12]}")
    row = next((a for a in ledger.get("attempts") or []
                if isinstance(a, dict) and a.get("key") == source), None)
    if row is None:
        raise TuneError("that source is not one the recorded run attempted")
    target = Target(str(ledger.get("artist") or ""),
                    str(ledger.get("title") or ""),
                    year=str(ledger.get("year") or ""))
    if not target.artist or not target.title:
        raise TuneError("the ledger entry carries no song identity")
    got = source_blob(source)
    if got is None:
        raise TuneError("those source bytes are no longer cached - re-tune first")
    blob, meta = got
    name = str(meta.get("name") or row.get("file") or "")
    log(f"[1/3] human pick: {name or row.get('title') or source[:12]} from "
        f"{row.get('uploader') or row.get('source') or '?'} "
        f"({blob.stat().st_size // (1024 * 1024)} MB)")
    log(f"      overruling: {row.get('gate') or 'delivered'} - "
        f"{row.get('why') or 'this is the copy the run delivered'}")
    tmp = Path(tempfile.mkdtemp(prefix="tunester-apply-"))
    try:
        src = _cache_hydrate(blob, meta, tmp, log)
        if src is None:
            raise TuneError("could not read the cached source")
        info = probe(src)
        if not info:
            raise TuneError("cached source has no decodable audio stream")
        log(f"      probed: {info['duration']:.0f}s, {info['sample_rate']} Hz, "
            f"{info['channels']} ch")
        # The outdir is this function's to create: `tune` makes it during
        # discovery, but an override runs with no discovery at all, and the HTTP
        # server only makes the one it was started with.
        try:
            outdir.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            raise TuneError(f"cannot create output dir {outdir}: {e}")
        dst = outdir / target_filename(target)
        log("[2/3] transcode -> MP3 160 kbps CBR / 44.1 kHz / stereo")
        transcode(src, dst, target)
        problems = check_output(dst, info["duration"])
        if problems:
            dst.unlink(missing_ok=True)
            raise TuneError("; ".join(problems))
        out_info = probe(dst) or {}
        log(f"[3/3] done -> {dst}")
        return Result(target.artist, target.title, target.year,
                      str(row.get("source") or ""),
                      str(row.get("url") or meta.get("url") or ""), dst,
                      "manual", out_info.get("duration", 0.0))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


DELIVERY_NAME_RE = re.compile(
    r"^(?P<artist>.+) - (?P<title>.+?)(?: \((?P<year>\d{4})\))?\.mp3$")


def seed_cache(outdir: Path, log=print) -> tuple[int, int, int]:
    """Copy an already-delivered MP3 library into the store so those songs
    never need fetching again. Only names that parse as the delivery name
    ("ARTIST - TITLE (YEAR).mp3") and files that still pass the output check
    are stored, so foreign MP3s in the output dir never enter the cache.
    The fingerprint gate runs here too (a library file is unverified user
    input): one that identifies as a different song or as a live take is
    not seeded. Zero coverage cannot be judged at seed time - no discovery
    ran, so there is no MusicBrainz anchor - those files are seeded and
    re-checked on the first cache hit, where the anchor exists.
    Files whose song is already in the store are counted separately, so a
    second run says plainly that nothing new went in.
    Returns (stored, skipped, already-stored)."""
    d = _cache_dir("deliveries", log)
    if d is None:
        raise TuneError(f"cache dir {CACHE_DEFAULT / 'deliveries'} unusable")
    try:
        files = sorted(outdir.glob("*.mp3"))
    except OSError as e:
        raise TuneError(f"cannot read output dir {outdir}: {e}")
    stored = skipped = known = 0
    for f in files:
        m = DELIVERY_NAME_RE.match(f.name)
        if not m:
            skipped += 1
            log(f"  skip {f.name}: not an \"ARTIST - TITLE (YEAR).mp3\" name")
            continue
        target = Target(m["artist"], m["title"], year=m["year"] or "")
        if _blob_known(d, _delivery_key(target)):
            known += 1
            continue
        problems = check_output(f, 0.0)
        if problems:
            skipped += 1
            log(f"  skip {f.name}: " + "; ".join(problems))
            continue
        ident = _acoustid_identify(f, target, log)
        if ident is not None:
            objection = _acoustid_objection(ident, target, 0.0)
            if objection:
                skipped += 1
                log(f"  skip {f.name}: {objection}")
                continue
        if _delivery_put(f, target, "", "", log):
            stored += 1
        else:
            skipped += 1
    return stored, skipped, known


def _archive_file_name(cand: Candidate) -> str:
    """File name an archive.org direct-link candidate serves, read from its
    URL path. Part of the cache identity so a put and its later lookup use the
    same key (the URL alone already identifies the bytes)."""
    return Path(urllib.parse.urlparse(cand.url).path).name


def download(cand: Candidate, tmp: Path, cookies: Path | None,
             target: Target, log, use_cache: bool = True) -> tuple[Path, str] | None:
    """Fetch a candidate into tmp (served from the download cache when it holds
    this source); return (file path, file name) or None. The file name is the
    per-file name the QC gate judges on a multi-track release, and is also the
    name part of the cache identity for that source.

    A successful fetch is published to the source store HERE, before any gate
    has judged it - the fetch (an NNTP multi-part pull, an yt-dlp run, an
    archive.org GET) is the slow, quota-spending part of a run, and a
    candidate that dies at the length anchor or the version gate costs the
    NEXT tune the same minutes unless its bytes are kept. Verification still
    runs on every hit (`_cache_hit` ffprobes the hydrated copy and the caller
    re-runs the full gate chain), so storing a rejected file only ever buys a
    fast second rejection; it never changes what gets delivered."""
    if cand.source == "archive":
        name = _archive_file_name(cand)
        got = _download_http(cand, tmp, log, name, use_cache)
        out = (got, name) if got else None
    elif cand.source == "nzb":
        out = _download_nzb(cand, tmp, target, log, use_cache)
    else:
        got = _download_yt(cand, tmp, cookies, log, use_cache)
        out = (got, "") if got else None
    if out is not None and use_cache:
        _cache_put(out[0], cand.url, out[1], log)
    return out

def _download_yt(cand: Candidate, tmp: Path, cookies: Path | None, log,
                 use_cache: bool = True) -> Path | None:
    for old in tmp.glob("src.*"):
        old.unlink(missing_ok=True)
    # One URL is one track for yt-dlp, so the URL alone identifies it. A hit
    # also skips the simulate precheck: the preview-only/short-upload checks
    # are what qualified this blob for the cache in the first place.
    if use_cache:
        got = _cache_hit(cand.url, "", tmp, log)
        if got is not None:
            log(f"        download cache hit ({got.stat().st_size // 1024} KB)")
            return got
    flags = ["--no-playlist", "-f", "ba/b", "--no-write-thumbnail",
             "--no-write-info-json", "--no-write-subs", "--no-warnings"]
    if cand.source.startswith("yt") and cookies:
        flags += ["--cookies", str(cookies)]
        ua = browser_user_agent()
        if ua:
            flags += ["--user-agent", ua]
    # Precheck: what will yt-dlp actually deliver? Catches preview-only
    # uploads (SoundCloud) whose search metadata shows only the preview length.
    try:
        sim = subprocess.run(
            [YTDLP, *flags, "--simulate", "--print", "%(duration)s|%(format_id)s",
             "--", cand.url], capture_output=True, timeout=120)
    except subprocess.TimeoutExpired:
        log("        precheck timed out")
        return None
    if sim.returncode != 0:
        err = sim.stderr.decode(errors="replace").strip().splitlines()
        log("        " + (err[-1] if err else f"precheck rc={sim.returncode}"))
        return None
    lines = sim.stdout.decode(errors="replace").strip().splitlines()
    if not lines:
        log("        precheck returned nothing")
        return None
    dur_str, _, fmt_id = lines[0].partition("|")
    if "preview" in fmt_id.lower():
        log(f"        preview-only upload ({fmt_id}); skipping")
        return None
    try:
        got = float(dur_str)
    except ValueError:
        got = 0.0
    if 0 < got < 45:
        log(f"        not a full track ({got:.0f}s); skipping")
        return None
    if cand.duration and got < 0.9 * float(cand.duration):
        log(f"        truncated source ({got:.0f}s of {cand.duration:.0f}s); skipping")
        return None
    out = tmp / "src.%(ext)s"
    cmd = [YTDLP, *flags, "--restrict-filenames", "-o", str(out), "--", cand.url]
    log(f"        downloading {cand.url}")
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=DOWNLOAD_TIMEOUT)
    except subprocess.TimeoutExpired:
        log("        download timed out")
        return None
    files = sorted(tmp.glob("src.*"))
    if proc.returncode != 0 or not files:
        err = proc.stderr.decode(errors="replace").strip().splitlines()
        log("        " + (err[-1] if err else f"yt-dlp rc={proc.returncode}"))
        return None
    return files[0]


def _download_http(cand: Candidate, tmp: Path, log, name: str,
                   use_cache: bool = True) -> Path | None:
    for old in tmp.glob("src.*"):
        old.unlink(missing_ok=True)
    # One URL is one file on archive.org, so the URL alone identifies it; the
    # URL-derived name rides along as the (stable) identity name.
    if use_cache:
        got = _cache_hit(cand.url, name, tmp, log)
        if got is not None:
            log(f"        download cache hit ({got.stat().st_size // 1024} KB)")
            return got
    ext = Path(urllib.parse.urlparse(cand.url).path).suffix.lower() or ".mp3"
    dst = tmp / f"src{ext}"
    log(f"        downloading {cand.url}")
    try:
        req = urllib.request.Request(cand.url, headers={"User-Agent": "tunester/1.0"})
        with urllib.request.urlopen(req, timeout=DOWNLOAD_TIMEOUT) as resp, \
                open(dst, "wb") as f:
            shutil.copyfileobj(resp, f)
    except Exception as e:
        log(f"        {e}")
        dst.unlink(missing_ok=True)
        return None
    return dst if dst.stat().st_size > 1024 else None


NZB_NS = "{http://www.newzbin.com/DTD/2003/nzb}"
NZB_AUDIO_EXTS = ("flac", "wav", "aiff", "aif", "mp3", "ogg", "m4a")
# Video containers whose audio track can be the studio recording (e.g. DDC
# music-video releases); only used when the release has no pure-audio file.
NZB_VIDEO_EXTS = ("mkv", "mp4", "m4v", "mov", "avi", "wmv", "flv", "webm")

# Archive containers that may wrap the media files (whole-release RAR/zip
# rips). When a release has no bare media file but has one of these, the
# whole set is fetched, par2-verified, extracted, and the track plucked.
NZB_ARCHIVE_EXTS = ("rar", "zip", "7z", "tar", "gz", "bz2", "xz", "tgz")
NZB_MAX_ARCHIVE = (int(os.environ.get("TUNESTER_NZB_MAX_ARCHIVE_MB", "1024"))
                   * 1024 * 1024)

# Last-resort compilation scan (runs only after every normal source is
# exhausted): browse nzb.life's whole audio catalog for the artist and
# judge each release by its NZB manifest, never by the release title. The
# comp that holds the song is titled after the COMP ('Greatest Hits', 'The
# Best Of + Vegas'), naming neither the song nor the original album - and a
# greatest-hits may not even be a real MusicBrainz album - so no
# artist+album or artist+title query can reach it. Bounded so the scan stays
# snappy: at most NZB_COMP_CHECKS manifests are read (getnzb is per-release
# and already cached; a cooldown or fetch miss just skips that release), and
# a tracklist sidecar is fetched only for a release with no media file that
# names the song.
NZB_COMP_CHECKS = int(os.environ.get("TUNESTER_NZB_COMP_CHECKS", "24"))
# Final fallback (cache sweep) read cap: manifests are small, local and
# already on disk, so the sweep is bounded by disk reads, not API calls.
NZB_CACHE_READS = int(os.environ.get("TUNESTER_NZB_CACHE_READS", "4000"))
# Text tracklists that name a release's tracks when its media file names do
# not: hash-volume comp boxes posted as `...::HASH::/...` whose every part
# decodes to `(1/1)`. A scene `.m3u`/`.cue`/`.foc` lists `NN - Title`.
NZB_SIDECAR_EXTS = ("m3u", "m3u8", "cue", "foc", "m3l", "txt", "nfo", "log")
NZB_SIDE_MAX = 512 * 1024  # a bigger sidecar is not a plain tracklist


# Usenet scaffolding that is never part of a file name: the part counter
# and yEnc banner a subject ends with, the brand tags (`[N3wZ]`, `[PRiVATE]`)
# and the obfuscation prefix (`\HASH\::`, `::/path/`, `HASH::/path/`) it
# starts with. Stripped only by the tier-3 fallback below, never from a name
# a stronger tier already produced.
_SUBJ_TAIL = re.compile(r"\s*(?:\(\d+/\d+\)|\[\d+\s*/\s*\d+\]|yEnc(?:\s+\d+)?|-\s*-?)\s*$",
                       re.I)
_SUBJ_HEAD = re.compile(
    r"^\s*(?:\[[^\]]{0,40}\]|<[^\s>]{0,40}>|"
    r"\\\\?[A-Za-z0-9]{4,24}\\\\?::|::(?:/[^\s/]+)+/?"
    r"|[A-Za-z0-9]{12,64}::(?:/[^\s/]+)*/?)[\s-]*")
_EXT_TAIL = re.compile(r"\.[A-Za-z0-9]{2,5}$")
# A bare extension (".nzb", ".par2") is not a name; a name needs a stem.
_STEM_EXT = re.compile(r"[^\s./]\.[A-Za-z0-9]{2,5}$")


def _nzb_file_name(subject: str) -> str:
    r"""Best-effort media file name from a part subject, strongest shape first:
      1. a quoted filename (`"03 - Song.flac"`);
      2. the longest (possibly nested) bracketed tag ending in a file
         extension - the shape
         `[PRiVATE]-[EnCrYpTnZb]-[NN-artist-title-grp.mp3]-[33/36] - "" yEnc
         ...` hides the real name in, because the quoted slot is left empty
         on purpose;
      3. the subject with its Usenet scaffolding peeled off (trailing part
         counter / yEnc banner, leading brand tag and `\HASH\::` / `::/path/`
         obfuscation prefix, `::/seg/seg` segments inside the name), accepted
         ONLY when what survives ends in a real file extension - the shape
         `\[N3wZ] \VWNgWR378528\::Metallica - Kill 'em All [1983-Flac 24Bit
         96Khz]04 - Jump In The Fire.flac (1/298)` and `David Bowie - Let's
         Dance (1983) - [03/17] - 01 Modern Love.flac (1/52)` hide the name
         in, and both used to distill to the meaningless part counter
         `(1/298)` / `(1/52)`, which made the whole release look like it had
         no files at all;
      4. the last token, as before.
    """
    m = re.search(r'"([^"]+?\.[a-z0-9]{2,5})"', subject, re.I)
    if m:
        return m.group(1)
    best = ""
    for i, ch in enumerate(subject):
        if ch != "[":
            continue
        depth, j = 1, i + 1
        while j < len(subject) and depth:
            if subject[j] == "[":
                depth += 1
            elif subject[j] == "]":
                depth -= 1
            j += 1
        if depth:
            continue
        g = subject[i + 1:j - 1]
        if _EXT_TAIL.search(g) and len(g) > len(best):
            best = g
    if best:
        return best
    # Tier 3: peel the scaffolding, take the remainder when it is a name.
    t = subject
    while True:
        m = _SUBJ_TAIL.search(t)
        if not m or m.start() == 0:
            break
        t = t[:m.start()]
    while True:
        m = _SUBJ_HEAD.match(t)
        if not m or not m.end():
            break
        t = t[m.end():]
    t = re.sub(r"::(?:/[^\s/]+)+/?", " ", t)  # hash path inside the name
    t = t.replace('"', "").strip()  # any quote left here is scaffolding
    if _STEM_EXT.search(t):
        return t
    parts = subject.split()
    return parts[-1] if parts else "file"

# Characters a single file name cannot carry: path separators (a `/` in a
# name makes `arc / name` a subpath of a directory that does not exist)
# plus NUL/control chars. Runs collapse to one `_` so no name grows a
# string of separators and the mapping stays pure.
_PART_UNSAFE_RE = re.compile(r"[/\\\x00-\x1f\x7f]+")


def sanitize_part_name(name: str) -> str:
    """Force a candidate part name to one flat file name: directory
    components and separator/control characters collapsed to `_`, leading
    and trailing dots/spaces stripped, `part` when nothing usable is
    left. Pure, so the same subject always maps to the same name and a
    re-fetch rebuilds the same layout."""
    return _PART_UNSAFE_RE.sub("_", name).strip(". ") or "part"


# Subjects collide after sanitizing: a xpost can post the same part twice
# and a plain write would overwrite the earlier part's bytes. Suffix the
# first free name with `.2`, `.3`, ...
def _unique_part_name(arc: Path, name: str, used: set[str]) -> str:
    """`name` with `.2`, `.3`, ... appended until neither `arc` nor `used`
    claims it. `used` also covers names reserved earlier in the same
    fetch; deterministic, so a re-fetch lays out the same names."""
    stem, n = name, 1
    while name in used or (arc / name).exists():
        n += 1
        name = f"{stem}.{n}"
    used.add(name)
    return name


# Raw-8bit yEnc variant (WtFnZb-style): part bytes are stored shifted by
# +0x2a, and stored bytes in {NUL, TAB, LF, CR, SP, '.', '='} are written as
# '=' + (b + 0x40). The stored stream is therefore free of 0x00/0x0a/0x0d,
# which keeps the CRLF line structure unambiguous.
YENC8_SHIFT = 0x2A
YENC8_ESC = 0x3D
YENC8_ESC_OFF = 0x40


def _yenc8_decode(stored: bytes) -> bytes:
    out = bytearray()
    j = 0
    n = len(stored)
    while j < n:
        b = stored[j]
        if b == YENC8_ESC:
            j += 1
            if j >= n:
                raise ValueError("dangling yEnc escape")
            out.append((stored[j] - YENC8_ESC_OFF) & 0xFF)
        else:
            out.append(b)
        j += 1
    return bytes((b - YENC8_SHIFT) & 0xFF for b in out)


def _yenc_part(body: list[bytes]) -> bytes | None:
    """One NNTP article body (raw-8bit yEnc, =ybegin/=ypart/=yend markers)
    -> raw part bytes, or None on structure/CRC error."""
    try:
        yend = next(i for i, l in enumerate(body)
                    if l.lstrip().startswith(b"=yend"))
        m = re.search(rb"pcrc32=([0-9a-fA-F]{8})", body[yend])
        pcrc = int(m.group(1), 16) if m else None
        start = 0
        for i, l in enumerate(body):
            ls = l.lstrip()
            if ls.startswith(b"=ypart"):
                start = i + 1
                break
            if ls.startswith(b"=ybegin"):
                start = i + 1
        stored = b"".join(body[start:yend])
        part = _yenc8_decode(stored)
    except (StopIteration, ValueError, IndexError):
        return None
    if pcrc is not None and zlib.crc32(part) != pcrc:
        return None
    return part


def _nzb_cache_path(release_hash: str) -> Path | None:
    """Persistent .nzb cache path. A release's NZB is static, so getnzb
    runs once per release, not per run."""
    d = Path(os.environ.get("TUNESTER_NZB_CACHE", "/data/.nzb-cache"))
    try:
        d.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    return d / f"{release_hash}.nzb"


def _nzb_manifest(cand: Candidate, log) -> bytes | None:
    """Fetch a release's NZB manifest; served from the persistent cache
    when available, so getnzb runs once per release."""
    cp = _nzb_cache_path(cand.url)
    if cp is not None:
        try:
            if cp.exists() and cp.stat().st_size > 0:
                hit = cp.read_bytes()
                if hit.lstrip().startswith(b"<?xml"):
                    return hit
        except OSError:
            pass
    try:
        manifest = _nzb_get(
            f"{NZB_API}/getnzb/{cand.url}.nzb&i={NZB_I}&r={NZB_APIKEY}",
            HTTP_TIMEOUT)
    except Exception as e:
        log(f"        NZB manifest fetch failed: {e}")
        return None
    if cp is not None:
        try:
            cp.write_bytes(manifest)
        except OSError:
            pass
    return manifest



def _core_title(title: str) -> str:
    """Song title with every bracketed segment (any family) dropped,
    normalized.

    Album rip track files carry the SHORT form of a song whose single/
    MusicBrainz title is long: the Licensed to Ill CD rips name the track
    `07 - Fight For Your Right.flac` and
    `07-beastie_boys-fight_for_your_right-rec.mp3`, while MusicBrainz and
    the single carry `(You Gotta) Fight for Your Right (To Party!)` - the
    parentheticals are dropped by the person who named the files, so no
    containment test that preserves them can ever match (2026-11-12: all
    10 Licensed to Ill releases, including three per-file CD rips, looked
    like they did not contain the song). Used only BELOW the exact-title
    tier, and only when at least 8 normalized characters survive: a
    3-word parenthetical tagline ("(I Need) You") is too loose to name a
    track.
    """
    prev = None
    t = title
    while t != prev:  # '(a (b) c)': drop innermost group outward
        prev = t
        t = _drop_groups_keep_content(t)
    core = _norm(t)
    return core if len(core) >= 8 else ""


def _title_hit(name: str, target: Target) -> int:
    """How strongly a file name names the target song: 2 = the exact
    title, 1 = the parenthetical-stripped title, 0 = neither.

    Tiers rather than one loosened test, because loosening must never
    steal a real match: when a release lists a file carrying the full
    title, that file ranks above every stripped-name file in the same
    release (the 12" named after its A-side is still never plucked for a
    B-side). 0 means "this file does not name the song" - an album check
    never plucks one, so a whole-album release whose listing has no
    matching name is still no candidate.
    """
    n = _norm(name)
    want = _norm(target.title)
    if want and want in n:
        return 2
    core = _core_title(target.title)
    if core and core != want and core in n:
        return 1
    return 0


def _nzb_album_file(manifest: bytes, target: Target,
                    bad) -> tuple[str, int] | None:
    """(name, hit tier) of the media file the pluck would select from this
    release - the same (title-hit, format, size) ranking `_download_nzb`
    applies to its own file list - or None when no file names the song
    (album pluck check). Files flagged censored/altered (remix packs etc.)
    are ignored. Tier 2 = the exact title, tier 1 = the parenthetical-
    stripped title - the form album rip track files actually use, see
    `_core_title`."""
    try:
        root = ET.fromstring(manifest)
    except ET.ParseError:
        return None
    best: tuple[tuple[int, int, int], str] | None = None
    for fe in root.findall(f"{NZB_NS}file"):
        subj = fe.get("subject") or fe.findtext(f"{NZB_NS}subject") or ""
        name = _nzb_file_name(subj)
        ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
        if ext not in NZB_AUDIO_EXTS + NZB_VIDEO_EXTS:
            continue
        if bad(name):
            continue
        tier = _title_hit(name, target)
        if not tier:
            continue
        fmt = {"flac": 3, "wav": 2, "aiff": 2, "aif": 2,
               "mp3": 1, "ogg": 1, "m4a": 1}.get(ext, 0)
        size = sum(int(se.get("bytes", 0))
                   for se in fe.findall(f"{NZB_NS}segments/{NZB_NS}segment"))
        rank = (tier, fmt, size)
        if best is None or rank > best[0]:
            best = (rank, name)
    if best is None:
        return None
    return best[1], best[0][0]


def _album_credit_names(target: Target, log) -> list[str]:
    """Artist names MusicBrainz credits pressings of `target.album` to,
    most-pressed first, with `target.artist` excluded; [] when unknown.

    The requested artist is not always the album's artist: a duet or
    featured track sits on the CO-ARTIST's album. "Phil Collins - Easy
    Lover" is track 6 of Philip Bailey's "Chinese Wall" (MusicBrainz
    credits the recording to 'Philip Bailey & Phil Collins'), so the album
    search under the requested artist - "Phil Collins Chinese Wall" -
    matches no scene release title at all, and the only genuine album rip
    on Usenet ("Philip Bailey-Chinese Wall-CD-FLAC-1984-CALiFLAC", carrying
    06-philip_bailey-easy_lover_(duet_with_phil_collins).flac) was never
    even a candidate (2026-11-12): the album cut stayed unreachable, so the
    349 s anchor-era cover take that the user heard as "some random dude
    pretending to sing it" is what the library kept.
    """
    if not target.album:
        return []
    recs = _mb_recordings(target.artist, target.title, log, limit=60,
                          inc="releases")
    if not recs:
        return []
    a, t, al = (_norm(target.artist), _norm(target.title),
                _norm(target.album))
    display: dict[str, str] = {}
    counts: dict[str, int] = {}
    for r in recs:
        if not _rec_title_ok(str(r.get("title") or ""), target.title):
            continue
        ac = _norm(" ".join(x.get("name", "")
                            for x in r.get("artist-credit", [])))
        if not (a in ac or ac in a):
            continue
        for rel in r.get("releases") or []:
            if _norm(str(rel.get("title") or "")) != al:
                continue
            for e in rel.get("artist-credit") or []:
                name = str(e.get("name") or "").strip()
                n = _norm(name)
                # 'Various Artists' compilations name no artist worth
                # searching; a name inside the target artist is the same
                # artist in another spelling and adds no release.
                if not n or n == "variousartists" or n in a or a in n:
                    continue
                display.setdefault(n, name)
                counts[n] = counts.get(n, 0) + 1
    return [display[n] for n in sorted(counts, key=lambda n: (-counts[n], n))]


def _nzb_album_cands(target: Target, seen: set[str],
                     log) -> list[Candidate]:
    """Extra nzb search by original album name + target year (so the
    original pressing outranks reissues); EVERY release whose NZB lists a
    clean media file naming the song is returned, best first (see the
    ordering below), and each is tried at download until one survives the
    duration/AcoustID gates. Returning only the first manifest match was
    wrong: a release can pass a name check and still fail the gates (a bad
    rip, an archive over the size cap), and the next album pressing is
    exactly the fallback wanted - not the non-album search hits. Up to 10
    releases are NZB-checked (cached manifests are free); bad-curation
    false fronts - e.g. 2014 reissues titled "(2001)" - can occupy the
    top ranks.

    Order: the strongest file-name hit in the release (full title before
    the parenthetical-stripped form, `_title_hit`), then lossless/audio
    format cues in the release title, then the target year, then newest.

    The album is searched under the target artist AND under the artists
    MusicBrainz credits its pressings to (`_album_credit_names`): scene
    releases are titled by the ALBUM's artist, and a duet sits on the
    co-artist's album, so "Phil Collins Chinese Wall" matches no release
    while "Philip Bailey Chinese Wall" finds the CD rip that contains the
    song."""
    if not target.album:
        return []
    src = next(s for s in SOURCES if s.kind == "nzb")
    names = [target.artist] + _album_credit_names(target, log)[:2]
    cands: list[Candidate] = []
    seen_urls: set[str] = set()
    for name in names:
        try:
            got = search_candidates(src, name, target.album, None,
                                    year=target.year, album=target.album,
                                    log=log)
        except Exception as e:
            log(f"      album search failed: {e}")
            continue
        for c in got:
            if c.url not in seen_urls:
                seen_urls.add(c.url)
                cands.append(c)
    if not cands:
        log("      album pluck: no release titled the album")
        return []
    bad = make_bad_filter(target.artist)

    def _rank(c):
        t = c.title.lower()
        return (target.album.lower() in t,
                "flac" in t or "wav" in t or "cd" in t,
                bool(target.year) and target.year in c.title,
                -c.posted)
    cands = sorted(cands, key=_rank, reverse=True)
    checked = 0
    hits: list[tuple[int, Candidate]] = []
    for c in cands:
        if checked >= 10:
            break
        if c.url in seen or not _norm(target.album) in _norm(c.title):
            continue
        if bad(c.title):
            continue
        log(f"      pluck check {checked + 1}: {c.title!r}")
        manifest = _nzb_manifest(c, log)
        checked += 1
        if manifest is None:
            continue
        found = _nzb_album_file(manifest, target, bad)
        if found:
            name, tier = found
            log(f"      album pluck: {name!r} found in {c.title!r}")
            hits.append((tier, c))
    if not hits:
        log("      album pluck: no release contained the track")
        return []
    # Best-first: `tune` tries these in order and moves to the next one
    # when a release dies at the download/verify stage, so a rip that
    # fails the gates yields to the next album pressing rather than to a
    # generic search hit. `_rank`'s last key is -posted: descending that
    # is the OLDEST release first - the original pressing.
    return [c for _hit, c in sorted(hits, key=lambda h: (h[0], _rank(h[1])),
                                    reverse=True)]


def _nzb_release_files(manifest: bytes) -> list[tuple[str, str, list]] | None:
    """(subject, group, [(msgid, enc)]) per file in an NZB manifest, or None
    on bad XML - the listing a release actually contains."""
    try:
        root = ET.fromstring(manifest)
    except ET.ParseError:
        return None
    files = []
    for fe in root.findall(f"{NZB_NS}file"):
        subj = fe.get("subject") or fe.findtext(f"{NZB_NS}subject") or ""
        grp = fe.findtext(f"{NZB_NS}groups/{NZB_NS}group") or ""
        segs = [(se.text.strip(), int(se.get("bytes", 0)))
                for se in fe.findall(f"{NZB_NS}segments/{NZB_NS}segment")]
        if segs:
            files.append((subj, grp, segs))
    return files


def _sidecar_track(text: str, target: Target) -> int:
    """Title-hit tier of a tracklist line: 2 = the exact title, 1 = the
    parenthetical-stripped title, 0 = not this song.

    A sidecar line is usually the bare track title ('Self Esteem') or
    'NN - Artist - Title'; both reduce to the same normalized containment
    tiers as `_title_hit`, so a compilation is admitted only when its
    tracklist genuinely names the song - never on which position the song
    happens to sit at (tracklists lie and tracks move)."""
    n = _norm(text)
    if not n:
        return 0
    want = _norm(target.title)
    if want and want in n:
        return 2
    core = _core_title(target.title)
    if core and core != want and core in n:
        return 1
    return 0


def _nzb_sidecar_text(files, log, url: str = "") -> str | None:
    """Fetch and decode the smallest small text sidecar (tracklist / nfo)
    of a release that has no media file naming the song, over NNTP - a
    single file, so a 120 MB hash-volume box costs a few KB here. None when
    the release has no fetchable sidecar (or the fetch fails).

    Served from the `nzb-text` store on a repeat: the identity is the GROUP
    plus the exact message-ids of the parts that were pulled, i.e. the
    Usenet articles themselves, which are immutable once posted. These
    entries carry NO expiry (`lookup_ttl("text")`), so the multi-part NNTP
    round-trip a compilation scan pays per candidate is paid once per
    release forever - a scan that re-runs after every cached delivery fails
    on the duration gate still reads the same tracklist without a fetch."""
    sides = []
    for subj, grp, segs in files:
        name = _nzb_file_name(subj)
        ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
        if ext not in NZB_SIDECAR_EXTS:
            continue
        size = sum(b for _, b in segs)
        if 0 < size <= NZB_SIDE_MAX:
            sides.append((size, len(segs), name, grp, segs))
    if not sides:
        return None
    # The SMALLEST qualifying sidecar, not the last one that qualified. The
    # ranking tuple existed but was never consulted, so a release carrying
    # a 200 KB .nfo beside a 900 B .m3u got the .nfo pulled whenever it
    # came later in the manifest - the size cap's whole point is that this
    # read costs KB. The pick also decides the cached identity below, so
    # the same posting yields the same key on every run either way.
    _size, _parts, name, grp, segs = min(sides)
    # Message-ids ARE the answer's identity: the same posting yields the
    # same articles, so a re-run reads the same bytes. `url` (the nzb.life
    # release id) goes into the sidecar's provenance, not the key, so the
    # text also serves when the same posting is reached from another query.
    qkey = ("nzbtext", grp or "", *[m for m, _ in sorted(
        (mid, _e) for mid, _e in segs)])

    def fetch() -> bytes | None:
        log(f"        reading tracklist {name!r} ({len(segs)} part(s))")
        try:
            import nntplib  # stdlib; absent from Python 3.14+ hosts
            conn = nntplib.NNTP_SSL(NNTP_HOST, NNTP_PORT, user=NNTP_USER,
                                    password=NNTP_PASS, timeout=30)
        except Exception as e:
            log(f"        sidecar NNTP connect failed: {e}")
            return None
        blob = b""
        try:
            if grp:
                try:
                    conn.group(grp)
                except Exception:
                    pass
            for mid, _enc in segs:
                try:
                    _resp, info = conn.body(f"<{mid}>")
                except Exception:
                    log(f"        sidecar part fetch failed: {name}")
                    return None
                part = _yenc_part(info.lines)
                if part is None:
                    return None
                blob += part
        finally:
            try:
                conn.quit()
            except Exception:
                pass
        return blob

    hit, blob = lookups.cached("text", qkey, fetch, log,
                               source=url or f"grp:{grp}",
                               sub=lookups.TEXT_STORE)
    if blob is None:
        return None
    for enc in ("utf-8", "cp437", "latin-1"):
        try:
            return blob.decode(enc)
        except UnicodeDecodeError:
            continue
    return blob.decode("latin-1", "replace")


def _nzb_comp_cands(target: Target, tried: set[str], log) -> list[Candidate]:
    """Last-resort compilation scan: when no normal source delivered the
    song, browse EVERY nzb.life audio release credited to the artist and
    admit the ones whose CONTENT holds it - judged by the NZB manifest,
    never the release title, because the release that carries the track is
    named after the COMP ('Greatest Hits', 'The Best Of + Vegas + Tweekend'),
    which names neither the song nor the original album and may not be a
    real album at all.

    Two content tiers, strongest first:
      2  a media file in the manifest names the song - the box lists its
         tracks by name ('Greatest Hits' posting `03..Self.Esteem.flac`);
      1  no media file names it but a tracklist sidecar (.m3u/.cue/.foc)
         does - the hash-volume comps whose parts all decode to `(1/1)`.

    A release is admitted on CONTENT only; which position the song sits at
    never decides, so every admitted release is downloaded and run through
    the duration/AcoustID gates exactly like a normal source. The original-
    album name, when known, only orders the releases tried (an album-titled
    box is the likeliest clean rip first) and is NEVER required, or a
    greatest-hits could not be reached. Capped at NZB_COMP_CHECKS manifest
    reads (cached after the first run) and never re-touches a release already
    tried this run."""
    try:
        browsed = nzb_artist_releases(target.artist, log)
    except Exception as e:
        log(f"      comp scan: artist browse failed: {e}")
        return []
    if not browsed:
        log("      comp scan: nzb.life has no audio release for this artist")
        return []
    bad = make_bad_filter(target.artist)
    # One release posted to several groups shows up many times: dedup by
    # URL and drop what was already attempted this run or is a
    # censored/altered title.
    # A greatest-hits/reissue prints the COMP's own years ('Greatest Hits
    # [2005] [RSD.2022]'), NOT the recording's, so NO year filter is applied
    # here: a 2022 pressing of a 1994 song is exactly what we want, and the
    # duration/AcoustID gates - not the title year - decide if it is the song.
    # The album name ranks but never filters.
    uniq: dict[str, Candidate] = {}
    for c in browsed:
        if c.url in tried or c.url in uniq or bad(c.title):
            continue
        uniq[c.url] = c
    if not uniq:
        log("      comp scan: nothing left to check (all tried or rejected)")
        return []
    cands = sorted(
        uniq.values(),
        key=lambda c: (bool(target.album) and _norm(target.album) in _norm(c.title),
                       "flac" in c.title.lower() or "wav" in c.title.lower(),
                       c.posted), reverse=True)
    log(f"      comp scan: browsing {len(cands)} artist release(s) "
        f"(manifest cap {NZB_COMP_CHECKS})")
    hits: list[tuple[int, Candidate]] = []
    checked = 0
    for c in cands:
        if checked >= NZB_COMP_CHECKS:
            log(f"      comp scan: manifest cap {NZB_COMP_CHECKS} reached "
                f"({len(cands) - checked} release(s) not checked)")
            break
        checked += 1
        manifest = _nzb_manifest(c, log)
        if manifest is None:
            continue  # getnzb cooldown or fetch error - skip this run
        found = _nzb_album_file(manifest, target, bad)
        if found:
            name, tier = found
            log(f"      comp scan: {name!r} names the song in {c.title!r}")
            hits.append((tier, c))
            continue
        # No media file names it: try the tracklist sidecar.
        files = _nzb_release_files(manifest)
        if not files:
            continue
        text = _nzb_sidecar_text(files, log, c.url)
        if text:
            for line in text.splitlines():
                if _sidecar_track(line, target):
                    log(f"      comp scan: tracklist names the song "
                        f"({line.strip()[:48]!r}) in {c.title!r}")
                    hits.append((1, c))
                    break
    if not hits:
        log("      comp scan: no artist release contained the song")
        return []
    # Best-first: content tier, then an album-titled box, then OLDEST post
    # (a genuine release predates re-uploads); `tune` then gate-checks each
    # and moves on when a release dies at download/verify.
    hits.sort(key=lambda h: (h[0],
                             bool(target.album) and _norm(target.album)
                             in _norm(h[1].title), -h[1].posted), reverse=True)
    return [c for _t, c in hits]


def _nzb_release_name(manifest: bytes, files) -> tuple[str, str]:
    r"""(release name, poster) that a manifest implies, for a release whose
    nzb.life search entry we never had - the cache sweep has only the NZB.
    The API's `<meta type="name">` when the NZB carries it (the NZB providers
    that post scene releases do); else the bracketed scene-style tag the
    subjects share (`[ System_Of_A_Down-Toxicity-2001-HiTS_iNT ]`); else the
    scaffolding-free text the subjects share (`David Bowie - Let's Dance
    (1983) - `, `\[N3wZ] \HASH\::Various Artists - Billboard Top Hits- 1982
    - Toto - `), which is how those posters encode the release. "" when the
    files share nothing - a hash-volume box posted file-by-file with no
    common header, where only the file names carry meaning."""
    name = ""
    poster = ""
    try:
        root = ET.fromstring(manifest)
        for me in root.findall(f"{NZB_NS}head/{NZB_NS}meta"):
            if (me.get("type") or "").lower() == "name":
                name = (me.text or "").strip()
                break
        for fe in root.findall(f"{NZB_NS}file"):
            if fe.get("poster"):
                poster = fe.get("poster")
                break
    except ET.ParseError:
        pass
    if name:
        return name.replace(".", " ").strip(), poster
    tags: list[str] = []
    heads: list[str] = []
    for subj, _grp, _segs in files:
        for m in re.finditer(r"\[\s*([^\]\[]{6,120}?)\s*\]", subj):
            g = m.group(1)
            # A scene release tag: hyphen-separated fields naming the
            # release (`System_Of_A_Down-Toxicity-2001-HiTS_iNT`). Reject
            # the spec tags that share the shape (`[1983-Flac 24Bit 96Khz]`,
            # `[96-24]`) - they start with digits and name nothing.
            if ("-" in g and not _EXT_TAIL.search(g) and "/" not in g
                    and g[:1].isalpha()):
                tags.append(g)
        i = subj.find('"')
        j = subj.lower().find("yenc")
        head = subj[:i if i > 0 else (j if j > 0 else len(subj))]
        head = re.sub(r"\[\s*\d+\s*/\s*\d+\s*\]", "", head)
        while True:  # peel each poster's obfuscation prefix first
            m = _SUBJ_HEAD.match(head)
            if not m or not m.end():
                break
            head = head[m.end():]
        while True:  # and its trailing part counter (`... .flac (1/298)`)
            m = _SUBJ_TAIL.search(head)
            if not m or m.start() == 0:
                break
            head = head[:m.start()]
        head = head.strip(" -")
        if len(head) >= 12:
            heads.append(head)
    if tags:
        top = collections.Counter(tags).most_common(1)[0][0]
        return top.replace("_", " ").strip(), poster
    if heads:
        # Every file of a release shares the release name: the longest
        # common prefix of the subjects IS that name, up to where the
        # per-file names start diverging.
        top = heads[0]
        for h in heads[1:]:
            k = 0
            while k < min(len(top), len(h)) and top[k] == h[k]:
                k += 1
            top = top[:k]
        top = top.strip(" -_")
        if len(top) >= 8:
            return top, poster
    return "", poster


def _nzb_cached_cands(target: Target, tried: set[str],
                     log) -> list[Candidate]:
    r"""Final fallback: sweep the persistent NZB manifest CACHE - every
    release this box has ever fetched, not just the ones the API will
    surface for this song's name or album - and admit the ones whose file
    names carry the song. The layers above can only judge releases a
    search returned, and nzb.life's search matches the RELEASE TITLE, so a
    release whose title names neither the song nor its album is invisible
    to them; the obfuscated posters are worse, since until `_nzb_file_name`
    learned the `\HASH\::Artist - Album - Track.flac` and bare-`01 Modern
    Love.flac (1/52)` shapes their whole file list distilled to part
    counters and the release looked empty. The manifest is already on disk
    and judging it costs no API call.

    Admission is by CONTENT, and it is strict:
      * a media file in the manifest must name the song at a `_title_hit`
        tier (exact title, or the parenthetical-stripped form) and survive
        the censored/altered filter - the same test the album pluck applies;
      * the artist must appear in that file name OR in the release name the
        manifest implies, so a VA box's `13 - Don't You Want Me.flac` (Human
        League) is not admitted for Human League's neighbour's song.
    Nothing is relaxed after admission: every hit goes back through
    `_try_candidates`, which runs the probe, the MusicBrainz length anchor,
    the AcoustID attribution/live veto and the LLM version gate exactly as
    written. A release that only LOOKS right by name dies there, so this
    layer widens what the gates get to judge; it never weakens them."""
    d = Path(os.environ.get("TUNESTER_NZB_CACHE", "/data/.nzb-cache"))
    try:
        names = sorted(d.glob("*.nzb"),
                       key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        return []
    if not names:
        return []
    bad = make_bad_filter(target.artist)
    artist = _norm(target.artist)
    hits: list[tuple[tuple[int, int, int, int, float], Candidate]] = []
    seen: set[str] = {u for u in tried}
    read = 0
    for cp in names[:NZB_CACHE_READS]:
        url = cp.stem
        if not re.fullmatch(r"[0-9a-fA-F]{8,64}", url) or url in seen:
            continue
        read += 1
        try:
            manifest = cp.read_bytes()
        except OSError:
            continue
        files = _nzb_release_files(manifest)
        if not files:
            continue
        found = _nzb_album_file(manifest, target, bad)
        if not found:
            continue
        fname, tier = found
        rname, poster = _nzb_release_name(manifest, files)
        if rname and bad(rname):
            continue
        # Artist attribution: the file name (scene names carry it:
        # `17-oingo_boingo-goodbye-goodbye.flac`) or the release name
        # (`[ Oingo_Boingo-Best_O_Boingo-CD-FLAC-1991-FORSAKEN ]`).
        if artist not in _norm(fname) and artist not in _norm(rname):
            continue
        posted = 0.0
        try:
            root = ET.fromstring(manifest)
            dates = [int(fe.get("date") or 0) for fe in root.findall(f"{NZB_NS}file")]
            posted = min([x for x in dates if x] or [0])
        except (ET.ParseError, ValueError):
            pass
        seen.add(url)
        log(f"      cache sweep: {fname!r} names the song in "
            f"{(rname or fname)!r} [{tier}]")
        cand = Candidate(source="nzb", url=url, title=rname or fname,
                         uploader=poster, posted=float(posted),
                         release=rname)
        rank = (tier,
                bool(target.album) and _norm(target.album) in _norm(rname),
                _norm(target.album) in _norm(fname) if target.album else 0,
                "flac" in (rname + fname).lower()
                or "wav" in (rname + fname).lower(),
                -posted)
        hits.append((rank, cand))
    if not hits:
        log(f"      cache sweep: no cached release named the song "
            f"({read} manifest(s) read)")
        return []
    hits.sort(key=lambda h: h[0], reverse=True)
    log(f"      cache sweep: {len(hits)} cached release(s) name the song "
        f"({read} manifest(s) read)")
    return [c for _r, c in hits]


def _download_nzb(cand: Candidate, tmp: Path, target: Target,
                  log, use_cache: bool = True) -> tuple[Path, str] | None:
    """Fetch an nzb.life release over NNTP; return (path, file name),
    or None. A video file is used when the release has no pure-audio
    file (audio extracted at transcode)."""
    for old in tmp.glob("src.*"):
        old.unlink(missing_ok=True)
    manifest = _nzb_manifest(cand, log)
    if manifest is None:
        return None
    try:
        root = ET.fromstring(manifest)
    except ET.ParseError as e:
        log(f"        bad NZB XML: {e}")
        return None
    files = []
    for fe in root.findall(f"{NZB_NS}file"):
        subj = fe.get("subject") or fe.findtext(f"{NZB_NS}subject") or ""
        grp = fe.findtext(f"{NZB_NS}groups/{NZB_NS}group") or ""
        segs = [(se.text.strip(), int(se.get("bytes", 0)))
                for se in fe.findall(f"{NZB_NS}segments/{NZB_NS}segment")]
        if segs:
            files.append((subj, grp, segs))
    audio = []
    video = []
    for subj, grp, segs in files:
        name = _nzb_file_name(subj)
        ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
        if ext in NZB_AUDIO_EXTS:
            audio.append((name, ext, grp, segs))
        elif ext in NZB_VIDEO_EXTS:
            video.append((name, ext, grp, segs))
    pool = audio or video
    if not pool:
        return _nzb_archive_pluck(files, cand.url, tmp, target, log, use_cache)

    bad = make_bad_filter(target.artist)
    ranked = []
    for item in pool:
        name, ext, _grp, segs = item
        if bad(name):
            continue
        size = sum(b for _, b in segs)
        hit = _title_hit(name, target)
        fmt = {"flac": 3, "wav": 2, "aiff": 2, "aif": 2,
               "mp3": 1, "ogg": 1, "m4a": 1}.get(ext, 0)
        ranked.append((hit, fmt, size, item))
    if not ranked:
        log("        no usable audio file in release (censored/altered only)")
        return None
    top_hit = max(r[0] for r in ranked)
    # Never fetch a non-matching track when the release also lists a
    # matching one: 12" rips are named after their A-side, and the
    # B-sides are different songs.
    final = [r for r in ranked if r[0] == top_hit]
    _, _, _, (name, ext, grp, segs) = max(final, key=lambda r: (r[1], r[2]))
    if use_cache:
        got = _cache_hit(cand.url, name, tmp, log)
        if got is not None:
            log(f"        download cache hit: {name} "
                f"({got.stat().st_size // 1024} KB); NNTP fetch skipped")
            return got, name
    if ext in NZB_VIDEO_EXTS:
        log(f"        NNTP fetch: {name} ({len(segs)} parts; video, "
            f"audio only transcoded)")
    else:
        log(f"        NNTP fetch: {name} ({len(segs)} parts)")
    try:
        import nntplib  # stdlib; absent from Python 3.14+ hosts
        conn = nntplib.NNTP_SSL(NNTP_HOST, NNTP_PORT, user=NNTP_USER,
                                password=NNTP_PASS, timeout=30)
    except Exception as e:
        log(f"        NNTP connect failed: {e}")
        return None
    if grp:
        try:
            conn.group(grp)
        except Exception as e:
            log(f"        group select failed ({grp}): {e}")
            conn.quit()
            return None
    try:
        blob = b""
        for n, (mid, _enc) in enumerate(segs, 1):
            try:
                _resp, info = conn.body(f"<{mid}>")
            except Exception as e:
                log(f"        part {n}/{len(segs)} failed: {e}")
                return None
            part = _yenc_part(info.lines)
            if part is None:
                log(f"        part {n}/{len(segs)}: yEnc/CRC error")
                return None
            blob += part
    finally:
        try:
            conn.quit()
        except Exception:
            pass
    if len(blob) < 1024:
        log("        decoded payload too small")
        return None
    out = tmp / f"src.{ext}"
    out.write_bytes(blob)
    return out, name


def _nzb_archive_pluck(files, url: str, tmp: Path, target: Target,
                       log, use_cache: bool = True) -> tuple[Path, str] | None:
    """The release has no bare media file: the audio is inside an archive
    (RAR/zip/7z) with recovery/parity files. Fetch the whole set over NNTP,
    verify (and repair) with par2 when present, extract with unar, then
    pluck the track with the same title-hit/format/size ranking as the
    bare-file path."""
    # Release-level cache: the plucked track is a deterministic function of
    # this release + the target title, so a track already plucked (and
    # verified) from this URL replays with identical bytes. The plucked file
    # name is only known after extraction, so the lookup matches on the
    # recorded release URL plus the same title-hit rule the pluck applies -
    # another song from the same album never reuses this entry.
    if use_cache:
        got = _cache_release_hit(url, target, tmp, log)
        if got is not None:
            return got
    total = sum(b for _s, _g, segs in files for _, b in segs)
    if total > NZB_MAX_ARCHIVE:
        log(f"        archive release too large: {total / 1e6:.0f} MB > "
            f"{NZB_MAX_ARCHIVE / 1e6:.0f} MB cap")
        return None
    log(f"        archive release: fetching whole set "
        f"({len(files)} files, ~{total / 1e6:.0f} MB)")
    arc = tmp / "arc"
    arc.mkdir(exist_ok=True)
    try:
        import nntplib  # stdlib; absent from Python 3.14+ hosts
        conn = nntplib.NNTP_SSL(NNTP_HOST, NNTP_PORT, user=NNTP_USER,
                                password=NNTP_PASS, timeout=30)
    except Exception as e:
        log(f"        NNTP connect failed: {e}")
        return None
    cur_grp = None
    used = set()  # part names already written this fetch
    try:
        for subj, grp, segs in files:
            if grp and grp != cur_grp:
                try:
                    conn.group(grp)
                except Exception as e:
                    log(f"        group select failed ({grp}): {e}")
                    return None
                cur_grp = grp
            blob = b""
            for n, (mid, _enc) in enumerate(segs, 1):
                try:
                    _resp, info = conn.body(f"<{mid}>")
                except Exception as e:
                    log(f"        part {n}/{len(segs)} failed: {e}")
                    return None
                part = _yenc_part(info.lines)
                if part is None:
                    log(f"        part {n}/{len(segs)}: yEnc/CRC error")
                    return None
                blob += part
            # Guard the last-token fallback: a bare-file release posts its
            # only yEnc part as `... yEnc 1518 (1/1)`, so `_nzb_file_name`
            # returns `(1/1)` and `arc / "(1/1)"` names a missing
            # subdirectory - ENOTDIR out of the write, reported by tune()
            # as "download failed", abandoning the whole release.
            pname = _unique_part_name(
                arc, sanitize_part_name(_nzb_file_name(subj)), used)
            (arc / pname).write_bytes(blob)
    finally:
        try:
            conn.quit()
        except Exception:
            pass
    par2 = next(arc.glob("*.par2"), None)
    if par2 is not None and shutil.which("par2"):
        proc = subprocess.run(["par2", "v", str(par2)], cwd=arc,
                              capture_output=True, timeout=900)
        out = (proc.stdout or b"").decode(errors="replace")
        if "repair is not required" in out:
            log("        par2: all files correct")
        else:
            log("        par2: problems found - repairing")
            subprocess.run(["par2", "r", str(par2)], cwd=arc,
                           capture_output=True, timeout=3600)
    archives = sorted(
        (p for p in arc.iterdir()
         if p.is_file()
         and p.name.rsplit(".", 1)[-1].lower() in NZB_ARCHIVE_EXTS),
        key=lambda p: p.name.lower())
    if not archives:
        log("        no archive file in release")
        return None
    primary = (next((p for p in archives
                     if p.name.lower().endswith(".part1.rar")), None)
               or next((p for p in archives if p.suffix.lower() == ".rar"),
                       archives[0]))
    if not shutil.which("unar"):
        log("        unar not installed; cannot extract archive")
        return None
    outdir = tmp / "arc_x"
    outdir.mkdir(exist_ok=True)
    proc = subprocess.run(["unar", "-f", "-o", str(outdir), str(primary)],
                          capture_output=True, timeout=3600)
    if proc.returncode != 0:
        err = proc.stderr.decode(errors="replace").strip().splitlines()
        log(f"        extraction failed: {err[-1] if err else 'unknown'}")
        return None
    audio = [p for p in outdir.rglob("*")
             if p.is_file() and p.suffix.lower().lstrip(".") in NZB_AUDIO_EXTS]
    if not audio:
        log("        no audio file in archive")
        return None
    bad = make_bad_filter(target.artist)
    ranked = []
    for p in audio:
        if bad(p.name):
            continue
        ext = p.suffix.lower().lstrip(".")
        fmt = {"flac": 3, "wav": 2, "aiff": 2, "aif": 2,
               "mp3": 1, "ogg": 1, "m4a": 1}.get(ext, 0)
        hit = _title_hit(p.name, target)
        ranked.append((hit, fmt, p.stat().st_size, p))
    if not ranked:
        log("        no usable audio file in archive (censored/altered only)")
        return None
    top_hit = max(r[0] for r in ranked)
    final = [r for r in ranked if r[0] == top_hit]
    _, _, _, best = max(final, key=lambda r: (r[1], r[2]))
    log(f"        archive pluck: {best.name}")
    return best, best.name


def _year_mismatch(title: str, year: str) -> bool:
    """True when the release title carries a concrete year more than 5
    years from the target year (a different era - e.g. a 2014 remix pack
    for a 2001 song, or a reissue whose tracklist changed). Single
    pressings within 5 years are the same studio cut, so they pass.
    Year-less titles are never rejected by this."""
    if not re.fullmatch(r"(19|20)\d{2}", year or ""):
        return False
    for m in re.finditer(r"(19\d{2}|20\d{2})", title):
        if abs(int(m.group(1)) - int(year)) > 5:
            return True
    return False


def _consensus_duration(artist: str, title: str, log) -> float | None:
    """Duration the other sources most agree on for this song
    (previews excluded); None when no sources agree. The canonical
    version is the length most uploads share, not the overall
    median - remixes and edits can dominate a search.

    No in-process memo any more: this is exactly what the answer store is
    for. The listings it reads are cached per source on the same artist +
    title query `tune` already ran, so a re-tune pays a store read per
    source instead of a yt-dlp run, and the memo survives the process."""
    durs = []
    for src in SOURCES:
        if src.kind == "nzb":
            continue
        try:
            for c in search_candidates(src, artist, title, None, log=log):
                if c.duration and c.duration > 45:
                    durs.append(float(c.duration))
        except Exception:
            pass
    durs.sort()
    best = []
    for d in durs:
        cluster = [x for x in durs if abs(x - d) <= 15.0]
        if len(cluster) > len(best):
            best = cluster
    if len(best) < 2:
        return None
    best.sort()
    return best[len(best) // 2]


def _fingerprint(path: Path) -> tuple[str, int] | None:
    """chromaprint (fpcalc) fingerprint + its duration, or None when fpcalc
    is missing, fails, or prints no usable pair. A real MP3 always yields a
    fingerprint, so None here is a TOOL failure, never a content verdict."""
    if not shutil.which("fpcalc"):
        return None
    try:
        proc = subprocess.run(["fpcalc", str(path)],
                              capture_output=True, timeout=300)
        if proc.returncode != 0:
            return None
        # fpcalc prints "FINGERPRINT=..." / "DURATION=..." text lines
        kv = {}
        for line in (proc.stdout or b"").decode(errors="replace").splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                kv[k.strip()] = v.strip()
        fp, dur = kv.get("FINGERPRINT", ""), int(kv.get("DURATION", "0"))
        if not fp or dur <= 0:
            return None
    except (OSError, ValueError):
        return None
    return fp, dur


def _acoustid_lookup(fp: str, dur: int, log) -> list[dict] | None:
    """AcoustID v2 result clusters for one fingerprint: the cluster list
    (possibly empty) on a real answer, or None when the SERVICE did not
    answer - bad key, timeout, malformed reply, or a 'queued' / rate-limited
    status that never clears in the retries. That distinction is the whole
    point: an empty list means "nobody has ever submitted these bytes"
    (content evidence against the file); None means "we do not know", and
    a flaky service must never condemn - or rescue - a file."""
    # The fingerprint + duration IS the question; the `client` key only
    # spends quota, so it stays out of the identity (a key rotation must not
    # invalidate every answer already stored). An EMPTY cluster list is a
    # real verdict - "nobody has ever submitted these bytes" - and is cached
    # like any other, because that is the content evidence a re-tune would
    # otherwise pay the API all over again to re-derive.
    qkey = ("acoustid", ACOUSTID_HOST, fp, str(dur))

    # The form body is rebuilt on every call: `client` is ACOUSTID_KEY read
    # here, and the qkey above deliberately omits it, so a key rotation costs
    # nothing that is already stored. Dropping this line while wrapping the
    # request in a closure once made EVERY lookup die inside its own
    # except-handler (an UnboundLocalError IS an Exception) and answer "the
    # service never responded" - which read as "no fingerprint gate needed"
    # and let every file through unjudged.
    body = urllib.parse.urlencode({
        "client": ACOUSTID_KEY, "fingerprint": fp, "duration": str(dur),
        "meta": "recordings", "format": "json"})
    def fetch() -> bytes | None:
        for attempt in range(4):
            try:
                req = urllib.request.Request(
                    f"https://{ACOUSTID_HOST}/v2/lookup",
                    data=body.encode("utf-8"),
                    headers={"User-Agent": BROWSER_UA,
                             "Content-Type":
                             "application/x-www-form-urlencoded"})
                with urllib.request.urlopen(req, timeout=30) as r:
                    d = json.load(r)
            except Exception:
                time.sleep(2.0 * (attempt + 1))
                continue
            status = d.get("status")
            if status == "ok":
                # ONLY an ok answer is publishable. 'queued' is AcoustID's
                # under-load answer (the audit run saw it repeatedly); a
                # blind reading of it as "no results" would condemn a
                # perfectly good file, and freezing it in the store would
                # condemn every later run too. Nothing is cached until a
                # retry actually gets status == "ok".
                return json.dumps({"results": d.get("results") or []}
                                  ).encode("utf-8")
            if status in ("queued", "out of service", None):
                time.sleep(3.0 * (attempt + 1))
                continue
            return None  # error status (bad key etc.): service failure
        return None

    hit, payload = lookups.cached("reference", qkey, fetch, log,
                                  source=f"https://{ACOUSTID_HOST}/v2/lookup")
    if payload is None:
        return None
    try:
        return json.loads(payload).get("results") or []
    except (ValueError, AttributeError):
        lookups.drop_key(lookups.API_STORE, qkey)
        log("      acoustid: cached reply was not JSON - re-fetching")
        return None


def _live_marked(title: str, dis: str) -> bool:
    """True when a MusicBrainz recording's own name claims a live take.
    The marker sits in the disambiguation comment as often as in the
    title ('Push (live)', 'Drive (live at Edgefest 2006)'), so BOTH are
    scanned; the word boundary avoids 'Never'/'Lives' false hits - 'No
    One Lives Forever' is not a live take."""
    return bool(re.search(r"\blive\b", f"{title} {dis}", re.I))


def _acoustid_credit_names(x) -> list[str]:
    """Attribution names carried by a MusicBrainz credit value,
    flattened recursively: a plain string; a dict with `name` and/or a
    nested `credit` (the join-phrase chain MusicBrainz uses for
    multi-artist credits); a list of those. In credit order."""
    if isinstance(x, str):
        return [x.strip()] if x.strip() else []
    if isinstance(x, dict):
        return _acoustid_credit_names(x.get("name")) \
            + _acoustid_credit_names(x.get("credit"))
    if isinstance(x, list):
        out: list[str] = []
        for item in x:
            out += _acoustid_credit_names(item)
        return out
    return []


def _acoustid_identify(path: Path, target: Target, log) -> dict | None:
    """Fingerprint `path` and ask AcoustID what it is. None when the check
    could not run (no key, fpcalc missing, service failure/queued) - the
    gate is SKIPPED then, never a verdict. Otherwise a verdict dict:

      matched: (artist, title, disambiguation, conf) of the highest-scoring
               cluster containing ANY MusicBrainz-linked recording that
               matches the target - artist is the CREDIT that matched
               it, not necessarily the recording's first credit (the
               credit scan below). A misattributed copy can rank first in
               the cluster (the genuine Men Without Hats "The Safety
               Dance" was outranked by a "SIRCH - Safety Dance" entry for
               the same audio, 2026-10-21), so every cluster is searched.
               All recordings in a cluster describe the SAME fingerprinted
               sound, so an equal score is a tie between attributions, not
               evidence: the NON-live attribution wins the tie (see
               _live_marked's tie-break in the loop below)
      best:    the top cluster score 0..1
      nrecs:   distinct MusicBrainz-LINKED recordings across all clusters;
               0 with best == 0.0 is zero coverage: nobody on AcoustID has
               these bytes. A well-known recording ALWAYS carries
               submissions, so for a catalogued target that is content
               evidence the file is not the recording its name claims;
               best > 0 with nrecs == 0 means the audio was seen before but
               carries no MusicBrainz identity - neutral, not evidence
      top:     'artist - title' of the first linked recording (what the
               file identifies as, for the reject reason)"""
    if not ACOUSTID_KEY:
        return None
    got = _fingerprint(path)
    if got is None:
        return None
    clusters = _acoustid_lookup(got[0], got[1], log)
    if clusters is None:
        return None
    best = 0.0
    matched: tuple[str, str, str, float] | None = None
    seen: set[str] = set()
    m_live = 0  # matched's live-mark, for the attribution tie-break
    nrecs = 0
    top = ""
    tnorm = _norm(target.artist)  # target artist, for the credit ranking
    for cl in clusters:
        conf = float(cl.get("score") or 0.0)
        best = max(best, conf)
        for rec in cl.get("recordings") or []:
            rid = str(rec.get("id") or "")
            if rid and rid in seen:
                continue
            if rid:
                seen.add(rid)
            artists = rec.get("artists") or []
            artist = str(artists[0].get("name") or "") if artists else ""
            title = str(rec.get("title") or "")
            if not title:
                continue
            nrecs += 1
            if not top:
                top = f"{artist} - {title}" if artist else title
            dis = str(rec.get("disambiguation") or "")
            # EVERY artist credit has to be scanned, not just artists[0]:
            # the AcoustID meta=recordings payload lists the recording's
            # MusicBrainz artist credits, and artists[0] is only the
            # FIRST of them. "Phil Collins - Easy Lover" is credited to
            # the duet 'Philip Bailey & Phil Collins' (the studio
            # recording sits on Philip Bailey's Chinese Wall), so a
            # first-credit-only test never matched the target anywhere in
            # the credit and the genuine 100% studio CD rip was rejected
            # as "identifies as Philip Bailey - Easy Lover" (2026-11-12)
            # - a famous single could never deliver. Any credit that
            # matches is the target. `top` still reports artists[0], so
            # a rejection names what the payload leads with.
            whole = " & ".join(_acoustid_credit_names(rec.get("credit")))
            # Best-matching credit wins: longest normalized containment
            # of the target artist, ties to the SHORTEST name - the
            # tightest attribution, so a matched duet logs as
            # 'Phil Collins - Easy Lover' rather than the whole credit
            # line. _acoustid_matches already proved one name contains
            # the other, so the containment length always exists.
            pick: str = ""
            pick_rank: tuple[int, int] | None = None
            for cand in (*_acoustid_credit_names(rec.get("artists")), whole):
                if not cand or not _acoustid_matches(cand, title, target):
                    continue
                nc = _norm(cand)
                hit = len(tnorm) if tnorm in nc else len(nc)
                cand_rank = (-hit, len(nc))
                if pick_rank is None or cand_rank < pick_rank:
                    pick, pick_rank = cand, cand_rank
            if pick:
                # Higher score wins; on the SAME score the non-live
                # attribution wins, because a near-identical live take is
                # routinely linked into the studio cluster: the official
                # Blink-182 "I Miss You" music video (studio master, 227s)
                # scores 0.985 against a cluster that lists 'I Miss You
                # (live in Minneapolis)' FIRST and five bare studio
                # recordings after it, so a first-wins rule picked the live
                # name and vetoed the proper-CD FLAC rip as "live"
                # (2026-11-11) - the very CD rips the pipeline is for.
                rank = (conf, 0 if _live_marked(title, dis) else 1)
                if matched is None or rank > (matched[3], m_live):
                    matched = (pick, title, dis, conf)
                    m_live = rank[1]
    return {"matched": matched, "best": best, "nrecs": nrecs, "top": top}


def _acoustid_matches(artist: str, title: str, target: Target) -> bool:
    if not artist or not title:
        return False
    artist_ok = (_norm(target.artist) in _norm(artist)
                 or _norm(artist) in _norm(target.artist))
    return artist_ok and (title_present(title, target.title)
                          or title_present(target.title, title))


def _acoustid_objection(ident: dict, target: Target,
                        expect: float) -> str:
    """Why this fingerprint verdict disqualifies the file, or '' to let it
    through (`expect`: the MusicBrainz studio-length anchor - >0 means
    MusicBrainz CATALOGUES this recording, which is what makes zero
    coverage meaningful).

      confident identification that is not the target  -> reject (a
          mislabeled file passes every name gate; the content is the only
          way to catch it)
      confident identification of a LIVE take of the target -> reject: the
          deliverable is the studio CD recording (a target that is itself
          a live recording - rare - is exempt). The live marker often sits
          in the recording's disambiguation comment instead of the title
          ('Push (live)', 'Drive (live at Edgefest 2006)'), so BOTH are
          scanned, and \\b avoids 'Never'/'Lives' false hits - 'No One
          Lives Forever' is not a live take.
          The veto therefore fires only when NO equal-scoring studio-
          attribution exists (identify's tie-break, above); a cluster that
          carries both attributions delivers as the studio recording.
      zero coverage (no cluster at all) when the song IS catalogued
          -> reject: a recorded famous song always has submissions, so
          bytes nobody ever submitted are not that recording (the
          Blink-182 "I Miss You" Vevo master that had been swapped for
          someone else's performance, 2026-11-11, fingerprinted to
          nothing while the real recording identifies at 0.97+). An
          uncatalogued song can legitimately have zero submissions -
          there it stays a warning.
    TUNESTER_ACOUSTID_REQUIRE=0 downgrades the last one to a warning; the
    identity mismatches stay rejections (they are positive evidence, not
    absence of evidence)."""
    best, nrecs = ident["best"], ident["nrecs"]
    matched = ident["matched"]
    if matched:
        id_artist, id_title, id_dis, conf = matched
        if conf >= ACOUSTID_MIN_CONF:
            if _live_marked(id_title, id_dis) \
                    and not re.search(r"\blive\b", target.title, re.I):
                return (f"fingerprint identifies a LIVE version "
                        f"({id_artist} - {id_title}, conf "
                        f"{conf * 100:.0f}%)")
        return ""
    if best >= ACOUSTID_MIN_CONF and nrecs:
        return (f"fingerprint identifies as {ident['top']} (conf "
                f"{best * 100:.0f}%)")
    if best == 0.0 and not nrecs and expect and ACOUSTID_REQUIRE:
        return ("no AcoustID coverage: these bytes match no submitted "
                f"recording, but {target.artist} - {target.title} is "
                f"catalogued (~{expect:.0f}s on MusicBrainz)")
    return ""


def verify_download(path: Path, cand: Candidate, target: Target,
                    llm: LLM, use_llm: bool, log,
                    file_name: str = "", facts: dict | None = None
                    ) -> tuple[bool, str, str]:
    """(ok, gate, reason). gate: 'probe' | 'duration' | 'acoustid' | 'llm'
    | 'filter-only'.

    Pass a dict as `facts` to collect WHY this candidate was judged the way it
    was - the probed length, the anchor it was measured against and where that
    came from, the fingerprint verdict, the LLM's own answer - for the attempt
    ledger a human reads before overruling a gate. Filled on the way out, so a
    REJECTED candidate records the facts that rejected it; never read back by
    anything in the pipeline."""
    def _fact(k: str, v) -> None:
        if facts is not None:
            facts[k] = v
    info = probe(path)
    if not info:
        return False, "probe", "no decodable audio stream"
    if info["duration"] < 20:
        return False, "probe", f"too short ({info['duration']:.0f}s) - preview or clip"
    if cand.duration and info["duration"] < 0.9 * float(cand.duration):
        return False, "probe", (
            f"truncated: {info['duration']:.0f}s of {cand.duration:.0f}s "
            "(preview or partial upload)")
    _fact("duration", info["duration"])
    # Duration anchor: the length the target STUDIO recording is expected
    # to have, applied to EVERY candidate - not only self-report-free
    # ones. An archive.org concert taper carries its OWN tracklen, so
    # gating this on `not cand.duration` let a 362s ob1995 taper clear a
    # 314s studio target: it compared 362s against the taper's own 362s
    # and never against the studio length. cand.duration's only job is
    # the truncation check just above. With a known year only the
    # year-dated MusicBrainz length is trusted (a remix-era length must
    # not veto the studio cut), so a 0 mb_duration means "no anchor",
    # not a veto.
    if target.year:
        expect = target.mb_duration
        why = "MusicBrainz"
    else:
        expect = target.mb_duration or _consensus_duration(
            target.artist, target.title, log)
        why = "MusicBrainz/other sources"
    _fact("anchor", expect or None)
    _fact("anchor_from", why)
    # Objective facts the LLM cannot see, recorded here for the version
    # veto below: whether the length agrees with the studio anchor, and
    # (set in the AcoustID block) whether the fingerprint proves a clean
    # match to the studio recording rather than a live take.
    anchored = bool(expect and abs(info["duration"] - expect)
                    <= DURATION_TOL_FRAC * expect)
    if expect and abs(info["duration"] - expect) > DURATION_TOL_FRAC * expect:
        return False, "duration", (
            f"{info['duration']:.0f}s vs ~{expect:.0f}s per {why}")
    studio_confirmed = False
    ident = _acoustid_identify(path, target, log)
    _fact("acoustid", _acoustid_brief(ident))
    if ident is None:
        log("        acoustid: unavailable - gate skipped")
    else:
        objection = _acoustid_objection(ident, target, expect)
        if objection:
            return False, "acoustid", objection
        matched = ident["matched"]
        if matched and matched[3] >= ACOUSTID_MIN_CONF:
            id_artist, id_title, id_dis, conf = matched
            log(f"        acoustid: {id_artist} - {id_title} "
                f"(conf {conf * 100:.0f}%) - matches target")
            studio_confirmed = True
        elif matched:
            log(f"        acoustid: {matched[0]} - {matched[1]} at conf "
                f"{matched[3] * 100:.0f}% < "
                f"{ACOUSTID_MIN_CONF * 100:.0f}% - studio/live not proven")
        elif ident["best"] == 0.0 and not ident["nrecs"]:
            log("        acoustid: zero coverage, no MusicBrainz anchor "
                "(uncatalogued song) - gate skipped")
        else:
            # Audio someone fingerprinted before, but with no
            # MusicBrainz-linked identity (or only a weak one): could be
            # the target recording submitted unlinked, could be something
            # else. Not evidence either way; the name gates and the LLM
            # decide.
            log(f"        acoustid: best conf {ident['best'] * 100:.0f}%, "
                "no matching linked recording - gate skipped")


    if not (use_llm and llm):
        return True, "filter-only", ""
    extra = f'\nsource_file="{file_name}"' if file_name else ""
    # The archive item title (the collection the file was plucked from)
    # disambiguates a studio album rip from a same-song, same-length
    # concert taper whose per-file name is just "Skin".
    if cand.release and _norm(cand.release) != _norm(cand.title):
        extra += f'\nsource_collection="{cand.release}"'
    if path.suffix.lstrip(".").lower() in NZB_VIDEO_EXTS:
        extra += "\nsource=video release (only the audio track is judged)"
    user = (
        f'target_artist="{target.artist}"\n'
        f'target_title="{target.title}"\n'
        f'downloaded_title="{cand.title}"\n'
        f'downloaded_uploader="{cand.uploader}"\n'
        f"downloaded_duration_sec={info['duration']:.0f}"
        + extra
    )
    try:
        d = llm.chat_json(VERIFY_SYSTEM, user)
    except LLMError as e:
        _fact("llm", {"error": str(e)[:200]})
        log(f"        LLM gate unavailable ({e}); proceeding filter-only")
        return True, "filter-only", ""
    version = str(d.get("version") or "unknown")
    _fact("llm", {"version": version, "match": bool(d.get("match")),
                  "reason": str(d.get("reason") or "")[:400]})
    # A 'live' claim is the one veto an objective fingerprint can refute,
    # and it is checked BEFORE the match flag: the QC prompt tells the
    # model to answer "match=false AND version=live" for a live album, so
    # a name-based live claim almost always arrives with match=false and
    # would otherwise die on the match flag below. The AcoustID block
    # above only sets studio_confirmed for a high-confidence fingerprint
    # match to a NON-live recording (it rejects a live-identified one
    # outright), so studio_confirmed + anchored is content proof of the
    # studio cut the audio-blind LLM cannot see - it invented 'live' from
    # the file name for MusicBrainz-Studio album rips (Oingo Boingo "Dark
    # at the End of the Tunnel") at 96-98% fingerprint confidence. A
    # genuine live take fails the length anchor and is never confirmed,
    # so this overrule only rescues the fingerprint-verified studio rip.
    if version == "live" and studio_confirmed and anchored:
        log(f"        acoustid ({id_artist} - {id_title}, "
            f"conf {conf * 100:.0f}%) confirms the studio recording; "
            f"overriding LLM '{version}' veto")
        return True, "acoustid", (
            "fingerprint + studio-anchor length confirm the studio "
            f"recording; LLM '{version}' veto overruled")
    if not d.get("match"):
        return False, "llm", f"{version}: {d.get('reason', 'rejected')}"
    # The match flag is not trusted on its own: the LLM sometimes
    # answers match=true while labeling the version live/cover/
    # remix. Only the studio CD recording is a deliverable, so the
    # version vocabulary is enforced regardless of the match flag.
    if version in ("clean", "radio", "live", "cover", "remix"):
        return False, "llm", (
            f"{version}: " + (d.get("reason") or "not a studio recording"))
    return True, "llm", ""


def transcode(src: Path, dst: Path, target: Target) -> None:
    cmd = [FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-i", str(src),
           "-vn", "-c:a", "libmp3lame", "-b:a", "160k", "-ar", "44100", "-ac", "2",
           "-write_xing", "1",
           "-metadata", f"title={target.title}",
           "-metadata", f"artist={target.artist}"]
    tag_year = target.cd_year or target.year
    if tag_year:
        cmd += ["-metadata", f"date={tag_year}"]
    cmd += [str(dst)]
    proc = subprocess.run(cmd, capture_output=True, timeout=DOWNLOAD_TIMEOUT)
    if proc.returncode != 0 or not dst.exists():
        err = proc.stderr.decode(errors="replace").strip().splitlines()
        raise TuneError("transcode failed: " + (err[-1] if err else "unknown error"))


def check_output(mp3: Path, src_dur: float) -> list[str]:
    """Re-verify the final MP3 meets the delivery spec."""
    p = probe(mp3)
    if not p:
        return ["output: no decodable audio stream"]
    problems = []
    if p["sample_rate"] != 44100:
        problems.append(f"output: sample_rate {p['sample_rate']} != 44100")
    if p["channels"] != 2:
        problems.append(f"output: channels {p['channels']} != 2")
    if not (150_000 <= p["bit_rate"] <= 170_000):
        problems.append(f"output: bit_rate {p['bit_rate']} not ~160k CBR")
    if src_dur and abs(p["duration"] - src_dur) > max(3.0, 0.05 * src_dur):
        problems.append(
            f"output: duration {p['duration']:.0f}s vs source {src_dur:.0f}s")
    proc = subprocess.run([FFMPEG, "-v", "error", "-f", "null", "-", "-i", str(mp3)],
                          capture_output=True, timeout=DOWNLOAD_TIMEOUT)
    if proc.returncode != 0:
        problems.append("output: full-decode check failed")
    return problems


def sanitize_name(s: str) -> str:
    s = re.sub(r'[\\/:*?"<>|\x00-\x1f]', " ", s)
    s = re.sub(r"\s+", " ", s).strip(" .")
    return s[:180].rstrip(" .") or "untitled"


def target_filename(target: Target) -> str:
    name = f"{target.artist} - {target.title}"
    tag_year = target.cd_year or target.year
    if tag_year:
        name += f" ({tag_year})"
    return sanitize_name(name) + ".mp3"


def _try_candidates(cands, tmp: Path, cookies, target: Target, llm, opts,
                    dst: Path, log, tried: set[str],
                    runlog: RunLog | None = None) -> Result | None:
    """Download -> verify -> transcode each candidate in order; return the
    first Result that survives every gate, or None when none does.

    Every attempted release URL is recorded in `tried` so the last-resort
    compilation scan never re-fetches a release this run already touched.
    A candidate that dies at download, verification, transcode or the
    output check is dropped and the next one tried: the search ends only at
    the first copy that passes the gates, never at the first name match
    (a confident match is a verified file, not a title that looked right).

    With a `runlog`, each candidate that was FETCHED (every one, including the
    ones that died at a gate) is recorded in it with the verdict that decided
    it. A candidate opens its own `lookups.record_scope`, so the provenance of
    the fingerprint / length / LLM answers is attached to the release they
    judged rather than to the run: the panel shows the evidence per copy, not a
    pile of lookups whose subject is guesswork.
    """
    for cand in cands:
        tried.add(cand.url)
        row = {"source": cand.source, "uploader": cand.uploader,
               "title": cand.title, "url": cand.url, "file": "",
               "release": cand.release or None,
               "posted": cand.posted or None,
               "reported": cand.duration or None}
        own: list = []

        def _note(result: str, gate: str, why: str,
                  facts: dict | None = None) -> None:
            if runlog is None:
                return
            row.update(facts or {})
            runlog.note(row, cand, own, result, gate, why)
        row["store"] = "source"  # where the audition bytes live (see `source_blob`)

        log(f"      try: {cand.title!r} <- {cand.uploader or '?'}")
        with lookups.record_scope(own):
            try:
                got = download(cand, tmp, cookies, target, log, opts.use_cache)
            except Exception as e:
                log(f"      download failed: {e}")
                _note("failed", "download", str(e)[:300])
                continue
            if got is None:
                # Not a fetch error: the source refused to serve a whole track
                # (preview-only upload, truncated, precheck failure). Worth a
                # row - "this release never fetches" is a fact about it.
                log("      nothing usable from that source")
                _note("failed", "fetch", "the source served no usable audio")
                continue
            path, fname = got
            row["file"] = fname
            facts: dict = {}
            ok, gate, why = verify_download(path, cand, target, llm,
                                            opts.use_llm, log, fname,
                                            facts=facts)
        if not ok:
            log(f"      REJECTED [{gate}]: {why}")
            _note("rejected", gate, why, facts)
            path.unlink(missing_ok=True)
            continue
        log(f"[3/5] verified uncensored studio recording [{gate}]")
        log("[4/5] transcode -> MP3 160 kbps CBR / 44.1 kHz / stereo")
        try:
            transcode(path, dst, target)
        except TuneError as e:
            log(f"      {e}")
            _note("failed", "transcode", str(e)[:300], facts)
            path.unlink(missing_ok=True)
            continue
        info = probe(path) or {}
        problems = check_output(dst, info.get("duration", 0.0))
        if problems:
            log("      " + "; ".join(problems))
            _note("failed", "output", "; ".join(problems)[:300], facts)
            dst.unlink(missing_ok=True)
            path.unlink(missing_ok=True)
            continue
        if opts.use_cache:
            # The SOURCE bytes were already published by `download` at fetch
            # time (that store keeps what was fetched, gates re-run on every
            # hit); only the finished MP3 is stored here, because the
            # delivery store is keyed by the TARGET - it answers "what did
            # this song name resolve to", which no pre-gate fetch could know.
            _delivery_put(dst, target, cand.source, cand.url, log)
        out_info = probe(dst) or {}
        # The reason travels with a pass too: "delivered [acoustid]" means
        # nothing to a human weighing an overrule until the row also says WHY that
        # gate accepted (the fingerprint + anchor note below).
        _note("delivered", gate, why, facts)
        log(f"[5/5] done -> {dst}")
        return Result(target.artist, target.title,
                      target.cd_year or target.year,
                      cand.source, cand.url, dst, gate,
                      out_info.get("duration", 0.0))
    return None


def tune(raw: str, opts: Options | None = None, llm: LLM | None = None,
         log=print) -> Result:
    """Run the full pipeline. Returns a Result or raises TuneError."""
    opts = opts or Options()
    llm = llm if llm is not None else LLM(log=log)
    # `--no-cache` covers the answer store too, not just the media blobs.
    # The scope is context-local, so a web-server tune cannot switch off a
    # sibling job's caching (see `lookups.enabled_scope`).
    with lookups.enabled_scope(opts.use_cache):
        return _tune(raw, opts, llm, log)


def _tune(raw: str, opts: Options, llm: LLM, log) -> Result:
    """One run, plus its attempt ledger (see `_attempts_put`).

    The ledger is written on EVERY exit - the delivery, the honest "nothing
    verified", and a death partway through - because the run a human needs to
    read is the one that delivered nothing, and even a partial record of how far
    it got is worth reading. The `record_scope` opened here is the RUN-level
    sink: it collects the provenance of every answer looked up OUTSIDE one
    candidate's verification (discovery's pins and MusicBrainz lookups, each
    source's search, the compilation browse, the manifest sweep). Each candidate
    run swaps in a nested sink of its own (`_try_candidates`), so per-copy
    evidence is never mixed into the run's."""
    runlog = RunLog(raw=raw, started=time.time())
    try:
        with lookups.record_scope(runlog.answers):
            got = _tune_body(raw, opts, llm, log, runlog)
    except BaseException as e:  # the ledger first, then the caller's error
        runlog.record("failed", str(e), log)
        raise
    runlog.record("delivered", "", log)
    return got


def _tune_body(raw: str, opts: Options, llm: LLM, log,
               runlog: RunLog) -> Result:
    """The search itself; `runlog` collects what it fetched and judged."""
    cookies = find_cookies(opts.cookies)

    log(f"[1/5] discover: {raw!r}")
    target = discover(raw, llm, opts.use_llm, log)
    runlog.target = target
    tag_year = target.cd_year or target.year
    log(f"      -> {target.artist} - {target.title}"
        + (f" ({tag_year})" if tag_year else " (year unknown)")
        + (f" [{target.album}]" if target.album else ""))

    outdir = opts.outdir
    try:
        outdir.mkdir(parents=True, exist_ok=True)
    except PermissionError as e:
        raise TuneError(f"cannot create output dir {outdir}: {e}", target=target)
    dst = outdir / target_filename(target)

    # Already in the store? Then this song was found, verified and encoded
    # once: hand the same file back and skip the search, the fetch and the
    # transcode. The stored name wins over this run's guess at the tag year
    # (the key is artist+title precisely because that year is fuzzy), and the
    # copy is re-checked against the output spec before it lands anywhere.
    if opts.use_cache:
        hit = _delivery_get(target, outdir, log)
        if hit is not None:
            dst, meta, dur = hit
            log(f"[2/5] cache hit: {target.artist} - {target.title} is already "
                f"in the store - no search, no fetch, no transcode")
            log(f"      from {meta.get('source') or 'a previous run'}: "
                f"{meta.get('url') or ''}")
            # A cache hit IS an evidence-backed verdict - this box found,
            # fingerprint-checked and encoded this song once - so it gets a
            # ledger row too, carrying the provenance of this hit's re-checks
            # (the fingerprint AcoustID answer, the anchor lookup): what the
            # panel shows for a tuned track is the copy that is in the store and
            # the day its identification was answered, not just "cached".
            held = delivery_blob(_delivery_key(target))
            runlog.attempts.append({
                "source": str(meta.get("source") or ""),
                "uploader": "", "title": "the copy already in the store",
                "url": str(meta.get("url") or ""),
                "file": str(meta.get("name") or ""), "release": None,
                "posted": None, "reported": None,
                "store": "delivery", "key": _delivery_key(target),
                "ext": "mp3",
                "bytes": held[0].stat().st_size if held else None,
                "result": "delivered", "gate": "cache", "why": None,
                "duration": dur,
                "answers": _answers_brief(runlog.answers),
            })
            log(f"[5/5] done -> {dst}")
            return Result(target.artist, target.title,
                          str(meta.get("year") or tag_year),
                          str(meta.get("source") or ""),
                          str(meta.get("url") or ""), dst, "cache", dur)

    tmp = Path(tempfile.mkdtemp(prefix="tunester-"))
    sources = [s for s in SOURCES if not opts.source or s.id == opts.source]
    # Every release URL this run actually attempted; the last-resort
    # compilation scan never re-fetches one of these.
    tried: set[str] = set()
    runlog.attempts = []      # a cache miss searched; the rows are the search's

    try:
        for src in sources:
            log(f"[2/5] source: {src.label}")
            if src.kind == "nzb" and not nzb_configured():
                log("      not configured (TUNESTER_NZB_APIKEY/TUNESTER_NNTP_*); skipping")
                continue
            try:
                cands = search_candidates(src, target.artist, target.title,
                                          cookies, year=target.year,
                                          album=target.album, log=log)
            except Exception as e:
                log(f"      search failed: {e}")
                continue
            usable = pick(cands, target.artist, target.title)
            if target.year:
                usable = [c for c in usable
                          if not _year_mismatch(c.title, target.year)]
            log(f"      {len(cands)} found, {len(usable)} usable "
                f"after censored/altered filter")
            if src.kind == "nzb":
                # Pluck candidate first: the original album is the
                # canonical source and its candidate is already
                # manifest-verified to contain the track.
                usable = _nzb_album_cands(
                    target, {c.url for c in cands}, log) + usable
            if not usable:
                continue
            got = _try_candidates(usable[:TRIALS_PER_SOURCE], tmp, cookies,
                                  target, llm, opts, dst, log, tried, runlog)
            if got is not None:
                return got
        if any(s.kind == "nzb" for s in sources) and nzb_configured():
            # Nothing under the song's own name or its original album
            # delivered a verified copy. Last resort: browse the artist's
            # whole audio catalog and gate-check the compilations that
            # contain the track but are named after the COMP, not the song
            # (or its album) - see `_nzb_comp_cands`.
            log("[2/5] last resort: scanning the artist's releases for a "
                "compilation that contains the song")
            comp = _nzb_comp_cands(target, tried, log)
            got = _try_candidates(comp[:TRIALS_PER_SOURCE], tmp, cookies,
                                  target, llm, opts, dst, log, tried, runlog)
            if got is not None:
                return got
            # The artist browse reaches only releases nzb.life indexes under
            # the artist's own name. Final layer: sweep the manifest cache -
            # every release this box has ever fetched - for file names that
            # carry the song, and let the gates judge them.
            log("[2/5] final fallback: sweeping the cached NZB manifests "
                "for a release whose file names carry the song")
            swept = _nzb_cached_cands(target, tried, log)
            got = _try_candidates(swept[:TRIALS_PER_SOURCE], tmp, cookies,
                                  target, llm, opts, dst, log, tried, runlog)
            if got is not None:
                return got
        raise TuneError("all sources exhausted - no verified uncensored copy found",
                        target=target)
    finally:
        if not opts.keep_source:
            shutil.rmtree(tmp, ignore_errors=True)
