"""Fileman search over REST (maestro #12683). These tests turn reading on for
the test server with th.server_settings(FILEMAN_READING=True), a process-wide
change, so the package is opt-in and serial (maestro item #1839).
"""
TESTIT = {
    "requires_apps": ["mojo.apps.fileman_search"],
    "requires_extra": ["extended"],
    "serial": True,
}
