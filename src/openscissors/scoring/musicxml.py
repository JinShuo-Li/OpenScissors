"""Pure-Python MusicXML 4.0 partwise import/export with loss reports.

The exporter writes original notation, ties, tuplets, articulations, dynamics
(including hairpins), harmony, tempo, meter, repeats, transposition and
percussion maps.  The importer reads the same vocabulary, preserves source
divisions/ticks where exact, and declares unrepresented engraving,
performance and plugin state in a :class:`LossReport`.
"""

from ._musicxml._export import export_musicxml, export_musicxml_file
from ._musicxml._import import import_musicxml, import_musicxml_file
from .loss_report import LossReport

__all__ = [
    "export_musicxml",
    "export_musicxml_file",
    "import_musicxml",
    "import_musicxml_file",
    "LossReport",
]
