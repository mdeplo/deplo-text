"""Smart squash: context-aware selection of the best copy of every character.

The standard squash keeps, for every byte position, the most common value among
the duplicate copies of a subpage. This module keeps the whole vote instead and
decides with more information:

1. Weighted vote per position: copies with a parity error count much less.
2. Template vote across pages: rows that repeat on many pages of a magazine
   (logos, banners, frames, footers) are voted over all of them. This repairs
   mosaic graphics and colour/control codes, which a dictionary cannot check.
3. Word-level decoding (noisy channel): for every word, candidate spellings are
   built from the per-position vote plus a confusion model learned from the
   capture itself (e.g. e->i, I->J, M->U). Candidates are scored by
   P(observations | word) x P(word), using word frequencies of the language.
   Words split across lines with a hyphen are evaluated joined.
4. Real-word errors that a spell checker cannot see (delli -> delle) are fixed
   when the capture shows a systematic confusion and the alternative is far more
   frequent.

The same engine works on an already squashed stream (one copy per subpage):
see the `teletext fix` command.
"""

import math
import os
import re
from collections import Counter, defaultdict

import numpy as np

from .coding import parity_encode

# --------------------------------------------------------------------------- charset

NATIONAL = {
    'it': {0x23: '£', 0x24: '$', 0x40: 'é', 0x5B: '°', 0x5C: 'ç', 0x5D: '→',
           0x5E: '↑', 0x5F: '#', 0x60: 'ù', 0x7B: 'à', 0x7C: 'ò', 0x7D: 'è', 0x7E: 'ì'},
    'en': {0x23: '£', 0x5B: '←', 0x5C: '½', 0x5D: '→', 0x5E: '↑', 0x5F: '#',
           0x60: '—', 0x7B: '¼', 0x7C: '‖', 0x7D: '¾', 0x7E: '÷'},
}

LETTERS = {
    'it': 'abcdefghijklmnopqrstuvwxyzàèéìòù',
    'en': 'abcdefghijklmnopqrstuvwxyz',
}

ACCENTED = set('àèéìòùç')


def parity_ok(b):
    return bin(int(b)).count('1') % 2 == 1


def ham7(a, b):
    return bin((a ^ b) & 0x7f).count('1')


# --------------------------------------------------------------------------- language

def _load_hunspell(path):
    words = set()
    try:
        with open(path, encoding='utf-8', errors='ignore') as f:
            next(f, None)
            for line in f:
                w = line.split('/')[0].strip()
                if w:
                    words.add(w.lower())
    except (FileNotFoundError, TypeError):
        pass
    return words


def _load_tsv(path):
    d = {}
    if path and os.path.exists(path):
        with open(path, encoding='utf-8') as f:
            for line in f:
                if line.startswith('#') or '\t' not in line:
                    continue
                k, v = line.rstrip('\n').split('\t')[:2]
                if len(k) == len(v) and k != v:
                    d[k] = v
    return d


DATA_DIR = os.path.join(os.path.dirname(__file__), 'smartdata')


class Language(object):
    """Word knowledge: frequency (wordfreq), hunspell word list, elision rules."""

    ELISION = {
        'it': {'l', 'd', 'c', 's', 'm', 't', 'v', 'n', 'un', 'dell', 'dall', 'all', 'nell', 'sull',
               'coll', 'quest', 'quell', 'bell', 'sant', 'po', 'tutt', 'cos', 'com', 'dov', 'senz',
               'anch', 'qual', 'buon', 'nessun', 'ciascun', 'alcun', 'mezz', 'quand', 'sott',
               'grand', 'nient', 'trent', 'vent', 'quarant', 'cinquant', 'sessant', 'settant',
               'ottant', 'novant', 'dev', 'gl', 'ch', 'tant', 'quant', 'altr', 'ciascun', 'neanch'},
        'en': set(),
    }
    ACC_END = {
        'it': {'piu', 'perche', 'citta', 'e', 'gia', 'cosi', 'pero', 'puo', 'societa', 'novita',
               'attivita', 'universita', 'qualita', 'eta', 'tv', 'po', 'realta', 'verita', 'liberta',
               'specialita', 'lunedi', 'martedi', 'mercoledi', 'giovedi', 'venerdi', 'benche',
               'affinche', 'poiche', 'caffe', 'cioe', 'pieta', 'meta', 'sanita', 'comunita', 'identita'},
        'en': set(),
    }
    # function words where a capture with systematic e->i reads a valid but wrong word
    FUNC_EI = {
        'it': {'li': 'le', 'ni': 'ne', 'alli': 'alle', 'delli': 'delle', 'dalli': 'dalle',
               'nelli': 'nelle', 'sulli': 'sulle', 'dil': 'del', 'tri': 'tre', 'iro': 'ero',
               'setti': 'sette', 'divi': 'devi', 'rite': 'rete'},
        'en': {},
    }

    def __init__(self, lang='it', hunspell=None, extra_words=None):
        try:
            from wordfreq import get_frequency_dict
        except ModuleNotFoundError:
            raise ModuleNotFoundError('smart squash needs wordfreq: pip install wordfreq', name='wordfreq')
        # Whole vocabularies loaded once: candidate checks become dict lookups instead of
        # wordfreq calls (thousands of candidates per word on bad tapes).
        self._freq = get_frequency_dict(lang, 'best')
        self._freq_en = get_frequency_dict('en', 'best') if lang != 'en' else {}
        self.lang = lang
        if hunspell is None:
            loc = {'it': 'it_IT', 'en': 'en_GB'}.get(lang, lang)
            hunspell = f'/usr/share/hunspell/{loc}.dic'
        self.hun = _load_hunspell(hunspell)
        self.extra = set(w.lower() for w in (extra_words or []))
        self.elision = self.ELISION.get(lang, set())
        self.acc_end = self.ACC_END.get(lang, set())
        self.func_ei = self.FUNC_EI.get(lang, {})

    @staticmethod
    def _z(freq):
        return math.log10(freq * 1e9) if freq > 0 else 0.0

    def zipf(self, w):
        return self._z(self._freq.get(w.lower(), 0.0))

    def score(self, w):
        # No cache: with the vocabularies in memory this is two dict lookups, and caching
        # every candidate spelling (millions on bad tapes) used several GB of RAM.
        w = w.lower()
        if w in self.extra:
            return 4.0
        f = self._freq.get(w, 0.0)
        s = math.log10(f * 1e9) if f > 0 else 0.0
        if self._freq_en:
            fe = self._freq_en.get(w, 0.0)
            if fe > 0:
                s = max(s, math.log10(fe * 1e9) - 0.5)
        if s < 1.0 and w in self.hun:
            s = 1.5
        return s

    def known(self, w):
        if not all(c.isalpha() or c == "'" for c in w):
            return False
        if w.count("'") > 1:
            return False
        if "'" in w:
            left, right = w.split("'")
            l = left.lower()
            if right == '':
                return l in self.acc_end or (self.score(left) >= 2.5 and l.endswith(('ta', 'tu', 'che')))
            if l not in self.elision:
                return False
            if len(l) == 1 and l not in ('l', 'd') and not (l == 'c' and right.lower()[:1] in 'èe'):
                return False
            if self.lang == 'it' and right[:1].lower() not in 'aeiouhàèéìòù':
                return False
            return len(right) >= 3 and self.score(right) >= 2.5
        return self.score(w) >= 1.5 or (len(w) <= 2 and self.score(w) >= 3.0)

    def word_score(self, w):
        parts = [p for p in w.split("'") if p]
        if not parts:
            return 0.0
        return sum(self.score(p) for p in parts) / len(parts)


# --------------------------------------------------------------------------- cells

class Cell(object):
    """One character position: the copies that were read there."""
    __slots__ = ('obs', 'votes', 'n')

    def __init__(self, votes):
        # votes: dict byte7 -> weight
        self.votes = votes
        self.n = sum(votes.values())
        self.obs = max(votes.items(), key=lambda kv: kv[1])[0] if votes else 0x20

    def share(self, c):
        return self.votes.get(c, 0.0) / self.n if self.n else 0.0


def vote_cells(arr, bad_weight=0.1):
    """arr: (copies, 40) uint8 with parity. Returns list of 40 Cells."""
    cells = []
    for col in range(arr.shape[1]):
        v = defaultdict(float)
        for b in arr[:, col]:
            v[int(b) & 0x7f] += 1.0 if parity_ok(b) else bad_weight
        cells.append(Cell(dict(v)))
    return cells


# --------------------------------------------------------------------------- confusion model

class ConfusionModel(object):
    """P(read o | true c), learned from the capture, with a bit-distance prior."""

    PRIOR = {1: 0.02, 2: 0.004, 3: 0.0005}

    def __init__(self):
        self.conf = Counter()
        self.tot = Counter()

    def learn(self, true, obs, n=1):
        self.conf[(true, obs)] += n
        self.tot[true] += n

    def p(self, true, obs):
        if true == obs:
            return 0.95
        learned = self.conf[(true, obs)] / (self.tot[true] + 20.0)
        return learned + self.PRIOR.get(ham7(true, obs), 0.00005)

    def lp_cell(self, true, cell, effective=2.0):
        """log P(all copies of this cell | true char).

        Copies are not independent (systematic errors repeat in every copy), so the
        evidence is scaled to at most `effective` copies: the vote decides the
        balance between readings, the dictionary can still overrule a unanimous one."""
        scale = min(1.0, effective / cell.n) if cell.n else 1.0
        return scale * sum(w * math.log(self.p(true, o)) for o, w in cell.votes.items())

    def top(self, k=15):
        return sorted(self.conf.items(), key=lambda kv: -kv[1])[:k]


# --------------------------------------------------------------------------- engine

EDGE = '.,;:"()!?-*/+°%'


class Row(object):
    """A display row of a subpage being corrected."""
    def __init__(self, key, row, cells):
        self.key = key        # (subpage index, row number)
        self.row = row
        self.cells = cells    # 40 Cells
        self.chosen = [c.obs for c in cells]

    def segments(self, national):
        """Text segments (lists of column indices) outside mosaic graphics."""
        segs, cur, graphics = [], [], False
        for i, c7 in enumerate(self.chosen):
            if c7 < 0x20:
                if c7 <= 0x07:
                    graphics = False
                elif 0x10 <= c7 <= 0x17:
                    graphics = True
                if cur:
                    segs.append(cur); cur = []
                continue
            if graphics and not (0x40 <= c7 <= 0x5F):
                if cur:
                    segs.append(cur); cur = []
                continue
            cur.append(i)
        if cur:
            segs.append(cur)
        return segs


class SmartEngine(object):

    def __init__(self, lang='it', overrides=None, hunspell=None, report=None, verbose=False,
                 template=True, cellvote=True, words=True):
        self.use_template = template
        self.use_cellvote = cellvote
        self.use_words = words
        self.lang = Language(lang, hunspell)
        self.national = NATIONAL.get(lang, {})
        self.rev = {v: k for k, v in self.national.items()}
        self.letters = set(LETTERS.get(lang, LETTERS['en']))
        self.model = ConfusionModel()
        ov = _load_tsv(os.path.join(DATA_DIR, f'overrides_{lang}.tsv'))
        ov.update(_load_tsv(overrides))
        self.overrides = ov
        self.report = report
        self.changes = []
        self.verbose = verbose
        up = [c for c in 'ABCDEFGHIJKLMNOPQRSTUVWXYZ']
        lo = [c for c in LETTERS.get(lang, LETTERS['en'])]
        self.alph_up = up + ["'"]
        self.alph_lo = lo + ["'"]

    # ---- char helpers
    def ch(self, c7):
        if c7 in self.national:
            return self.national[c7]
        if c7 == 0x7f:
            return '■'
        return chr(c7)

    def code(self, c):
        if c in self.rev:
            return self.rev[c]
        return ord(c)

    # ---- tokenisation
    def words(self, row):
        """Yield (text, [columns], trailing) for every token in the row's text segments.

        Tokens are split on spaces and hyphens; `trailing` is '-' when the token is
        followed by a hyphen that ends the row's text (word split across lines)."""
        for seg in row.segments(self.national):
            text = ''.join(self.ch(row.chosen[i]) for i in seg)
            last = len(text.rstrip())
            for m in re.finditer(r'[^\s-]+', text):
                tok = m.group()
                a, b = 0, len(tok)
                while a < b and tok[a] in EDGE:
                    if tok[a] == '.' and a + 1 < b and tok[a + 1].islower() and b - a >= 4:
                        break
                    a += 1
                while b > a and tok[b - 1] in EDGE:
                    b -= 1
                if a < b:
                    end = m.end()
                    trail = '-' if end < len(text) and text[end] == '-' and end + 1 >= last else ''
                    yield tok[a:b], seg[m.start() + a:m.start() + b], trail

    def is_wordish(self, w):
        if any(c.isdigit() for c in w):
            return False
        letters = sum(1 for c in w.lower() if c in self.letters)
        odd = len(w) - letters - w.count("'")
        if len(w) == 2:
            return letters == 2
        return len(w) >= 3 and odd <= 1 and letters >= len(w) * 0.7

    # ---- template vote (graphics, colours, recurring rows)
    def template_vote(self, rows, min_members=4, sim=0.85, share=0.75):
        by = defaultdict(list)
        for r in rows:
            by[(r.key[0][0], r.row)].append(r)   # (magazine, row number)
        fixed = 0
        for (mag, rn), group in by.items():
            if len(group) < min_members:
                continue
            arr = np.array([r.chosen for r in group], dtype=np.uint8)
            nonsp = arr != 0x20
            n = len(group)
            assigned = np.zeros(n, dtype=bool)
            for i in range(n):
                if assigned[i] or nonsp[i].sum() < 8:
                    continue
                eq = (arr == arr[i]) & (nonsp | nonsp[i])
                union = (nonsp | nonsp[i]).sum(axis=1)
                s = eq.sum(axis=1) / np.maximum(union, 1)
                members = np.where((s >= sim) & ~assigned)[0]
                if len(members) < min_members:
                    continue
                assigned[members] = True
                sub = arr[members]
                for col in range(40):
                    vals, counts = np.unique(sub[:, col], return_counts=True)
                    k = counts.argmax()
                    maj, frac = int(vals[k]), counts[k] / len(members)
                    if frac < share:
                        continue
                    for mi in members:
                        r = group[mi]
                        if r.chosen[col] == maj:
                            continue
                        if chr(maj).isdigit() or chr(r.chosen[col]).isdigit():
                            continue   # counters and dates legitimately differ
                        before = r.chosen[col]
                        r.chosen[col] = maj
                        fixed += 1
                        self.log(r, [col], self.ch(before) if before >= 0x20 else f'<{before:02x}>',
                                 self.ch(maj) if maj >= 0x20 else f'<{maj:02x}>',
                                 f'template x{len(members)}')
        return fixed

    # ---- learn the confusion model from the copies themselves
    def learn_from_copies(self, rows, min_copies=3, majority=0.6):
        n = 0
        for r in rows:
            for cell in r.cells:
                if cell.n < min_copies:
                    continue
                top, w = max(cell.votes.items(), key=lambda kv: kv[1])
                if w / cell.n < majority:
                    continue
                for o, wo in cell.votes.items():
                    if o != top:
                        self.model.learn(top, o, wo)
                        n += wo
                self.model.tot[top] += w
        return n

    # ---- decide uncertain cells with the learned model (spaces, colours, mosaics too)
    def decide_cells(self, rows, majority=0.6):
        changed = 0
        for r in rows:
            for col, cell in enumerate(r.cells):
                if len(cell.votes) < 2:
                    continue
                top, w = max(cell.votes.items(), key=lambda kv: kv[1])
                if w / cell.n >= majority:
                    continue
                T = sum(self.model.tot.values()) or 1
                best = max(cell.votes, key=lambda c: (
                    math.log((self.model.tot[c] + 1) / T) + self.model.lp_cell(c, cell, effective=cell.n), -c))
                if best != r.chosen[col]:
                    r.chosen[col] = best
                    changed += 1
        return changed

    # ---- fixed header text (service name, date): votes over thousands of headers
    def correct_template(self, votes):
        """votes: list of 32 dicts byte->count. Returns 32 chosen bytes.

        Per column: maximum likelihood with the learned confusion model (a majority can
        be wrong on bad tapes: E read as J more often than not); then words are checked
        against the dictionary like any text."""
        T = sum(self.model.tot.values()) or 1
        cells = [Cell(dict(v)) if v else Cell({0x20: 1.0}) for v in votes]
        chosen = []
        for cell in cells:
            best = max(cell.votes, key=lambda c: (
                math.log((self.model.tot[c] + 1) / T) + self.model.lp_cell(c, cell, effective=10), -c))
            chosen.append(best)
        row = Row((('hdr', 0), 0), 0, cells)
        row.chosen = chosen
        for w, cols, _ in self.words(row):
            if self.is_wordish(w) and not self.lang.known(w):
                d = self.decide(w, self.candidates(w, [(row, c) for c in cols],
                                                   lambda rc: rc[0].cells[rc[1]], maxsub=3))
                if d:
                    for c, ch in zip(cols, d[0]):
                        row.chosen[c] = self.code(ch)
        return np.array(row.chosen, dtype=np.uint8)

    # ---- word candidates
    def candidates(self, word, cols, cellmap, maxsub=3):
        letters = [x for x in word if x.isalpha() and x not in ACCENTED]
        up = sum(x.isupper() for x in letters) > len(letters) / 2
        alph = self.alph_up if up else self.alph_lo
        w = list(word)
        n = len(w)
        cells = [cellmap(c) for c in cols]
        base = [self.model.lp_cell(self.code(w[i]), cells[i]) for i in range(n)]
        singles = []
        res = {}
        for i in range(n):
            if w[i] == '.' and not (i + 1 < n and w[i + 1].islower() and (i == 0 or w[i - 1].islower())):
                continue   # abbreviation: P.zza, C.so, V.le
            options = set(alph)
            for v in cells[i].votes:       # every value some copy actually read
                if v >= 0x20:
                    options.add(self.ch(v))
            for c in options:
                if c == w[i]:
                    continue
                if up and c.isalpha() and c.lower() == w[i].lower():
                    continue
                d = self.model.lp_cell(self.code(c), cells[i]) - base[i]
                singles.append((d, i, c))
                cand = w[:]; cand[i] = c
                s = ''.join(cand)
                if self.lang.known(s):
                    res[s] = max(res.get(s, -1e9), d)
        singles.sort(reverse=True)
        if maxsub >= 2 and n >= 5:
            top = singles[:60]
            for a in range(len(top)):
                for b in range(a + 1, len(top)):
                    d1, i, c1 = top[a]; d2, j, c2 = top[b]
                    if i == j:
                        continue
                    cand = w[:]; cand[i] = c1; cand[j] = c2
                    s = ''.join(cand)
                    if s not in res and self.lang.known(s):
                        res[s] = d1 + d2
        if maxsub >= 3 and n >= 8:
            top = singles[:25]
            for a in range(len(top)):
                for b in range(a + 1, len(top)):
                    for c3 in range(b + 1, len(top)):
                        (d1, i, x1), (d2, j, x2), (d3, k, x3) = top[a], top[b], top[c3]
                        if len({i, j, k}) < 3:
                            continue
                        cand = w[:]; cand[i] = x1; cand[j] = x2; cand[k] = x3
                        s = ''.join(cand)
                        if s not in res and self.lang.score(s) >= 3.0 and self.lang.known(s):
                            res[s] = d1 + d2 + d3
        return res

    def decide(self, word, res):
        if not res:
            return None
        ranked = sorted(((d + 1.2 * self.lang.word_score(s), s) for s, d in res.items()), reverse=True)
        own = 1.2 * self.lang.word_score(word) if self.lang.known(word) else -1e9
        best_score, best = ranked[0]
        second = max(ranked[1][0] if len(ranked) > 1 else -1e9, own)
        margin = min(best_score - second, 99.0)
        nsub = sum(1 for a, b in zip(word, best) if a != b)
        need = 2.0
        if len(word) <= 4:
            need = 3.0
        if len(word) == 2:
            if nsub != 1:
                return None
            i = next(k for k in range(2) if word[k] != best[k])
            if self.model.conf[(self.code(best[i]), self.code(word[i]))] < 20:
                return None
        if nsub >= 2:
            need = max(need, 3.0) if len(word) >= 7 else 99
        if nsub >= 3:
            need = max(need, 5.0)
        if word[0].isupper() and any(c.islower() for c in word[1:]):
            need += 1.0
        if "'" in best and "'" not in word:
            need += 0.5
        if margin >= need:
            # keep initial capital ("Messaggio")
            if word[0].isupper() and best[0].islower() and sum(c.islower() for c in word[1:]) >= len(word[1:]) / 2:
                best = best[0].upper() + best[1:]
            return best, margin
        return None

    # ---- main
    def log(self, row, cols, before, after, why):
        self.changes.append((row.key, row.row, cols[0] if cols else -1, before, after, why))

    def apply(self, row_of_col, cols, new):
        for (r, c), ch in zip(row_of_col, new):
            r.chosen[c] = self.code(ch)

    def process(self, rows):
        """rows: list of Row. Modifies row.chosen in place."""
        import sys
        from tqdm import tqdm
        self._tqdm = lambda it, desc, total=None: tqdm(it, desc=desc, total=total, unit=' parole',
                                                        file=sys.stderr, mininterval=1.0)
        print(f'smart: {len(rows)} righe di testo', file=sys.stderr)
        if self.use_cellvote and self.learn_from_copies(rows):
            n = self.decide_cells(rows)
            print(f'smart: voto per cella, {n} caratteri decisi dal modello', file=sys.stderr)
        if self.use_template:
            n = self.template_vote(rows)
            print(f'smart: voto tra pagine, {n} caratteri', file=sys.stderr)
        if not self.use_words:
            return self.changes

        # collect words (joining hyphenated line breaks)
        rows_by_page = defaultdict(dict)
        for r in rows:
            rows_by_page[r.key[0]][r.row] = r
        items = []   # (word, [(row, col)])
        for page, prow in rows_by_page.items():
            carry = None
            for rn in sorted(prow):
                r = prow[rn]
                toks = list(self.words(r))
                for ti, (w, cols, trail) in enumerate(toks):
                    pos = [(r, c) for c in cols]
                    if carry is not None and ti == 0:
                        cw, cpos = carry
                        if w[:1].islower():
                            items.append((cw + w, cpos + pos, len(cw)))
                            carry = None
                            continue
                        items.append((cw, cpos, None))
                        carry = None
                    if ti == len(toks) - 1 and trail.startswith('-') and w[-1:].isalpha():
                        carry = (w, pos)
                        continue
                    items.append((w, pos, None))
                if carry is not None and (rn + 1) not in prow:
                    items.append(carry + (None,)); carry = None
            if carry is not None:
                items.append(carry + (None,))

        def ambiguous(pos):
            return any(r.cells[c].share(r.chosen[c]) < 0.999 for r, c in pos)

        # round 1: learn the confusion model from unambiguous single fixes
        uniq = Counter(w for w, _, _ in items if self.is_wordish(w) and not self.lang.known(w))
        first_pos = {}
        for x, p, _ in items:
            first_pos.setdefault(x, p)
        for w, n in self._tqdm(uniq.items(), 'smart: modello errori', len(uniq)):
            if len(w) < 5:
                continue
            pos = first_pos[w]
            res = self.candidates(w, pos, lambda rc: rc[0].cells[rc[1]], maxsub=1)
            good = [s for s in res if self.lang.word_score(s) >= 2.5]
            if len(good) == 1:
                for o, t in zip(w, good[0]):
                    if o != t:
                        self.model.learn(self.code(t), self.code(o), n)

        # round 2: decide every word
        cache = {}
        for w, pos, split in self._tqdm(items, 'smart: correzione parole'):
            new, why = None, None
            if len(w) >= 2 and set(w) == {self.ch(0x40)}:
                new, why = ' ' * len(w), 'space'   # spaces read as 0x40 (é in Italian)
            elif w in self.overrides:
                new, why = self.overrides[w], 'manual'
            elif ('.' in w[1:-1] or w.startswith('.')) and w.replace('.', '').isalpha():
                up = sum(c.isupper() for c in w) > sum(c.islower() for c in w)
                cand = w.replace('.', 'N' if up else 'n')
                if self.lang.known(cand) and not self.lang.known(w):
                    new, why = cand, 'dot=n'
            if new is None and self.use_words and self.is_wordish(w):
                known = self.lang.known(w)
                if not known or ambiguous(pos):
                    if ambiguous(pos):      # copies disagree: the votes make every case unique
                        d = self.decide(w, self.candidates(w, pos, lambda rc: rc[0].cells[rc[1]], maxsub=3))
                    else:
                        if w not in cache:
                            cache[w] = self.decide(w, self.candidates(w, pos, lambda rc: rc[0].cells[rc[1]], maxsub=3))
                        d = cache[w]
                    if d:
                        new, why = d[0], f'{"vote+" if ambiguous(pos) else ""}dict {d[1]:.1f}'
            if new is None and w in self.lang.func_ei:
                new, why = self.lang.func_ei[w], 'e->i'
            if new is None and w.isalpha() and w.islower() and len(w) >= 4 and 'i' in w \
                    and self.model.conf[(self.code('e'), self.code('i'))] >= 20:
                z0 = self.lang.score(w)
                if z0 <= 3.5:
                    best = None
                    for i, c in enumerate(w):
                        if c == 'i':
                            alt = w[:i] + 'e' + w[i + 1:]
                            za = self.lang.zipf(alt)
                            if za - z0 >= 2.0 and za >= 3.0 and (best is None or za > best[0]):
                                best = (za, alt)
                    if best:
                        new, why = best[1], 'e->i'
            if new and new != w and len(new) == len(w):
                before = w
                self.apply(pos, None, new)
                r0 = pos[0][0]
                self.log(r0, [pos[0][1]], before, new, why + (' (hyphen)' if split else ''))
        return self.changes

    def write_report(self, path, addr_of):
        with open(path, 'w', encoding='utf-8') as f:
            f.write('page\trow\tcol\tbefore\tafter\treason\n')
            for key, row, col, before, after, why in self.changes:
                f.write(f'{addr_of(key)}\t{row}\t{col}\t{before}\t{after}\t{why}\n')


# --------------------------------------------------------------------------- subpage glue

def rows_from_subpage(sp_index, subpage, copies=None):
    """Build Rows for rows 1..24 of a subpage. copies: list of Subpage duplicates."""
    rows = []
    srcs = copies if copies else [subpage]
    key0 = (subpage.mrag.magazine, sp_index)
    for rn in range(1, 25):
        have = [s for s in srcs if s.has_packet(rn)]
        if not have:
            continue
        arr = np.stack([s.packet(rn)[2:] for s in have]).astype(np.uint8)
        rows.append(Row((key0, rn), rn, vote_cells(arr)))
    return rows


def write_back(subpage, rows):
    for r in rows:
        p = subpage.packet(r.row)
        old = p[2:]
        new = np.array([parity_encode(c) for c in r.chosen], dtype=np.uint8)
        # keep original byte where the decision did not change the 7-bit value
        same = (old & 0x7f) == (new & 0x7f)
        new[same] = old[same]
        p[2:] = new


def smart_process(subpages, copies_list, lang='it', overrides=None, report=None, hunspell=None, **flags):
    """Correct a list of squashed subpages in place. copies_list[i]: duplicates of subpages[i]."""
    engine = SmartEngine(lang=lang, overrides=overrides, hunspell=hunspell, **flags)
    rows_per = []
    all_rows = []
    for i, (sp, copies) in enumerate(zip(subpages, copies_list)):
        rows = rows_from_subpage(i, sp, copies)
        copies_list[i] = None   # the votes are in the rows now: free the copies
        rows_per.append(rows)
        all_rows.extend(rows)
    engine.process(all_rows)
    for sp, rows in zip(subpages, rows_per):
        write_back(sp, rows)
    if report:
        engine.write_report(report, lambda key: subpages[key[0][1]].addr)
    return engine


# --------------------------------------------------------------------------- pipeline

def squash_group(splist):
    """Standard per-byte mode squash of one group of duplicates (same as pipeline.subpage_squash)."""
    from scipy.stats.mstats import mode
    from .subpage import Subpage
    numbers = mode(np.stack([np.clip(sp.numbers, -100, -1) for sp in splist]), axis=0)[0][0].astype(np.int64)
    s = Subpage(numbers=numbers)
    for row in range(29):
        if row in [26, 27, 28]:
            for dc in range(16):
                if s.has_packet(row, dc):
                    packets = [sp.packet(row, dc) for sp in splist if sp.has_packet(row, dc)]
                    arr = np.stack([p[3:] for p in packets])
                    s.packet(row, dc)[:3] = packets[0][:3]
                    if row == 27:
                        s.packet(row, dc)[3:] = mode(arr, axis=0)[0][0].astype(np.uint8)
                    else:
                        t = arr.astype(np.uint32)
                        t = t[:, 0::3] | (t[:, 1::3] << 8) | (t[:, 2::3] << 16)
                        result = mode(t, axis=0)[0][0].astype(np.uint32)
                        s.packet(row, dc)[3::3] = result & 0xff
                        s.packet(row, dc)[4::3] = (result >> 8) & 0xff
                        s.packet(row, dc)[5::3] = (result >> 16) & 0xff
        else:
            if s.has_packet(row):
                packets = [sp.packet(row) for sp in splist if sp.has_packet(row)]
                arr = np.stack([p[2:] for p in packets])
                s.packet(row)[:2] = packets[0][:2]
                s.packet(row)[2:] = mode(arr, axis=0)[0][0].astype(np.uint8)
    return s


def _signature(sp):
    return np.stack([np.array(sp.packet(r)[2:]) & 0x7f if sp.has_packet(r) else np.full(40, 0x20, np.uint8)
                     for r in range(1, 25)])


def _similarity(a, b):
    """Share of equal characters over the positions where either page has text."""
    used = (a != 0x20) | (b != 0x20)
    n = used.sum()
    return ((a == b) & used).sum() / n if n else 0.0


def _text_quality(sp, lang, national):
    """(known words, wordish tokens) of a subpage, to tell real pages from garbage."""
    known = total = 0
    for r in range(1, 25):
        if not sp.has_packet(r):
            continue
        text = ''.join(national.get(int(c) & 0x7f, chr(int(c) & 0x7f)) if (int(c) & 0x7f) >= 0x20 else ' '
                       for c in sp.packet(r)[2:])
        for w in re.findall(r"[^\W\d_]{3,}", text):
            total += 1
            known += lang.known(w) or lang.known(w.lower())
    return known, total


def _copy_sig(sp):
    """Signature and received-rows mask of one copy."""
    sig = _signature(sp)
    rows = np.array([sp.has_packet(r) for r in range(1, 25)])
    return sig, rows


def _mode_sig(sigs, masks):
    """Consensus of member signatures, per position, over the copies that received the row."""
    a = np.stack(sigs)
    m = np.stack(masks)
    out = np.full((24, 40), 0x20, np.uint8)
    rows_any = m.any(axis=0)
    for r in np.where(rows_any)[0]:
        sub = a[m[:, r], r, :]
        for c in range(40):
            out[r, c] = np.bincount(sub[:, c], minlength=128).argmax()
    return out, rows_any


def _sim_masked(sig, rows, cons, cons_rows):
    use = rows & cons_rows
    if not use.any():
        return 0.0
    a, b = sig[use], cons[use]
    used = (a != 0x20) | (b != 0x20)
    n = used.sum()
    return float(((a == b) & used).sum() / n) if n else 0.0


def regroup_by_content(groups, new_cluster=0.5, merge=0.8, passes=2):
    """Group the copies of each page by content instead of by subcode.

    On bad tapes the subcode is often misread: copies of one subpage end up in several
    groups and different subpages (rotating pages such as 1/8 ... 8/8) end up in one.
    For every decimal page: each copy joins the subpage it resembles most (rows it
    received only), or starts a new one below `new_cluster`; reassigned for `passes`;
    subpages whose consensus is nearly identical (>= merge) are merged.
    Pages with hex numbers (filler, ghosts) keep the original grouping."""
    by_page = defaultdict(list)
    keep = []
    for g in groups:
        p = g[0].addr.split(':')[0].upper()
        if p.isdigit():
            by_page[p].extend(g)
        else:
            keep.append(g)
    out = []
    stats = Counter()
    for p, copies in by_page.items():
        copies.sort(key=lambda sp: sp.numbers[0])
        cs = [_copy_sig(sp) for sp in copies]
        has_text = [rows.any() and (sig[rows] != 0x20).any() for sig, rows in cs]
        idx = [i for i, t in enumerate(has_text) if t]
        empty = [copies[i] for i, t in enumerate(has_text) if not t]
        clusters = []          # list of member index lists
        cons = []              # (consensus, rows)
        for i in idx:
            sig, rows = cs[i]
            sims = [_sim_masked(sig, rows, c, cr) for c, cr in cons]
            j = int(np.argmax(sims)) if sims else -1
            if j >= 0 and sims[j] >= new_cluster:
                clusters[j].append(i)
                cons[j] = _mode_sig([cs[k][0] for k in clusters[j]], [cs[k][1] for k in clusters[j]])
            else:
                clusters.append([i])
                cons.append((sig.copy(), rows.copy()))
        for _ in range(passes):
            assign = defaultdict(list)
            for i in idx:
                sig, rows = cs[i]
                sims = [_sim_masked(sig, rows, c, cr) for c, cr in cons]
                assign[int(np.argmax(sims))].append(i)
            clusters = [assign[k] for k in sorted(assign)]
            cons = [_mode_sig([cs[k][0] for k in cl], [cs[k][1] for k in cl]) for cl in clusters]
        # merge near-identical subpages (one subpage split by a misread subcode)
        merged = True
        while merged and len(clusters) > 1:
            merged = False
            for a in range(len(clusters)):
                for b in range(a + 1, len(clusters)):
                    if _sim_masked(cons[a][0], cons[a][1], cons[b][0], cons[b][1]) >= merge:
                        clusters[a] += clusters[b]
                        del clusters[b]
                        cons[a] = _mode_sig([cs[k][0] for k in clusters[a]], [cs[k][1] for k in clusters[a]])
                        del cons[b]
                        merged = True
                        stats['sottopagine fuse'] += 1
                        break
                if merged:
                    break
        for cl in clusters:
            out.append([copies[i] for i in sorted(cl, key=lambda k: copies[k].numbers[0])])
        if empty:
            out.append(empty)
        stats['pagine'] += 1
    stats['gruppi prima'] = len(groups)
    stats['gruppi dopo'] = len(out) + len(keep)
    return out + keep, stats


def assign_subcodes(squashed, groups):
    """Unique subcodes per page after content regrouping.

    Each subpage gets the subcode most voted by its copies; on a clash the subpage with
    more copies keeps it and the other takes its next voted subcode, or the first free one."""
    by_page = defaultdict(list)
    for i, g in enumerate(groups):
        votes = Counter(int(sp.header.subpage) for sp in g)
        by_page[(squashed[i].mrag.magazine, squashed[i].header.page)].append((i, votes, len(g)))
    changed = 0
    for page, items in by_page.items():
        if len(items) == 1:
            continue
        pairs = sorted(((n, size, i, sc) for i, votes, size in items for sc, n in votes.items()),
                       key=lambda t: (-t[0], -t[1]))
        taken, done = {}, {}
        for n, size, i, sc in pairs:
            if i in done or sc in taken:
                continue
            taken[sc] = i
            done[i] = sc
        free = (sc for sc in range(1, 0x3f7f) if sc not in taken)
        for i, votes, size in items:
            if i not in done:
                sc = next(free)
                taken[sc] = i
                done[i] = sc
        for i, sc in done.items():
            if int(squashed[i].header.subpage) != sc:
                squashed[i].header.subpage = sc
                changed += 1
    return changed


def rescue_groups(groups, min_duplicates=3, merge_sim=0.8, small_sim=0.6, dup_sim=0.5, quality=0.4,
                  min_words=4, lang='it'):
    """Recover subpages seen fewer than min_duplicates times.

    - merge: a small group whose content matches a big group of the same page (header
      misread) is added to that group; small groups of the same page that match each
      other are pooled;
    - drop: ghost pages (hex page number, or content matching another page of the same
      magazine: page number misread) and garbage;
    - keep: the rest if enough of its words are real words. Kept groups still get the
      word-level correction, like `teletext fix`."""
    big = [list(g) for g in groups if len(g) >= min_duplicates]
    small = [list(g) for g in groups if len(g) < min_duplicates]
    page_of = lambda g: g[0].addr.split(':')[0].upper()
    sig_of = lambda g: _signature(squash_group(g) if len(g) > 1 else g[0])
    sigs = {i: sig_of(g) for i, g in enumerate(big)}
    by_page, by_mag = defaultdict(list), defaultdict(list)
    for i, g in enumerate(big):
        by_page[page_of(g)].append(i)
        by_mag[page_of(g)[0]].append(i)
    stats = Counter()

    # 1. merge into the big group with the same content: same page (header misread) or
    #    another page (page number misread). Compared with every big group at once.
    bigsig = np.stack([sigs[i] for i in range(len(big))]) if big else np.zeros((0, 24, 40), np.uint8)
    bigpage = [page_of(g) for g in big]
    rest = []
    for g in small:
        s = sig_of(g)
        if len(big):
            used = (bigsig != 0x20) | (s != 0x20)
            sims = ((bigsig == s) & used).sum(axis=(1, 2)) / np.maximum(used.sum(axis=(1, 2)), 1)
            j = int(sims.argmax())
            if sims[j] >= merge_sim:
                big[j].extend(g)
                key = 'riattaccate' if bigpage[j] == page_of(g) else 'riassegnate (numero di pagina sbagliato)'
                stats[key] += len(g)
                continue
        rest.append((g, s))

    # 2. pool small groups of the same page that match each other
    pooled = []
    for g, s in rest:
        for q in pooled:
            if page_of(q[0]) == page_of(g) and _similarity(s, q[1]) >= small_sim:
                q[0].extend(g)
                break
        else:
            pooled.append([g, s])

    # 3. drop ghosts and garbage, keep the rest
    L = Language(lang)
    national = NATIONAL.get(lang, {})
    kept = []
    for g, s in pooled:
        p = page_of(g)
        if not p.isdigit():
            stats['scartate (pagina esadecimale)'] += len(g)
            continue
        if len(g) >= min_duplicates:
            kept.append(g)
            stats['riunite tra loro'] += len(g)
            continue
        ghost = max((_similarity(s, sigs[i]) for i in by_mag.get(p[0], [])), default=0.0)
        if ghost >= dup_sim:
            stats['scartate (copia di altra pagina)'] += len(g)
            continue
        k, t = _text_quality(squash_group(g) if len(g) > 1 else g[0], L, national)
        if t >= min_words and k / t >= quality:
            kept.append(g)
            stats['salvate'] += len(g)
        else:
            stats['scartate (testo non valido)'] += len(g)
    return big + kept, stats


def smart_subpage_squash(packet_lists, threshold=-1, min_duplicates=3, ignore_empty=False,
                         lang='it', overrides=None, report=None, rescue=True, headers=True,
                         segments=None, regroup=True):
    """Squash keeping the whole vote, then pick every character in context.

    All subpages are kept in memory: template voting and the confusion model use
    the whole capture. With rescue, subpages seen fewer than min_duplicates times
    are merged into their page or kept when their text looks valid."""
    import sys
    from tqdm import tqdm
    from .pipeline import subpage_group
    groups = list(tqdm(subpage_group(packet_lists, threshold, ignore_empty), unit=' Groups'))
    all_groups = list(groups) if headers else None   # every header copy, filler pages included
    if regroup:
        groups, rstats = regroup_by_content(groups)
        print('regroup: ' + ', '.join(f'{k} {v}' for k, v in rstats.items()), file=sys.stderr)
    if rescue:
        groups, stats = rescue_groups(groups, min_duplicates, lang=lang)
        stats['sottopagine in uscita'] = len(groups)
        print('rescue: ' + ', '.join(f'{k} {v}' for k, v in stats.items()), file=sys.stderr)
    else:
        groups = [g for g in groups if len(g) >= min_duplicates]
    squashed = [squash_group(g) for g in groups]
    if regroup:
        n = assign_subcodes(squashed, groups)
        print(f'regroup: {n} sottocodici riassegnati per avere indirizzi unici', file=sys.stderr)
    if not headers:
        smart_process(squashed, groups, lang=lang, overrides=overrides, report=report)
        yield from squashed
        return
    from .smartheader import HeaderModel
    hdr = HeaderModel(all_groups)
    pre = hdr.prepare(groups)            # header votes per page, before the copies are freed
    del all_groups
    engine = smart_process(squashed, groups, lang=lang, overrides=overrides, report=report)
    hdr.fix_templates(engine)
    hdr.apply(squashed, pre)
    print(hdr.summary(), file=sys.stderr)
    if segments:
        hdr.write_segments(segments)
    yield from squashed


def smart_fix(packet_lists, lang='it', overrides=None, report=None):
    """Context-aware correction of an already squashed stream (one copy per subpage)."""
    from .subpage import Subpage
    subpages = [Subpage.from_packets(pl) for pl in packet_lists if len(pl) > 1]
    smart_process(subpages, [None] * len(subpages), lang=lang, overrides=overrides, report=report)
    yield from subpages
