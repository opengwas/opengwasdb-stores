"""The order of the chromosomes (1-22, X, Y, MT), which is the engine's (`ogquery.identity`).

The tools that sort by chromosome import it here: one import of the engine's rank, not a sort key of this
directory's own. A canonical label has one rank, so it is a complete sort key, and a label the order has
no place for (``foo``) raises, as it should.
"""
from opengwasdb.variants.normalise import chromosome_rank

__all__ = ["chromosome_rank"]
