"""Extraction: raw evidence (snippets) -> structured candidates with provenance.

Pure and versioned (EXTRACT_VERSION): re-running it over stored raw evidence is
how derived data is rebuilt. Nothing here decides which candidate wins; that is
normalization's job, and every candidate keeps its method and confidence.
"""

# 8: title checks tuned on live data (mass x1000, diameter, model codes);
# 7: state attributes, sizes in titles, Inhalt in kg; 6: microdata and RDFa (tier 2);
# 5: locales beyond de/en
EXTRACT_VERSION = "8"
