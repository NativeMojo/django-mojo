"""
File Manager REST API endpoints
"""

from .fileman import on_filemanager, on_file
from .upload import *
from .qrcode import on_qrcode
from .renditions import on_rendition_options
from .media_project import on_media_project
from .media_revision import on_media_revision
from .media_render import on_media_render
from .media_source_content import on_media_source_content
from .media_render_content import on_media_render_content
from .media_walkthrough import on_media_walkthrough
