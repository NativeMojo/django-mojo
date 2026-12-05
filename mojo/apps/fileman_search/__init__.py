"""
Fileman search by meaning — optional companion app for mojo.apps.fileman
(maestro #12683).

Add "mojo.apps.fileman_search" to INSTALLED_APPS (after mojo.apps.fileman) to
let `GET /api/fileman/file/search?q=` rank files by meaning as well as by
words. It keeps one search fingerprint per file, made from its name, tags and
summary, only in groups with reading on. Requires the pgvector Postgres
extension and the pgvector Python package (pip install django-mojo[kb]).
Without it the same call searches by words only.
"""
