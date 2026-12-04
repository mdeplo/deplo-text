"""Italian national option subset (ETS 300 706, table 36) for the G0 set.

Importing this module registers g0['ita'], usable with `teletext html --localcodepage ita`.
"""
from .charset import g0

if 'ita' not in g0:
    g0['ita'] = dict(g0['default'])
    g0['ita'].update({
        0x23: '£', 0x24: '$', 0x40: 'é', 0x5B: '°', 0x5C: 'ç', 0x5D: '→', 0x5E: '↑',
        0x5F: '#', 0x60: 'ù', 0x7B: 'à', 0x7C: 'ò', 0x7D: 'è', 0x7E: 'ì',
    })
