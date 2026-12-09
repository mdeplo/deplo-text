"""Header reconstruction for smart squash, format-agnostic.

Every subpage copy carries a header row (row 0) with 32 displayable characters,
laid out differently by every broadcaster: page number, service name, date and a
clock in any order and format. Nothing here assumes a layout:

- the clock is found by trying every position and shape (HH?MM?SS, HH?MM with any
  separator) and keeping the one whose readings agree with the passing of time in
  the stream (packet number / packets per second, also estimated from the data);
- the stream is split into continuous segments where clock - time is constant:
  a jump means the recording was paused or cut (reported as segments);
- columns that are the same on every page of a segment (service name, date,
  separators) are rebuilt by a vote over all headers of that segment;
- the remaining columns (page number, page-specific text) are voted among the
  copies of the subpage;
- the clock of each output subpage is computed for its last complete copy.

If no clock is found, or the stream has no steady rate (deconvolve without
--keep-empty), clocks are left as voted and a message says so.
"""

import math
import sys
from collections import Counter, defaultdict

import numpy as np

from .coding import parity_encode

DIGITS = set(range(0x30, 0x3a))


def _hdr(sp):
    return np.array(sp.header.displayable[:], dtype=np.uint8) & 0x7f


def _page_label(sp):
    return sp.addr.split(':')[0].upper()


def collect(groups):
    """All header copies: packet numbers (N,), displayable chars (N, 32), page labels (N,)."""
    nums, disp, pages = [], [], []
    for g in groups:
        for sp in g:
            n = sp.numbers[0]
            if n < 0:
                continue
            nums.append(int(n))
            disp.append(_hdr(sp))
            pages.append(_page_label(sp))
    if not nums:
        return np.zeros(0, np.int64), np.zeros((0, 32), np.uint8), np.zeros(0, '<U3')
    order = np.argsort(nums)
    return np.array(nums)[order], np.stack(disp)[order], np.array(pages)[order]


def find_page_field(disp, pages, min_share=0.3):
    """Column where the broadcaster writes the page number, if any (format-agnostic):
    the 3 columns that equal the Hamming page number in many headers of decimal pages."""
    dec = np.array([p.isdigit() for p in pages])
    if dec.sum() < 50:
        return None
    d = disp[dec]
    lab = np.array([[ord(c) for c in p] for p in pages[dec]], dtype=np.uint8)
    best = None
    for c in range(0, 30):
        share = (d[:, c:c + 3] == lab).all(axis=1).mean()
        if best is None or share > best[0]:
            best = (share, c)
    return best[1] if best and best[0] >= min_share else None


# --------------------------------------------------------------------------- clock layout

class ClockLayout(object):
    """Where the clock is in the header: start column, field columns, resolution."""

    def __init__(self, start, fields, resolution):
        self.start = start
        self.fields = fields          # column offsets (from start) of HH, MM[, SS]
        self.resolution = resolution  # 1 (with seconds) or 60 (HH:MM)
        self.width = fields[-1] + 2

    def parse(self, disp):
        """Seconds of day for every header, -1 where unreadable."""
        cols = [disp[:, self.start + f:self.start + f + 2].astype(np.int64) - 0x30 for f in self.fields]
        ok = np.ones(len(disp), bool)
        for c in cols:
            ok &= ((c >= 0) & (c <= 9)).all(axis=1)
        vals = [np.where(ok, c[:, 0] * 10 + c[:, 1], 0) for c in cols]
        ok &= vals[0] < 24
        for v in vals[1:]:
            ok &= v < 60
        secs = vals[0] * 3600 + vals[1] * 60 + (vals[2] if len(vals) > 2 else 0)
        return np.where(ok, secs, -1)

    def render(self, seconds, template):
        """Clock characters for seconds of day, separators from the template columns."""
        s = int(seconds) % 86400
        parts = [s // 3600, s % 3600 // 60, s % 60][:len(self.fields)]
        out = template[self.start:self.start + self.width].copy()
        for f, v in zip(self.fields, parts):
            out[f] = 0x30 + v // 10
            out[f + 1] = 0x30 + v % 10
        return out

    def columns(self):
        return [self.start + f + k for f in self.fields for k in (0, 1)]

    def __repr__(self):
        shape = ':'.join(['HH', 'MM', 'SS'][:len(self.fields)])
        return f'{shape} at column {self.start}'


def candidate_layouts():
    for start in range(0, 32):
        if start + 8 <= 32:
            yield ClockLayout(start, (0, 3, 6), 1)       # HH?MM?SS
        if start + 5 <= 32:
            yield ClockLayout(start, (0, 3), 60)         # HH?MM
        if start + 6 <= 32:
            yield ClockLayout(start, (0, 2, 4), 1)       # HHMMSS


def estimate_rate(n, t, resolution, rng, tries=40000):
    """Packets per second from pairs of readings (mode of the pairwise slope)."""
    if len(n) < 50:
        return None
    a = rng.integers(0, len(n), tries)
    b = rng.integers(0, len(n), tries)
    dn = n[b] - n[a]
    dt = t[b] - t[a]
    sel = (dn > 0) & (dt > 4 * resolution) & (dt < 600)
    if sel.sum() < 50:
        return None
    rate = dn[sel] / dt[sel]
    rate = rate[(rate > 50) & (rate < 5000)]
    if len(rate) < 50:
        return None
    hist, edges = np.histogram(np.log(rate), bins=400)
    k = hist.argmax()
    peak = math.exp((edges[k] + edges[k + 1]) / 2)
    near = rate[np.abs(rate / peak - 1) < 0.02]
    return float(np.median(near)) if len(near) else None


def find_segments(n, t, rate, resolution, min_support):
    """Clusters of constant offset = t - n/rate. Returns list of dict(offset, first, last, count)."""
    off = t - n / rate
    tol = 2.0 if resolution == 1 else 61.0
    remaining = np.ones(len(off), bool)
    segs = []
    while remaining.sum() >= min_support:
        o = off[remaining]
        bins = np.round(o / tol).astype(np.int64)
        vals, counts = np.unique(bins, return_counts=True)
        # merge each bin with its neighbours to catch values on a bin edge
        cnt = Counter(dict(zip(vals, counts)))
        best = max(vals, key=lambda v: cnt[v - 1] + cnt[v] + cnt[v + 1])
        centre = np.median(o[np.abs(bins - best) <= 1])
        inl = remaining & (np.abs(off - centre) <= tol)
        if inl.sum() < min_support:
            break
        span = n[inl]
        # true offset: readings are floor(time), so offsets lie in (O - res, O]
        exact = float(np.percentile(off[inl], 95))
        segs.append(dict(offset=exact, first=int(span.min()), last=int(span.max()),
                         count=int(inl.sum()), inliers=inl))
        remaining &= ~inl
    return segs


def select_segments(segs, max_overlap=0.02):
    """Real segments follow each other; clusters made by systematic digit errors
    (13 read as 23 = +10 h) overlap a real one in time. Greedy by support, no overlap."""
    chosen = []
    for s in sorted(segs, key=lambda s: -s['count']):
        span = s['last'] - s['first'] + 1
        clash = False
        for c in chosen:
            ov = min(s['last'], c['last']) - max(s['first'], c['first']) + 1
            if ov > max_overlap * min(span, c['last'] - c['first'] + 1):
                clash = True
                break
        if not clash:
            chosen.append(s)
    return sorted(chosen, key=lambda s: s['first'])


def detect_clock(n, disp, verbose=True):
    """Find layout, rate and segments. Returns (layout, rate, segments, support) or None."""
    rng = np.random.default_rng(0)
    best = None
    for lay in candidate_layouts():
        t = lay.parse(disp)
        ok = t >= 0
        if ok.sum() < 50:
            continue
        rate = estimate_rate(n[ok], t[ok], lay.resolution, rng)
        if not rate:
            continue
        min_support = max(20, int(0.003 * ok.sum()))
        segs = select_segments(find_segments(n[ok], t[ok].astype(float), rate, lay.resolution, min_support))
        support = sum(s['count'] for s in segs)
        # seconds carry 60x the information of minutes: prefer them unless much weaker
        score = support * (4.0 if lay.resolution == 1 else 1.0)
        if best is None or score > best[0]:
            best = (score, lay, rate, segs, support, int(ok.sum()))
    if best is None:
        return None
    _, lay, rate, segs, support, readable = best
    if support < 50 or support < 0.02 * len(n):
        return None
    return lay, rate, segs, support, readable


def order_segments(segs, n_all):
    """Segments are already non-overlapping and sorted: set the boundaries."""
    clean = sorted(segs, key=lambda s: s['first'])
    for a, b in zip(clean, clean[1:]):
        a['end'] = b['start'] = (a['last'] + b['first']) // 2
    if clean:
        clean[0]['start'] = int(n_all.min())
        clean[-1]['end'] = int(n_all.max()) + 1
    return clean


def segment_of(n, segs):
    starts = np.array([s['start'] for s in segs])
    return np.clip(np.searchsorted(starts, n, side='right') - 1, 0, len(segs) - 1)


# --------------------------------------------------------------------------- reconstruction

def fmt(sec):
    sec = int(sec) % 86400
    return f'{sec // 3600:02d}:{sec % 3600 // 60:02d}:{sec % 60:02d}'


class HeaderModel(object):

    def __init__(self, groups, fixed_share=0.5, log=None):
        self.log = log or (lambda m: print(m, file=sys.stderr))
        self.n, self.disp, self.pages = collect(groups)
        self.clock = None
        self.segments = []
        if len(self.n) == 0:
            return
        found = detect_clock(self.n, self.disp)
        if found is None:
            self.log('header: nessun orologio riconoscibile, intestazioni solo votate')
            self.segments = [dict(start=int(self.n.min()), end=int(self.n.max()) + 1, offset=None)]
        else:
            lay, rate, segs, support, readable = found
            self.clock, self.rate = lay, rate
            self.segments = order_segments(segs, self.n)
            self.log(f'header: orologio {lay}, {rate:.1f} pacchetti/s, '
                     f'{support}/{readable} letture coerenti, {len(self.segments)} segmenti')
        seg = segment_of(self.n, self.segments)
        clock_cols = set(self.clock.columns()) if self.clock else set()
        for k, s in enumerate(self.segments):
            d = self.disp[seg == k]
            s['n_headers'] = len(d)
            s['page_col'] = find_page_field(d, self.pages[seg == k])
            tmpl = np.full(32, 0x20, np.uint8)
            fixed = np.zeros(32, bool)
            for c in range(32):
                if len(d) == 0:
                    continue
                vals, cnt = np.unique(d[:, c], return_counts=True)
                j = cnt.argmax()
                tmpl[c] = vals[j]
                fixed[c] = cnt[j] / len(d) >= fixed_share and c not in clock_cols
            s['template'] = tmpl
            s['fixed'] = fixed

    def time_of(self, n):
        if not self.clock:
            return None
        s = self.segments[segment_of(np.array([n]), self.segments)[0]]
        return s['offset'] + n / self.rate

    # ---- integration with the smart squash
    def prepare(self, groups):
        """Small per-page data kept after the copies are freed: column votes, last complete copy."""
        pre = []
        for g in groups:
            arr = np.stack([_hdr(sp) for sp in g])
            votes = np.stack([np.bincount(arr[:, c], minlength=128) for c in range(32)])
            rows = [sum(sp.has_packet(r) for r in range(1, 25)) for sp in g]
            full = max(rows)
            nums = [int(sp.numbers[0]) for sp, r in zip(g, rows) if r == full and sp.numbers[0] >= 0]
            if not nums:
                nums = [int(sp.numbers[0]) for sp in g if sp.numbers[0] >= 0]
            pre.append((votes, max(nums) if nums else -1, _page_label(g[0])))
        return pre

    def fix_templates(self, engine):
        """Correct the fixed text of every segment with the confusion model and dictionary."""
        if engine is None or len(self.n) == 0:
            return
        seg = segment_of(self.n, self.segments)
        for k, s in enumerate(self.segments):
            d = self.disp[seg == k]
            if len(d) == 0:
                continue
            votes = [dict((int(v), float(c)) for v, c in zip(*np.unique(d[:, col], return_counts=True)))
                     for col in range(32)]
            fixed_text = engine.correct_template(votes)
            # On bad tapes a letter of the service name can stay below 50% (E read as J
            # half of the time): letters count as fixed from 25% of the headers. Digits
            # (page numbers) still need a clear majority.
            clock_cols = set(self.clock.columns()) if self.clock else set()
            for col in range(32):
                if col in clock_cols:
                    continue
                share = (d[:, col] == fixed_text[col]).mean()
                is_letter = chr(int(fixed_text[col])).isalpha()
                if share >= 0.5 or (is_letter and share >= 0.25):
                    s['fixed'][col] = True
            s['template'] = np.where(s['fixed'], fixed_text, s['template']).astype(np.uint8)

    def apply(self, squashed, pre, min_match=0.6):
        """Rewrite the displayable header of every squashed subpage.

        Safety: the segment template is used only if the page's own copies agree with it
        on the fixed columns (another channel's header is never forced on a page)."""
        stats = Counter()
        for sp, (votes, n_last, page) in zip(squashed, pre):
            out = votes.argmax(axis=1).astype(np.uint8)
            if n_last < 0 or not self.segments:
                stats['solo voto'] += 1
            else:
                seg = self.segments[segment_of(np.array([n_last]), self.segments)[0]]
                fx = seg['fixed']
                match = (out[fx] == seg['template'][fx]).mean() if fx.any() else 0.0
                share = votes[fx, :][np.arange(fx.sum()), seg['template'][fx]].sum() / max(votes[fx].sum(), 1) if fx.any() else 0.0
                if fx.any() and max(match, share) >= min_match:
                    out[fx] = seg['template'][fx]
                    pc = seg.get('page_col')
                    if pc is not None and page.isdigit():
                        out[pc:pc + 3] = [ord(c) for c in page]
                    if self.clock and seg.get('offset') is not None:
                        t = seg['offset'] + n_last / self.rate
                        if self.clock.resolution == 60:
                            t = (t // 60) * 60
                        c0 = self.clock.start
                        out[c0:c0 + self.clock.width] = self.clock.render(math.floor(t + 1e-6), seg['template'])
                        stats['ricostruite con ora'] += 1
                    else:
                        stats['ricostruite senza ora'] += 1
                else:
                    stats['formato diverso, solo voto'] += 1
            sp.header.displayable[:] = parity_encode(out)
        self.log('header: ' + ', '.join(f'{k} {v}' for k, v in stats.items()))
        return stats

    def write_segments(self, path):
        with open(path, 'w', encoding='utf-8') as f:
            f.write('segmento\tpacchetto_inizio\tpacchetto_fine\tora_inizio\tora_fine\tdurata_s\t'
                    'salto_dal_precedente_s\tintestazioni\tletture_orologio\n')
            prev_end_time = None
            for k, s in enumerate(self.segments):
                if s.get('offset') is None:
                    f.write(f'{k + 1}\t{s["start"]}\t{s["end"]}\t\t\t\t\t{s.get("n_headers", 0)}\t\n')
                    continue
                t0 = s['offset'] + s['start'] / self.rate
                t1 = s['offset'] + s['end'] / self.rate
                jump = '' if prev_end_time is None else f'{t0 - prev_end_time:.0f}'
                f.write(f'{k + 1}\t{s["start"]}\t{s["end"]}\t{fmt(t0)}\t{fmt(t1)}\t{t1 - t0:.0f}\t'
                        f'{jump}\t{s.get("n_headers", 0)}\t{s["count"]}\n')
                prev_end_time = t1

    def summary(self):
        lines = []
        for k, s in enumerate(self.segments):
            if s.get('offset') is None:
                continue
            t0 = s['offset'] + s['start'] / self.rate
            t1 = s['offset'] + s['end'] / self.rate
            tm = s['template'].copy()
            if self.clock:
                c0 = self.clock.start
                tm[c0:c0 + self.clock.width] = self.clock.render(math.floor(t0), s['template'])
            text = bytes(int(c) if c >= 0x20 else 0x20 for c in tm).decode('latin-1')
            lines.append(f'  segmento {k + 1}: {fmt(t0)} → {fmt(t1)}  "{text}"')
        return '\n'.join(lines)


