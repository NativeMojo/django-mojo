import os
from abc import ABC, abstractmethod
from typing import Dict, List, Optional, Tuple, Any, Union
from django.db import transaction
from mojo.helpers.settings import settings
from mojo.helpers import logit
from mojo.apps.account.services.group_hierarchy import lock_rows
from mojo.apps.fileman.models import File, FileRendition
from mojo.apps.fileman.models.file import rendition_folder
from mojo.apps.fileman.renderer.process import MAX_ERROR_LENGTH

logger = logit.get_logger(__name__, "fileman.log")

# The longest last segment a rendition key may have (maestro #12694).
MAX_NAME_BYTES = 255

class RenditionRole:
    """
    Predefined roles for file renditions
    """
    # Common roles
    ORIGINAL = 'original'
    THUMBNAIL = 'thumbnail'
    PREVIEW = 'preview'
    
    # Image-specific roles
    THUMBNAIL_SM = 'thumbnail_sm'
    THUMBNAIL_MD = 'thumbnail_md'
    THUMBNAIL_LG = 'thumbnail_lg'
    SQUARE_SM = 'square_sm'
    SQUARE_MD = 'square_md'
    SQUARE_LG = 'square_lg'
    
    # Video-specific roles
    VIDEO_THUMBNAIL = 'video_thumbnail'
    VIDEO_PREVIEW = 'video_preview'
    VIDEO_MP4 = 'video_mp4'
    VIDEO_WEBM = 'video_webm'
    
    # Document-specific roles
    DOCUMENT_THUMBNAIL = 'document_thumbnail'
    DOCUMENT_PREVIEW = 'document_preview'
    DOCUMENT_PDF = 'document_pdf'
    
    # Audio-specific roles
    AUDIO_THUMBNAIL = 'audio_thumbnail'
    AUDIO_PREVIEW = 'audio_preview'
    AUDIO_MP3 = 'audio_mp3'


class RenditionBatchError(RuntimeError):
    """One or more requested renditions failed in a diagnosable way."""


class BaseRenderer(ABC):
    """
    Base class for file renderers
    
    A renderer creates different versions (renditions) of a file based on
    predefined roles. Each renderer supports specific file categories and
    provides implementations for creating renditions.
    """
    
    # The file categories this renderer supports
    supported_categories = []
    
    # Default rendition definitions: 
    # mapping of role -> (width, height, options)
    default_renditions = {}

    # None means every declared rendition is automatic. Renderers with
    # expensive opt-in roles may provide an explicit tuple.
    automatic_rendition_roles = None

    # Which FILEMAN_RENDITIONS_* setting may override this renderer's options
    # (see renderer/config.py). None means the class defaults are final.
    config_category = None

    def __init__(self, file: File):
        """
        Initialize renderer with a file

        Args:
            file: The original file to create renditions from
        """
        self.file = file
        self.renditions = {}
        self.failures = {}
        # What render_role() did, for the job's result: roles made and roles
        # found already made, then role -> reason for skips and fallbacks.
        self.created = set()
        self.existing = set()
        self.skipped = {}
        self.fallbacks = {}
        self._skip_reason = None
        self._rendition_config = None
        self._load_existing_renditions()

    def _load_existing_renditions(self):
        """Load existing renditions for this file"""
        for rendition in FileRendition.objects.filter(
                original_file=self.file).order_by("created"):
            self.renditions[rendition.role] = rendition

    # ------------------------------------------------------------------
    # Rendition options: class defaults, then the admin override on top.
    # Every renderer reads its options through the two instance methods
    # below; nothing else consults default_renditions directly.
    # ------------------------------------------------------------------

    @classmethod
    def default_automatic_roles(cls):
        if cls.automatic_rendition_roles is None:
            return tuple(cls.default_renditions.keys())
        return tuple(cls.automatic_rendition_roles)

    @classmethod
    def default_rendition_options(cls, role):
        if role not in cls.default_renditions:
            raise ValueError("unsupported rendition role: %s" % role)
        return dict(cls.default_renditions[role])

    def _config_group(self):
        group = getattr(self.file, "group", None)
        if group is None:
            manager = getattr(self.file, "file_manager", None)
            group = getattr(manager, "group", None)
        return group

    def _merged_rendition_config(self):
        """(options_by_role, automatic_roles) with the override applied,
        resolved once per renderer instance."""
        if self._rendition_config is None:
            from mojo.apps.fileman.renderer import config
            override = {}
            if self.config_category:
                override = config.load(self.config_category, group=self._config_group())
            self._rendition_config = config.merge(
                self.default_renditions, self.default_automatic_roles(), override)
        return self._rendition_config

    def get_automatic_rendition_roles(self):
        return self._merged_rendition_config()[1]

    def get_rendition_options(self, role):
        options = self._merged_rendition_config()[0]
        if role not in options:
            raise ValueError("unsupported rendition role: %s" % role)
        return dict(options[role])

    def resolve_rendition_options(self, role, options=None):
        """Options for one create_rendition call: the role's merged options
        with the caller's on top. A role this renderer does not declare is
        honored only when the caller passes its own options, starting from
        an empty dict; with none it raises ValueError like the accessor."""
        try:
            resolved = self.get_rendition_options(role)
        except ValueError:
            if not options:
                raise
            resolved = {}
        if options:
            resolved.update(options)
        return resolved
    
    @classmethod
    def supports_file(cls, file: File) -> bool:
        """
        Check if this renderer supports the given file
        
        Args:
            file: The file to check
            
        Returns:
            bool: True if this renderer supports the file, False otherwise
        """
        return file.category in cls.supported_categories
    
    @abstractmethod
    def create_rendition(self, role: str, options: Dict = None) -> Optional[FileRendition]:
        """
        Create a rendition for the specified role
        
        Args:
            role: The role of the rendition (e.g., 'thumbnail', 'preview')
            options: Additional options for creating the rendition
            
        Returns:
            FileRendition: The created rendition, or None if creation failed
        """
        pass
    
    def get_rendition(self, role: str, create_if_missing: bool = True) -> Optional[FileRendition]:
        """
        Get a rendition for the specified role
        
        Args:
            role: The role of the rendition
            create_if_missing: Whether to create the rendition if it doesn't exist
            
        Returns:
            FileRendition: The rendition, or None if not found and not created
        """
        existing = self.renditions.get(role)
        if existing and existing.upload_status == FileRendition.COMPLETED:
            if role not in self.created:
                self.existing.add(role)
            return existing
        
        if create_if_missing:
            return self.render_role(role, self.get_rendition_options(role))
        
        return None

    def render_role(self, role, options=None):
        """create_rendition(), with no silent outcome.

        A role ends made, skipped (mark_skipped) or failed. An unexpected
        exception, or no rendition with no reason given, is recorded as a
        failure, so raise_for_failures() covers it. Only the exception's
        class is kept or logged: its message can hold a path or a secret.
        A role another job made in the meantime counts as existing.
        """
        self.failures.pop(role, None)
        self.existing.discard(role)
        self.skipped.pop(role, None)
        self.fallbacks.pop(role, None)
        self._skip_reason = None
        if not options and role not in self._merged_rendition_config()[0]:
            logger.warning("rendition role %s is not declared for file %s", role, self.file.pk)
            self.skipped[role] = "undeclared-role"
            return None
        try:
            rendition = self.create_rendition(role, options)
        except Exception as e:
            logger.error("rendition '%s' failed for file %s: %s", role, self.file.pk, type(e).__name__)
            self.record_failure(role, type(e).__name__)
            return self.renditions[role] if role in self.existing else None
        if rendition:
            self.renditions[role] = rendition
            self.created.add(role)
            return rendition
        if role not in self.failures and role not in self.existing:
            if self._skip_reason:
                self.skipped[role] = self._skip_reason
            else:
                self.record_failure(role, "renderer produced no output")
        return self.renditions[role] if role in self.existing else None

    def mark_skipped(self, reason):
        """Called inside create_rendition: this role is deliberately not made.
        It gets no row and doesn't fail the job."""
        self._skip_reason = reason

    def create_all_renditions(self) -> List[FileRendition]:
        """
        Create all default renditions for this file
        
        Returns:
            List[FileRendition]: List of created renditions
        """
        results = []
        for role in self.get_automatic_rendition_roles():
            rendition = self.get_rendition(role)
            if rendition:
                results.append(rendition)
        self.raise_for_failures()
        return results

    def _lock_file(self):
        """Lock this file's row until the transaction ends, so checking a
        role's rows and writing them is one step between overlapping jobs."""
        lock_rows(File.objects.filter(pk=self.file.pk)).values_list("pk", flat=True).first()

    def record_failure(self, role, error):
        """Persist a safe failed rendition result and remember it for the job.

        A completed row means another job made this role while this one was
        failing. That row is kept and returned, and the role counts as
        existing, not failed.
        """
        message = str(error).strip()[:MAX_ERROR_LENGTH] or "rendition failed"
        with transaction.atomic():
            self._lock_file()
            rows = FileRendition.objects.filter(
                original_file=self.file, role=role).order_by("-created")
            rendition = rows.filter(upload_status=FileRendition.COMPLETED).first()
            made_elsewhere = rendition is not None
            if not made_elsewhere:
                rendition = rows.first()
                if rendition is None:
                    name, _ = os.path.splitext(self.file.filename)
                    rendition = FileRendition(
                        original_file=self.file,
                        role=role,
                        # The column holds 255 characters; a long name must not
                        # turn the recorded failure into a database error.
                        filename=("%s_%s.failed" % (name, role))[-255:],
                        storage_path="",
                        content_type="application/octet-stream",
                        category=self.file.category or "unknown",
                    )
                rendition.upload_status = FileRendition.FAILED
                rendition.error_message = message
                rendition.file_size = None
                rendition.save()
        self.renditions[role] = rendition
        if made_elsewhere:
            self.failures.pop(role, None)
            self.existing.add(role)
            logger.warning("rendition '%s' failed for file %s, but another job made it: %s",
                           role, self.file.pk, message)
        else:
            self.failures[role] = message
        return rendition

    def raise_for_failures(self):
        if not self.failures:
            return
        detail = "; ".join(
            "%s: %s" % (role, message)
            for role, message in sorted(self.failures.items())
        )[:500]
        raise RenditionBatchError("rendition processing failed: %s" % detail)
    
    def rendition_storage_path(self, filename, role):
        """Where this file's rendition named `filename` is stored.

        `<folder of the original>/<storage name stem>_renditions/<name>`.
        The folder comes from the file's unique storage name, so two files
        with the same name never share a stored copy (maestro #12694).
        `filename` is the rendition row's filename the renderer already builds
        (`<display name>_<role>.<ext>`); `<name>` is its base name, so the
        key's last segment, and so the download name, is the same as before
        for every name, and a display name holding `/` or `..` cannot place
        the copy outside the folder. With no base name left, or one longer
        than 255 bytes (the longest file name common filesystems take),
        `<role><ext>` is used; a role that cannot be a file name raises
        ValueError.
        """
        folder = rendition_folder(self.file)
        if folder is None:
            raise ValueError("file %s has no stored name" % self.file.pk)
        name = os.path.basename(filename or "")
        if name in ("", ".", "..") or len(name.encode("utf-8")) > MAX_NAME_BYTES:
            name = role + os.path.splitext(filename or "")[1]
            if name in ("", ".", "..") or os.path.basename(name) != name:
                raise ValueError("rendition role %r cannot name a file" % role)
        return os.path.join(folder, name)

    def cleanup_renditions(self):
        """
        Remove all renditions for this file
        """
        FileRendition.objects.filter(original_file=self.file).delete()
        self.renditions = {}

    def _create_rendition_object(self, role: str, filename: str, storage_path: str, 
                                content_type: str, category: str, file_size: int = None) -> FileRendition:
        """
        Create a FileRendition object in the database
        
        Args:
            role: The role of the rendition
            filename: The filename of the rendition
            storage_path: The storage path of the rendition
            content_type: The MIME type of the rendition
            category: The category of the rendition
            file_size: The size of the rendition in bytes
            
        Returns:
            FileRendition: The created rendition object
        """
        rendition = FileRendition(
            original_file=self.file,
            role=role,
            filename=filename,
            storage_path=storage_path,
            content_type=content_type,
            category=category,
            file_size=file_size,
            upload_status=FileRendition.COMPLETED,
            error_message="",
        )
        with transaction.atomic():
            self._lock_file()
            FileRendition.objects.filter(
                original_file=self.file,
                role=role,
                upload_status=FileRendition.FAILED,
            ).delete()
            rendition.save()
        return rendition
    
    def get_temp_path(self, suffix: str = '') -> str:
        """
        Get a temporary file path for processing

        Every call returns a new path, also inside MOJO_TEMP_DIR: a
        converter's input and output, or two jobs on one file, must never
        share one. The file is not created.
        
        Args:
            suffix: Optional suffix for the temp file (e.g., '.jpg')
            
        Returns:
            str: Path to a temporary file
        """
        import tempfile
        temp_dir = getattr(settings, 'MOJO_TEMP_DIR', None)
        if temp_dir:
            os.makedirs(temp_dir, exist_ok=True)
            return tempfile.mktemp(prefix=f"{self.file.id}_", suffix=suffix, dir=temp_dir)
        return tempfile.mktemp(suffix=suffix)
    
    @staticmethod
    def get_renderer_for_file(file: File) -> Optional['BaseRenderer']:
        """
        Get the appropriate renderer for a file
        
        Args:
            file: The file to get a renderer for
            
        Returns:
            BaseRenderer: The renderer instance, or None if no renderer supports the file
        """
        from mojo.apps.fileman.renderer import get_renderer_for_file
        return get_renderer_for_file(file)
