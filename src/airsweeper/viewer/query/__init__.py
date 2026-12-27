"""One filter object and one search service, for every screen, link, saved search, rule and export.

- filter.py: the filter and its JSON form. It checks itself.
- parse.py: reads what was typed into a filter.
- match.py: turns a filter into the one SQL condition that decides what matches.
- walk.py: finds matching items newest first, in small steps inside a time limit.
- search.py: pages, counts, identities and frozen lists.
"""

from airsweeper.viewer.query.filter import Filter
from airsweeper.viewer.query.parse import parse

__all__ = ["Filter", "parse"]
