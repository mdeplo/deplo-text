"""Entry point of this fork: the upstream `teletext` CLI plus smart squash.

- `teletext squash --smart`: context-aware squash (see teletext/smart.py)
- `teletext fix`: the same correction on an already squashed stream
- `teletext html --localcodepage ita`: Italian national character set

Upstream files are left untouched so the fork can follow ali1234/vhs-teletext.
"""
import click

import teletext.charset_ita  # noqa: F401  registers g0['ita'] before the CLI builds its options
from teletext import pipeline
from teletext.cli.clihelpers import packetreader, packetwriter, paginated
from teletext.cli.teletext import teletext


@click.command()
@click.option('-d', '--min-duplicates', type=int, default=3, help='Only squash and output subpages with at least N duplicates.')
@click.option('-t', '--threshold', type=int, default=-1, help='Max difference for squashing.')
@click.option('-i', '--ignore-empty', is_flag=True, default=False, help='Ignore the emptiest duplicate packets instead of the earliest.')
@click.option('--smart', is_flag=True, default=False, help='Context-aware squash: weighted vote, template vote for graphics/colours, word-level decoding with a dictionary.')
@click.option('-l', '--lang', default='it', show_default=True, help='Language for --smart (it, en).')
@click.option('--overrides', type=click.Path(dir_okay=False), default=None, help='TSV of manual corrections (read<TAB>correct, same length) for --smart.')
@click.option('--report', type=click.Path(dir_okay=False, writable=True), default=None, help='Write a TSV report of every --smart correction.')
@click.option('--headers/--no-headers', default=True, show_default=True, help='With --smart: rebuild headers (fixed text voted per recording segment, clock from the stream position of the last complete copy).')
@click.option('--segments', type=click.Path(dir_okay=False, writable=True), default=None, help='With --smart: write a TSV of the continuous recording segments (cuts, pauses) found from the header clocks.')
@click.option('--regroup/--no-regroup', default=True, show_default=True, help='With --smart: group the copies of each page by content instead of by subcode (subcodes are often misread on bad tapes).')
@click.option('--rescue/--no-rescue', default=True, show_default=True, help='With --smart: merge subpages seen fewer than -d times into their page, keep them if their text looks valid.')
@packetwriter
@paginated(always=True)
@packetreader()
def squash(packets, min_duplicates, threshold, pages, subpages, ignore_empty, smart, lang, overrides, report, headers, segments, regroup, rescue):

    """Reduce errors in t42 stream by using frequency analysis."""

    packets = (p for p in packets if not p.is_padding())
    packet_lists = pipeline.paginate(packets, pages=pages, subpages=subpages)
    if smart:
        from teletext.smart import smart_subpage_squash
        squashed = smart_subpage_squash(
            packet_lists, min_duplicates=min_duplicates, ignore_empty=ignore_empty,
            threshold=threshold, lang=lang, overrides=overrides, report=report, rescue=rescue,
            headers=headers, segments=segments, regroup=regroup
        )
    else:
        squashed = pipeline.subpage_squash(
            packet_lists, min_duplicates=min_duplicates, ignore_empty=ignore_empty,
            threshold=threshold
        )
    for sp in squashed:
        yield from sp.packets


@click.command()
@click.option('-l', '--lang', default='it', show_default=True, help='Language (it, en).')
@click.option('--overrides', type=click.Path(dir_okay=False), default=None, help='TSV of manual corrections (read<TAB>correct, same length).')
@click.option('--report', type=click.Path(dir_okay=False, writable=True), default=None, help='Write a TSV report of every correction.')
@packetwriter
@paginated(always=True)
@packetreader()
def fix(packets, pages, subpages, lang, overrides, report):

    """Context-aware correction of an already squashed t42 stream."""

    from teletext.smart import smart_fix
    packets = (p for p in packets if not p.is_padding())
    for sp in smart_fix(pipeline.paginate(packets, pages=pages, subpages=subpages),
                        lang=lang, overrides=overrides, report=report):
        yield from sp.packets


teletext.add_command(squash)   # replaces the upstream squash, same options plus --smart
teletext.add_command(fix)
