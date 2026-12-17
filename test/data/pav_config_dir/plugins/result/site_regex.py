"""Site-provided result parser for worker tests."""
from pavilion.result_parsers import regex


class SiteRegex(regex.Regex):
    """A site parser with the regex parser's behavior."""

    def __init__(self):
        super().__init__()
        self.name = 'site_regex'
