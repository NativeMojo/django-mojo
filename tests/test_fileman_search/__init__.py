"""Fileman search by meaning (maestro #12683): fingerprints, the sweep and the
search service, driven in-process through their keyword seams. Reading is off
in the test project, so no test turns it on: each passes `reading=` and a
test-owned group carries its own `FILEMAN_READING_ENABLED` row. The REST
end-to-end tests live in test_fileman_search_extended_serial.
"""
TESTIT = {
    "tier": "framework",
    "requires_apps": ["mojo.apps.fileman_search"],
}
