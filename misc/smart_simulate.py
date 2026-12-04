#!/usr/bin/env python3
"""Benchmark for `squash --smart` without raw captures.

Takes a clean(ish) squashed .t42 as ground truth, writes N noisy copies of every
subpage (per-copy random errors, some with broken parity, plus systematic errors
shared by all copies such as e->i), then squashes them with the standard and the
smart method and reports the character error rate against the truth.

Usage: smart_simulate.py truth.t42 workdir [copies] [seed]
"""
import os
import random
import subprocess
import sys

import numpy as np

from teletext.coding import parity_encode
from teletext.packet import Packet
from teletext.file import FileChunker
from teletext.pipeline import paginate
from teletext.subpage import Subpage

# (true, read) pairs observed on a real VHS capture, with relative weight
CONFUSIONS = [('e', 'i', 30), ('I', 'J', 27), ('r', 't', 17), ('e', 'j', 15), ('s', 'u', 14),
              ('g', 'k', 10), ('n', '.', 9), ('M', 'U', 7), ('i', 'j', 5), ('O', 'W', 5),
              ("'", 'W', 3), ('m', 'J', 3), ('Z', 'U', 2), ('-', 'J', 3), ('9', ':', 3), ('a', '!', 2)]
SYSTEMATIC = [('e', 'i'), ('I', 'J'), ('r', 't')]


def load(path):
    with open(path, 'rb') as f:
        chunks = FileChunker(f, 42)
        packets = [Packet(np.frombuffer(d, dtype=np.uint8).copy(), n) for n, d in chunks]
    return [Subpage.from_packets(pl) for pl in paginate(iter(packets)) if len(pl) > 1]


def noisy(byte, rnd):
    c7 = byte & 0x7f
    ch = chr(c7)
    opts = [(o, w) for t, o, w in CONFUSIONS if t == ch]
    if opts and rnd.random() < 0.8:
        o = rnd.choices([o for o, _ in opts], [w for _, w in opts])[0]
        return parity_encode(ord(o))
    if rnd.random() < 0.4:
        return byte ^ (1 << rnd.randrange(8))          # parity error
    a, b = rnd.sample(range(7), 2)
    return parity_encode(c7 ^ (1 << a) ^ (1 << b))     # undetectable 2-bit error


def main():
    truth_path, work = sys.argv[1], sys.argv[2]
    copies = int(sys.argv[3]) if len(sys.argv) > 3 else 5
    rnd = random.Random(int(sys.argv[4]) if len(sys.argv) > 4 else 1)
    os.makedirs(work, exist_ok=True)
    subpages = load(truth_path)
    # systematic errors: same wrong value in every copy of that position
    sysmap = {}
    for si, sp in enumerate(subpages):
        for r in range(1, 25):
            if sp.has_packet(r):
                for c, b in enumerate(sp.packet(r)[2:]):
                    ch = chr(b & 0x7f)
                    for t, o in SYSTEMATIC:
                        if ch == t and rnd.random() < 0.05:
                            sysmap[(si, r, c)] = parity_encode(ord(o))
    raw = os.path.join(work, 'raw.t42')
    with open(raw, 'wb') as f:
        for k in range(copies):
            for si, sp in enumerate(subpages):
                f.write(bytes(sp.packet(0)[:]))
                for r in range(1, 25):
                    if not sp.has_packet(r):
                        continue
                    p = np.array(sp.packet(r)[:], dtype=np.uint8)
                    for c in range(40):
                        if (si, r, c) in sysmap and rnd.random() < 0.85:
                            p[c + 2] = sysmap[(si, r, c)]
                        elif rnd.random() < 0.06:
                            p[c + 2] = noisy(int(p[c + 2]), rnd)
                    f.write(bytes(p))
    std = os.path.join(work, 'std.t42')
    smart = os.path.join(work, 'smart.t42')
    subprocess.run(['teletext', 'squash', '-o', 'bytes', std, raw], check=True, stderr=subprocess.DEVNULL)
    subprocess.run(['teletext', 'squash', '--smart', '--report', os.path.join(work, 'smart.tsv'),
                    '-o', 'bytes', smart, raw], check=True, stderr=subprocess.DEVNULL)

    truth = {sp.addr: sp for sp in subpages}
    # positions where at least one copy was altered by the noise
    injected = set()
    raw_sps = {}
    for sp in load(raw):
        pass
    copies_rows = {}
    with open(raw, 'rb') as f:
        data = f.read()
    n_rows = sum(1 for sp in subpages for r in range(25) if sp.has_packet(r))
    pos = 0
    for k in range(copies):
        for sp in subpages:
            pos += 42
            for r in range(1, 25):
                if not sp.has_packet(r):
                    continue
                p = np.frombuffer(data[pos:pos + 42], dtype=np.uint8)
                t = np.array(sp.packet(r)[:], dtype=np.uint8)
                for c in np.where(p[2:] != t[2:])[0]:
                    injected.add((sp.addr, r, int(c)))
                pos += 42

    def score(path):
        res = {'residui': 0, 'collaterali': 0, 'iniettati': 0}
        kinds = {}
        for sp in load(path):
            t = truth.get(sp.addr)
            if t is None:
                continue
            for r in range(1, 25):
                if not (t.has_packet(r) and sp.has_packet(r)):
                    continue
                a = np.array(t.packet(r)[2:]) & 0x7f
                b = np.array(sp.packet(r)[2:]) & 0x7f
                for c, (x, y) in enumerate(zip(a, b)):
                    inj = (sp.addr, r, c) in injected
                    if inj:
                        res['iniettati'] += 1
                    if x != y:
                        key = 'residui' if inj else 'collaterali'
                        res[key] += 1
                        kind = 'lettere' if chr(x).isalpha() else 'controllo' if x < 0x20 else 'altro'
                        kinds[(key, kind)] = kinds.get((key, kind), 0) + 1
        return res, kinds

    print(f'{copies} copie per sottopagina, {len(subpages)} sottopagine, {len(injected)} posizioni con rumore')
    for name, path in (('squash standard', std), ('squash --smart', smart)):
        res, kinds = score(path)
        det = ', '.join(f'{k[0][:4]}/{k[1]} {v}' for k, v in sorted(kinds.items()))
        print(f'{name:16s} errori iniettati rimasti {res["residui"]:5d} su {res["iniettati"]}'
              f'  | modifiche fuori dal rumore {res["collaterali"]:5d}   [{det}]')


if __name__ == '__main__':
    main()
