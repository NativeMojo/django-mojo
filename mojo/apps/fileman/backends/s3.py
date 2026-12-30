from botocore.exceptions import ClientError, NoCredentialsError, PartialCredentialsError
from botocore.client import Config
from typing import Dict, Any, Optional, Tuple, List
from datetime import datetime, timedelta
import os
import uuid
import hashlib
from urllib.parse import quote, urlparse
import json
import math
import fnmatch
import requests
from collections import OrderedDict
from decimal import Decimal, InvalidOperation
from threading import RLock

from mojo import errors as me
from mojo.helpers.aws.client import get_session, get_assumed_session
from mojo.helpers.aws.provider_call import safe_error_detail
from mojo.helpers import logit

from .base import StorageBackend

logger = logit.get_logger("fileman", "fileman.log")


_S3_CLIENT_CACHE_SIZE = 128
_S3_CLIENT_CACHE = OrderedDict()
_S3_CLIENT_LOCK = RLock()


def _reset_client_cache_after_fork():
    # Never inherit sockets or a lock held by a vanished parent thread.
    global _S3_CLIENT_CACHE, _S3_CLIENT_LOCK
    _S3_CLIENT_CACHE = OrderedDict()
    _S3_CLIENT_LOCK = RLock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_client_cache_after_fork)


class S3StorageBackend(StorageBackend):
    """
    AWS S3 storage backend implementation
    """

    # Declared on the class as well as in __init__ because some callers build a
    # backend with object.__new__ and never run __init__.
    _session = None
    assume_role_arn = None

    def __init__(self, file_manager, **kwargs):
        super().__init__(file_manager, **kwargs)

        # Parse bucket name and folder path
        purl = urlparse(file_manager.backend_url)
        if purl.scheme != "s3":
            raise ValueError("Invalid scheme for S3 backend")
        self.bucket_name = purl.netloc
        self.folder_path = purl.path.lstrip('/')

        # S3 configuration
        self.region_name = self.get_setting('aws_region', 'us-east-1')
        self.access_key_id = self.get_setting('aws_key')
        self.secret_access_key = self.get_setting('aws_secret')

        # Cross-account access. When assume_role_arn is set the credentials
        # above (or the ambient default chain when they are unset) are only the
        # source identity used to call sts:AssumeRole.
        self.assume_role_arn = self.get_setting('assume_role_arn')
        self.external_id = self.get_setting('external_id')
        self.role_session_name = self.get_setting('role_session_name')
        self.assume_role_duration = self.get_setting('assume_role_duration')

        self.endpoint_url = self.get_setting('endpoint_url') or f"https://s3.{self.region_name}.amazonaws.com"
        self.signature_version = self.get_setting('signature_version', 's3v4')
        self.addressing_style = self.get_setting('addressing_style', 'auto')

        # Upload configuration
        self.upload_expires_in = self.get_setting('upload_expires_in', 3600)  # 1 hour
        self.download_expires_in = self.get_setting('download_expires_in', 3600)  # 1 hour
        self.multipart_threshold = self.get_setting('multipart_threshold', 8 * 1024 * 1024)  # 8MB
        self.max_concurrency = self.get_setting('max_concurrency', 10)

        # Security settings
        self.server_side_encryption = self.get_setting('server_side_encryption')
        self.kms_key_id = self.get_setting('kms_key_id')

        # Initialize S3 client
        self._session = None
        self._client = None
        self._resource = None
        self._process_id = os.getpid()

    def _new_session(self):
        """Construct the session on a cache miss, retaining refreshable credentials.

        `session_factory=` and `assumed_session_factory=` (constructor keywords,
        like `cdn_signer=`) replace the two module factories for this backend
        only, so a test can record the call without patching the module for
        every thread. Unused, behaviour is unchanged.
        """
        if self._session is None:
            config = getattr(self, "config", None) or {}
            if self.assume_role_arn:
                factory = config.get("assumed_session_factory") or get_assumed_session
                self._session = factory(
                    self.assume_role_arn,
                    region=self.region_name,
                    external_id=self.external_id,
                    session_name=self.role_session_name or f"django-mojo-fileman-{self.file_manager.pk}",
                    duration=self.assume_role_duration,
                    access_key=self.access_key_id,
                    secret_key=self.secret_access_key,
                )
            else:
                factory = config.get("session_factory") or get_session
                self._session = factory(
                    access_key=self.access_key_id,
                    secret_key=self.secret_access_key,
                    region=self.region_name,
                )
        return self._session

    def _check_process(self):
        pid = os.getpid()
        if getattr(self, "_process_id", pid) != pid:
            self._session = self._client = self._resource = None
            self._process_id = pid

    def _client_cache_key(self):
        manager = self.file_manager
        role = self.assume_role_arn
        # Bucket separates adaptive retry throttling. Prefixes do not affect
        # the connection. Include the owner even when credentials are equal.
        return (
            type(self), getattr(getattr(manager, "_state", None), "db", None),
            manager.pk, self.bucket_name, self.region_name, self.endpoint_url,
            self.access_key_id, self.secret_access_key,
            self.signature_version, self.addressing_style, role,
            self.external_id if role else None,
            (self.role_session_name or f"django-mojo-fileman-{manager.pk}") if role else None,
            self.assume_role_duration if role else None,
        )

    def _build_session(self):
        """Use the signing client's session for expiry checks and account audits."""
        self.client
        return self._session

    def _credential_seconds_remaining(self):
        """Seconds of life left in the signing credential, or None if unbounded."""
        try:
            credentials = self._build_session()._session.get_credentials()
            if credentials is None:
                return None
            # Resolve the deferred AssumeRole call so an expiry actually exists.
            credentials.get_frozen_credentials()
            return credentials._seconds_remaining()
        except Exception:
            return None

    def _clamp_expires_in(self, expires_in):
        """Never sign a URL that outlives the credentials that signed it.

        A presigned URL made with STS temporary credentials stops working the
        moment those credentials expire, whatever its own ExpiresIn says. Under
        an assumed role the live credential is refreshed 10-15 minutes ahead of
        expiry, so the usable window is whatever is left right now.
        """
        if not self.assume_role_arn or not expires_in:
            return expires_in
        remaining = self._credential_seconds_remaining()
        if remaining is None:
            return expires_in
        return max(1, min(int(expires_in), int(remaining)))

    @property
    def client(self):
        """Lazy initialization of S3 client"""
        self._check_process()
        if self._client is None:
            # boto3 sessions are not thread safe; serialize construction, not
            # requests. Cache misses must build once even under concurrent load.
            with _S3_CLIENT_LOCK:
                # An injected session factory builds a client the shared cache
                # must never hold or hand out: the key does not name the factory.
                seams = getattr(self, "config", None) or {}
                shared = not (seams.get("session_factory")
                              or seams.get("assumed_session_factory"))
                key = self._client_cache_key()
                pair = _S3_CLIENT_CACHE.get(key) if shared else None
                if pair is None:
                    session = self._new_session()
                    config = Config(
                        signature_version=self.signature_version,
                        connect_timeout=3,
                        read_timeout=3,
                        s3={'addressing_style': self.addressing_style},
                        retries={'max_attempts': 3, 'mode': 'adaptive'},
                    )
                    client = session.client(
                        's3', endpoint_url=self.endpoint_url, config=config)
                    pair = (session, client)
                    if shared:
                        _S3_CLIENT_CACHE[key] = pair
                        if len(_S3_CLIENT_CACHE) > _S3_CLIENT_CACHE_SIZE:
                            # A live backend may still own this client; don't close it.
                            _S3_CLIENT_CACHE.popitem(last=False)
                if shared:
                    _S3_CLIENT_CACHE.move_to_end(key)
                self._session, self._client = pair
        return self._client

    @property
    def resource(self):
        """Lazy initialization of S3 resource"""
        self._check_process()
        if self._resource is None:
            with _S3_CLIENT_LOCK:
                if self._resource is None:
                    session = self._build_session()
                    # Resource state belongs to this backend, not the cache.
                    self._resource = session.resource(
                        's3', endpoint_url=self.endpoint_url)
        return self._resource

    def save(self, file_obj, file_path: str, content_type: Optional[str] = None, metadata: Optional[dict] = None,
             content_disposition=None) -> str:
        """Save a file to S3.

        `content_disposition` (maestro #12345) is stored on the object, so
        every link that reaches it serves that header.
        """
        options = self._upload_options(content_type, content_disposition, metadata)
        self.client.put_object(Bucket=self.bucket_name, Key=file_path, Body=file_obj, **options)
        return file_path

    def _upload_options(self, content_type, disposition, metadata=None):
        options = {"ContentType": content_type}
        if disposition:
            options["ContentDisposition"] = disposition
        if metadata:
            options["Metadata"] = metadata
        if self.server_side_encryption:
            options["ServerSideEncryption"] = self.server_side_encryption
            if self.kms_key_id:
                options["SSEKMSKeyId"] = self.kms_key_id
        return options

    def save_import(self, stream, path, content_type, disposition, source=None):
        """Return True for a versioned server copy, False for a streamed transfer."""
        from boto3.s3.transfer import TransferConfig
        options = self._upload_options(content_type, disposition)
        if source and self.endpoint_url == f"https://s3.{self.region_name}.amazonaws.com":
            try:
                self.client.copy_object(Bucket=self.bucket_name, Key=path, CopySource=source,
                                        MetadataDirective="REPLACE", TaggingDirective="REPLACE", **options)
                return True
            except ClientError as exc:
                if exc.response.get("Error", {}).get("Code") not in ("AccessDenied", "InvalidRequest",
                                                                       "NoSuchVersion", "NotImplemented"):
                    raise
                # A signed GET may grant read access to a version our storage
                # role cannot copy. Continue from the same authorized response.
        self.client.upload_fileobj(stream, self.bucket_name, path, ExtraArgs=options,
                                   Config=TransferConfig(use_threads=False))
        return False

    def delete(self, file_path: str) -> bool:
        """Delete a file from S3"""
        try:
            self.client.delete_object(
                Bucket=self.bucket_name,
                Key=file_path
            )
            return True
        except ClientError:
            return False

    def delete_folder(self, folder_path: str) -> bool:
        """Delete a folder from S3"""
        # List all objects under the prefix
        response = self.client.list_objects_v2(Bucket=self.bucket_name, Prefix=folder_path)
        if 'Contents' not in response:
            return True # Folder is already empty or doesn't exist
        # Prepare delete batch
        objects_to_delete = [{'Key': obj['Key']} for obj in response['Contents']]

        # Delete in batch
        self.client.delete_objects(
            Bucket=self.bucket_name,
            Delete={'Objects': objects_to_delete}
        )
        return True

    def exists(self, file_path: str) -> bool:
        """Check if a file exists in S3"""
        try:
            self.client.head_object(
                Bucket=self.bucket_name,
                Key=file_path
            )
            return True
        except ClientError:
            return False

    def get_file_size(self, file_path: str) -> Optional[int]:
        """Get the size of a file in S3"""
        try:
            response = self.client.head_object(
                Bucket=self.bucket_name,
                Key=file_path
            )
            return response['ContentLength']
        except ClientError:
            return None

    def get_content_type(self, file_path):
        try:
            response = self.client.head_object(Bucket=self.bucket_name, Key=file_path)
            return response.get("ContentType")
        except ClientError:
            return None

    def get_url(self, file_path: str, expires_in: Optional[int] = None,
                response_content_disposition=None, response_content_type=None) -> str:
        """Get a URL to access the file, either public or pre-signed based on expiration.

        In CDN mode (the bucket has an enabled CdnDistribution, maestro #8250)
        the link points at the CDN instead: unsigned when `expires_in` is
        None, a CloudFront signed URL for min(expires_in, cap) otherwise. A
        manager without a CDN takes exactly the path it always did.

        `response_content_disposition` / `response_content_type` (maestro
        #12345) override the served headers on a PRESIGNED S3 link only. S3
        refuses `response-*` overrides on anonymous requests and CDN links do
        not carry them, so they are ignored there — store the header on the
        object (`content_disposition` at upload) to cover every link.
        """
        manager = getattr(self, "file_manager", None)
        distribution = manager.cdn_distribution if manager is not None else None
        if distribution is not None:
            from mojo.apps.fileman.services import cdn
            return cdn.cdn_url(distribution, file_path, expires_in,
                               signer=(getattr(self, "config", None) or {}).get("cdn_signer"))
        if expires_in is None:
            url = self.get_public_url(file_path)
        else:
            # Generate a pre-signed URL
            params = {
                'Bucket': self.bucket_name,
                'Key': file_path
            }
            if response_content_disposition:
                params['ResponseContentDisposition'] = response_content_disposition
            if response_content_type:
                params['ResponseContentType'] = response_content_type
            url = self.client.generate_presigned_url(
                'get_object',
                Params=params,
                ExpiresIn=self._clamp_expires_in(expires_in)
            )
        return url

    def invalidate(self, paths):
        """Queue a CloudFront invalidation for keys that changed in place.

        Originals never change (generated names), so this is called for a
        regenerated rendition and for deletes. Best-effort and asynchronous:
        the request path never waits on CloudFront, and a failure to queue is
        logged, not raised.
        """
        manager = getattr(self, "file_manager", None)
        distribution = manager.cdn_distribution if manager is not None else None
        paths = [str(p) for p in (paths or []) if p]
        if distribution is None or not paths:
            return None
        try:
            from mojo.apps import jobs
            return jobs.publish(
                "mojo.apps.fileman.asyncjobs.invalidate_cdn_paths",
                {"bucket": distribution.bucket_name, "paths": paths},
                channel="cleanup",
            )
        except Exception as exc:
            logger.warning("cdn invalidation could not be queued for %s: %s",
                           distribution.bucket_name, type(exc).__name__)
            return None

    def public_s3_url(self, file_path: str) -> str:
        """The raw S3 URL regardless of CDN mode — what the public-access
        probe must test, since the question it answers is about the bucket."""
        return self.get_public_url(file_path)

    def get_public_url(self, file_path: str) -> str:
        """Build the unsigned URL for the same endpoint used by this backend."""
        endpoint = urlparse(self.endpoint_url)
        encoded_path = quote(file_path.lstrip("/"), safe="/~")
        hostname = endpoint.hostname or ""
        is_aws_endpoint = hostname == "s3.amazonaws.com" or hostname.startswith("s3.") and hostname.endswith(".amazonaws.com")
        use_virtual = self.addressing_style == "virtual" or (
            self.addressing_style == "auto" and is_aws_endpoint
        )

        if use_virtual:
            netloc = f"{self.bucket_name}.{hostname}"
            if endpoint.port:
                netloc = f"{netloc}:{endpoint.port}"
            base_path = endpoint.path.rstrip("/")
            return f"{endpoint.scheme}://{netloc}{base_path}/{encoded_path}"

        return (
            f"{self.endpoint_url.rstrip('/')}/{quote(self.bucket_name, safe='')}/"
            f"{encoded_path}"
        )

    def supports_direct_upload(self) -> bool:
        """
        Check if this backend supports direct uploads

        Returns:
            bool: True if direct uploads are supported
        """
        return True

    def generate_upload_url(self, file_path: str, content_type: str,
                           file_size: Optional[int] = None,
                           expires_in: int = 3600,
                           content_disposition=None) -> Dict[str, Any]:
        """Generate a pre-signed URL for direct upload to S3.

        `content_disposition` (maestro #12345) is signed into the upload: the
        PUT signs the `Content-Disposition` header and the POST adds an
        exact-match policy condition, so the stored object always carries it
        and every link serves it. The client must send it as given.
        """
        try:
            expires_in = self._clamp_expires_in(expires_in)

            # Conditions for the upload
            conditions = []

            # Content type condition
            if content_type:
                conditions.append({"Content-Type": content_type})
            if content_disposition:
                conditions.append({"Content-Disposition": content_disposition})

            # File size conditions
            if file_size:
                # Allow some variance in file size (±1KB)
                conditions.append(["content-length-range", max(0, file_size - 1024), file_size + 1024])

            # Server-side encryption conditions
            if self.server_side_encryption:
                conditions.append({"x-amz-server-side-encryption": self.server_side_encryption})
                if self.kms_key_id:
                    conditions.append({"x-amz-server-side-encryption-aws-kms-key-id": self.kms_key_id})
            else:
                params = dict(Bucket=self.bucket_name, Key=file_path, ContentType=content_type)
                if content_disposition:
                    params['ContentDisposition'] = content_disposition
                    url = self.client.generate_presigned_url(
                        'put_object', ExpiresIn=expires_in, Params=params)
                    return {
                        'upload_url': url,
                        'method': 'PUT',
                        'fields': {},
                        'headers': {
                            'Content-Type': content_type,
                            'Content-Disposition': content_disposition,
                        },
                    }
                return self.client.generate_presigned_url(
                    'put_object',
                    ExpiresIn=expires_in,
                    Params=params)
            # Generate the presigned POST
            fields = {'Content-Type': content_type}
            if content_disposition:
                fields['Content-Disposition'] = content_disposition
            response = self.client.generate_presigned_post(
                Bucket=self.bucket_name,
                Key=file_path,
                Fields=fields,
                Conditions=conditions,
                ExpiresIn=expires_in
            )

            # Add server-side encryption fields if configured
            if self.server_side_encryption:
                response['fields']['x-amz-server-side-encryption'] = self.server_side_encryption
                if self.kms_key_id:
                    response['fields']['x-amz-server-side-encryption-aws-kms-key-id'] = self.kms_key_id

            return {
                'upload_url': response['url'],
                'method': 'POST',
                'fields': response['fields'],
                'headers': {
                    'Content-Type': content_type
                }
            }

        except ClientError as e:
            raise Exception(f"Failed to generate upload URL: {e}")

    def get_file_checksum(self, file_path: str, algorithm: str = 'md5') -> Optional[str]:
        """Get file checksum from S3 metadata or calculate it"""
        try:
            # First try to get ETag (which is MD5 for non-multipart uploads)
            response = self.client.head_object(
                Bucket=self.bucket_name,
                Key=file_path
            )

            if algorithm.lower() == 'md5':
                etag = response.get('ETag', '').strip('"')
                # ETag is MD5 only for non-multipart uploads (no hyphens)
                if etag and '-' not in etag:
                    return etag

            # If ETag is not usable, download and calculate checksum
            return super().get_file_checksum(file_path, algorithm)

        except ClientError:
            return None

    def open(self, file_path: str, mode: str = 'rb'):
        """Open a file from S3"""
        if 'w' in mode or 'a' in mode:
            raise ValueError("S3 backend only supports read-only file access")

        try:
            obj = self.resource.Object(self.bucket_name, file_path)
            return obj.get()['Body']
        except ClientError as e:
            raise FileNotFoundError(f"File not found in S3: {e}")

    def list_files(self, path_prefix: str = "", limit: int = 1000) -> List[str]:
        """List files in S3 with optional path prefix"""
        try:
            paginator = self.client.get_paginator('list_objects_v2')

            page_iterator = paginator.paginate(
                Bucket=self.bucket_name,
                Prefix=path_prefix,
                PaginationConfig={'MaxItems': limit}
            )

            files = []
            for page in page_iterator:
                if 'Contents' in page:
                    for obj in page['Contents']:
                        files.append(obj['Key'])

            return files

        except ClientError:
            return []

    def copy_file(self, source_path: str, dest_path: str) -> bool:
        """Copy a file within S3"""
        try:
            copy_source = {
                'Bucket': self.bucket_name,
                'Key': source_path
            }

            self.client.copy_object(
                CopySource=copy_source,
                Bucket=self.bucket_name,
                Key=dest_path
            )

            return True

        except ClientError:
            return False

    def move_file(self, source_path: str, dest_path: str) -> bool:
        """Move a file within S3"""
        if self.copy_file(source_path, dest_path):
            return self.delete(source_path)
        return False

    def get_file_metadata(self, file_path: str) -> Dict[str, Any]:
        """Get comprehensive metadata for a file in S3"""
        try:
            response = self.client.head_object(
                Bucket=self.bucket_name,
                Key=file_path
            )

            metadata = {
                'exists': True,
                'size': response.get('ContentLength'),
                'path': file_path,
                'last_modified': response.get('LastModified'),
                'content_type': response.get('ContentType'),
                'etag': response.get('ETag', '').strip('"'),
                'storage_class': response.get('StorageClass', 'STANDARD'),
                'metadata': response.get('Metadata', {}),
                'server_side_encryption': response.get('ServerSideEncryption'),
                'version_id': response.get('VersionId')
            }

            return metadata

        except ClientError:
            return {'exists': False, 'path': file_path}

    def cleanup_expired_uploads(self, before_date: Optional[datetime] = None):
        """Clean up incomplete multipart uploads"""
        if before_date is None:
            before_date = datetime.now() - timedelta(days=1)

        try:
            paginator = self.client.get_paginator('list_multipart_uploads')

            page_iterator = paginator.paginate(Bucket=self.bucket_name)

            for page in page_iterator:
                if 'Uploads' in page:
                    for upload in page['Uploads']:
                        if upload['Initiated'].replace(tzinfo=None) < before_date:
                            self.client.abort_multipart_upload(
                                Bucket=self.bucket_name,
                                Key=upload['Key'],
                                UploadId=upload['UploadId']
                            )

        except ClientError:
            pass  # Silently ignore cleanup errors

    def get_available_space(self) -> Optional[int]:
        """S3 has virtually unlimited space"""
        return None

    def generate_file_path(self, filename: str, group_id: Optional[int] = None) -> str:
        """Generate an S3 key for the file"""
        # Use the base implementation but ensure S3-compatible paths
        path = super().generate_file_path(filename, group_id)

        # Ensure no leading slash for S3 keys
        return path.lstrip('/')



    def validate_configuration(self) -> Tuple[bool, List[str]]:
        """Validate S3 configuration"""
        errors = []

        if not self.bucket_name:
            errors.append("S3 bucket name is required")

        if self.assume_role_arn and not str(self.assume_role_arn).startswith("arn:"):
            errors.append("assume_role_arn must be an IAM role ARN (arn:...)")

        # Test connection if configuration looks valid
        if not errors:
            try:
                self.client.head_bucket(Bucket=self.bucket_name)
            except PartialCredentialsError:
                errors.append("AWS key configured without a secret (or vice versa)")
            except NoCredentialsError:
                errors.append("Invalid AWS credentials")
            except ClientError as e:
                error_code = e.response['Error']['Code']
                if error_code == '404':
                    errors.append(f"S3 bucket '{self.bucket_name}' does not exist")
                elif error_code == '403':
                    errors.append(f"Access denied to S3 bucket '{self.bucket_name}'")
                else:
                    errors.append(f"S3 connection error: {e}")

        return len(errors) == 0, errors

    def test_connection(self):
        try:
            self.client.head_bucket(Bucket=self.bucket_name)
            return True
        except PartialCredentialsError:
            raise ValueError("AWS key configured without a secret (or vice versa)")
        except NoCredentialsError:
            raise ValueError("Invalid AWS credentials")
        except ClientError as e:
            error_code = e.response['Error']['Code']
            if error_code == '404':
                raise ValueError(f"S3 bucket '{self.bucket_name}' does not exist")
            elif error_code == '403':
                raise ValueError(f"Access denied to S3 bucket '{self.bucket_name}'")
            else:
                raise ValueError(f"S3 connection error: {e}")

    # -------------------------------
    # PUBLIC ACCESS AUDIT
    # -------------------------------
    @staticmethod
    def _error_code(exc):
        return str((getattr(exc, "response", {}).get("Error") or {}).get("Code") or "")

    @staticmethod
    def _as_list(value):
        if isinstance(value, list):
            return value
        return [] if value is None else [value]

    @classmethod
    def _principal_is_public(cls, principal):
        if principal == "*":
            return True
        if isinstance(principal, dict):
            return "*" in cls._as_list(principal.get("AWS"))
        return False

    @classmethod
    def _action_can_get_object(cls, action):
        return any(
            isinstance(pattern, str)
            and fnmatch.fnmatchcase("s3:getobject", pattern.lower())
            for pattern in cls._as_list(action)
        )

    @classmethod
    def _statement_can_get_object(cls, statement):
        if "Action" in statement:
            return cls._action_can_get_object(statement.get("Action"))
        if "NotAction" in statement:
            excluded = cls._as_list(statement.get("NotAction"))
            return not any(
                isinstance(pattern, str)
                and fnmatch.fnmatchcase("s3:getobject", pattern.lower())
                for pattern in excluded
            )
        return False

    @staticmethod
    def _is_pattern_block(value):
        if isinstance(value, str):
            return True
        return (isinstance(value, list) and bool(value)
                and all(isinstance(pattern, str) for pattern in value))

    _STATEMENT_KEYS = frozenset((
        "Sid", "Effect", "Principal", "NotPrincipal", "Action", "NotAction",
        "Resource", "NotResource", "Condition"))
    _PRINCIPAL_TYPES = frozenset(("AWS", "Service", "Federated", "CanonicalUser"))

    @classmethod
    def _principal_is_well_formed(cls, principal):
        if isinstance(principal, str):
            return principal == "*"
        if not isinstance(principal, dict) or not principal:
            return False
        return all(
            key in cls._PRINCIPAL_TYPES and cls._is_pattern_block(value)
            for key, value in principal.items())

    @staticmethod
    def _condition_is_well_formed(condition):
        if not isinstance(condition, dict) or not condition:
            return False
        for keys in condition.values():
            if not isinstance(keys, dict) or not keys:
                return False
            for value in keys.values():
                values = value if isinstance(value, list) else [value]
                if not values or not all(
                        isinstance(item, (str, bool, int, float)) for item in values):
                    return False
        return True

    _POLICY_KEYS = frozenset(("Version", "Id", "Statement"))

    @staticmethod
    def _decode_policy(policy_text):
        """Decode policy text, refusing what json.loads would quietly accept.

        A repeated member is not allowed by the policy grammar, and json.loads
        keeps only the last one, so the statement the audit read would not be
        the document that was stored.
        """
        def unique_members(pairs):
            members = {}
            for key, value in pairs:
                if key in members:
                    raise ValueError("bucket policy repeats a member")
                members[key] = value
            return members

        def reject_constant(name):
            raise ValueError("bucket policy has a value that is not JSON")

        def any_integer(text):
            try:
                return int(text)
            except ValueError:
                # int() refuses very long digit strings, which are legal JSON.
                # The audit needs only to know that this is a number.
                return float(text)

        return json.loads(
            policy_text, object_pairs_hook=unique_members,
            parse_constant=reject_constant, parse_int=any_integer)

    def _read_policy_for_rewrite(self):
        """The bucket policy and its text, or an empty policy when there is none.

        Only NoSuchBucketPolicy means there is none. Any other failed read is
        raised: taken as "no policy", it would replace the owner's policy or
        leave a public rule in place (maestro #15726).

        Read as strictly as the audit: a repeated member would be lost when the
        policy is written back.
        """
        try:
            policy_text = self.client.get_bucket_policy(Bucket=self.bucket_name)["Policy"]
        except ClientError as exc:
            if self._error_code(exc) != "NoSuchBucketPolicy":
                raise
            return {"Version": "2012-10-17", "Statement": []}, None
        try:
            return self._decode_policy(policy_text), policy_text
        except ValueError:
            raise me.ValueException(
                "The bucket policy can't be read safely, so it was not changed. "
                "Edit the policy text and retry.") from None

    @staticmethod
    def _require_exact_numbers(policy_text):
        """Refuse to rewrite a policy when json.dumps would change a number in it."""
        inexact = me.ValueException(
            "The bucket policy has a number that can't be rewritten exactly, "
            "so it was not changed. Edit the policy text and retry.")

        def exact_float(text):
            value = float(text)
            try:
                exact = math.isfinite(value) and Decimal(text) == Decimal(repr(value))
            except InvalidOperation:
                exact = False
            if not exact:
                raise inexact
            return value

        def exact_integer(text):
            try:
                return int(text)
            except ValueError:
                raise inexact from None

        if policy_text:
            json.loads(policy_text, parse_float=exact_float, parse_int=exact_integer)

    @classmethod
    def _statement_is_well_formed(cls, statement):
        """True when a decoded statement has the structure the policy grammar requires.

        Valid JSON is not a valid policy. The audit only draws a conclusion
        from statements it can read as written; anything else is unknown.
        """
        if not isinstance(statement, dict) or not cls._STATEMENT_KEYS.issuperset(statement):
            return False
        if statement.get("Effect") not in ("Allow", "Deny"):
            return False
        if not isinstance(statement.get("Sid", ""), str):
            return False
        for name in ("Principal", "Action", "Resource"):
            if (name in statement) == (f"Not{name}" in statement):
                return False
            block = statement[name] if name in statement else statement[f"Not{name}"]
            if name == "Principal":
                if not cls._principal_is_well_formed(block):
                    return False
            elif not cls._is_pattern_block(block):
                return False
        return "Condition" not in statement or cls._condition_is_well_formed(statement["Condition"])

    @classmethod
    def _deny_is_transport_only(cls, statement):
        """True only for a Deny conditioned solely on aws:SecureTransport being false.

        Such a statement can deny plain-HTTP requests and nothing else, whatever
        its Principal, Action and Resource are. Any other condition shape is
        treated as a Deny that may apply.
        """
        condition = statement.get("Condition")
        if not isinstance(condition, dict) or list(condition) != ["Bool"]:
            return False
        keys = condition["Bool"]
        if not isinstance(keys, dict) or len(keys) != 1:
            return False
        key, value = next(iter(keys.items()))
        if not isinstance(key, str) or key.lower() != "aws:securetransport":
            return False
        if isinstance(value, list):
            if len(value) != 1:
                return False
            value = value[0]
        if value is False:
            return True
        return isinstance(value, str) and value.lower() == "false"

    def _resource_covers_entire_prefix(self, resource):
        """Accept only a trailing-star resource with an unambiguous literal base."""
        prefix_arn = f"arn:aws:s3:::{self.bucket_name}/{self.folder_path}"
        for pattern in self._as_list(resource):
            if not isinstance(pattern, str) or not pattern.endswith("*"):
                continue
            literal = pattern[:-1]
            if any(char in literal for char in ("*", "?", "[")):
                continue
            if prefix_arn.startswith(literal):
                return True
        return False

    def _resource_may_overlap_prefix(self, resource):
        prefix_arn = f"arn:aws:s3:::{self.bucket_name}/{self.folder_path}"
        child_arn = f"{prefix_arn.rstrip('/')}/__fileman_audit_probe__"
        for pattern in self._as_list(resource):
            if not isinstance(pattern, str):
                continue
            if fnmatch.fnmatchcase(prefix_arn, pattern) or fnmatch.fnmatchcase(child_arn, pattern):
                return True
            literal = pattern.split("*", 1)[0].split("?", 1)[0].split("[", 1)[0]
            if literal.startswith(prefix_arn) or prefix_arn.startswith(literal):
                return True
        return False

    def _get_account_public_access_block(self):
        # Must use the same session as self.client: under an assumed role a
        # separate session would audit a different account than the one the
        # bucket calls actually run against.
        session = self._build_session()
        with _S3_CLIENT_LOCK:
            sts = session.client("sts")
            s3control = session.client("s3control")
        account_id = sts.get_caller_identity()["Account"]
        response = s3control.get_public_access_block(AccountId=account_id)
        return response.get("PublicAccessBlockConfiguration") or {}

    def _audit_existing_object(self, file_path):
        details = {
            "bucket": self.bucket_name,
            "prefix": self.folder_path,
            "file_path": file_path,
            "method": "object",
            "authenticated_head": None,
            "anonymous_head_status": None,
        }
        try:
            self.client.head_object(Bucket=self.bucket_name, Key=file_path)
            details["authenticated_head"] = "exists"
        except ClientError as exc:
            code = self._error_code(exc)
            details["authenticated_head"] = code or "error"
            details["status"] = "unknown"
            details["failure"] = safe_error_detail(
                exc, "s3.head_object", "s3:GetObject")
            return False, ["Authenticated HeadObject could not confirm the object."], details
        except Exception as exc:
            details["authenticated_head"] = "error"
            details["status"] = "unknown"
            details["failure"] = safe_error_detail(exc, "s3.head_object", "s3:GetObject")
            return False, ["Authenticated HeadObject failed safely."], details

        try:
            response = requests.head(self.public_s3_url(file_path), allow_redirects=True, timeout=3)
            details["anonymous_head_status"] = response.status_code
        except Exception as exc:
            details["status"] = "unknown"
            details["failure"] = safe_error_detail(exc, "s3.anonymous_head_object")
            return False, ["Anonymous HeadObject failed safely."], details

        if 200 <= response.status_code < 400:
            details["status"] = "public"
            return True, [], details
        if response.status_code in (401, 403):
            details["status"] = "private"
            return False, [f"Anonymous HeadObject returned {response.status_code}."], details
        details["status"] = "unknown"
        return False, [f"Anonymous HeadObject returned indeterminate status {response.status_code}."], details

    def check_public_access_for_prefix(self, file_path=None):
        """Return tri-state evidence for anonymous access to this manager prefix."""
        if file_path:
            ok, issues, details = self._audit_existing_object(file_path)
            if details.get("status") != "public":
                return ok, issues, details

            # A successful anonymous request proves this key is public, not the
            # entire FileManager prefix. Require whole-prefix policy evidence
            # before caching a manager-wide public result.
            policy_ok, policy_issues, policy_details = self.check_public_access_for_prefix()
            details["policy_evidence"] = policy_details
            if policy_ok:
                return True, [], details
            details["status"] = "unknown"
            return False, [
                "The object is public but whole-prefix public access could not be established."
            ] + list(policy_issues or []), details

        issues = []
        details = {
            "bucket": self.bucket_name,
            "prefix": self.folder_path,
            "method": "policy",
            "policy": None,
            "bucket_public_access_block": None,
            "account_public_access_block": None,
        }

        try:
            policy_text = self.client.get_bucket_policy(Bucket=self.bucket_name).get("Policy")
            policy = self._decode_policy(policy_text) if policy_text else None
            if not isinstance(policy, dict):
                raise ValueError("bucket policy is not a JSON object")
            if not self._POLICY_KEYS.issuperset(policy) or "Statement" not in policy:
                raise ValueError("bucket policy is not a policy document")
            # The text as read: a decoded number can differ from the one in the
            # policy, and infinity cannot be stored as JSON at all.
            details["policy"] = policy_text
        except ClientError as exc:
            code = self._error_code(exc)
            if code in ("NoSuchBucketPolicy", "NoSuchPolicy", "404"):
                details["status"] = "private"
                return False, ["No bucket policy grants anonymous access to this prefix."], details
            details["status"] = "unknown"
            details["failure"] = safe_error_detail(
                exc, "s3.get_bucket_policy", "s3:GetBucketPolicy")
            return False, ["Unable to read bucket policy safely."], details
        except Exception as exc:
            details["status"] = "unknown"
            details["failure"] = safe_error_detail(exc, "s3.parse_bucket_policy")
            return False, ["Unable to parse bucket policy safely."], details

        raw_statements = policy["Statement"]
        statements = raw_statements if isinstance(raw_statements, list) else [raw_statements]
        covering_allow = False
        ambiguous_allow = False
        matching_deny = False

        if not statements or not all(
                self._statement_is_well_formed(statement) for statement in statements):
            details["status"] = "unknown"
            return False, ["The bucket policy has a statement this check cannot read safely."], details

        for statement in statements:
            if statement.get("Effect") == "Deny" and self._statement_can_get_object(statement):
                if "NotResource" in statement or self._resource_may_overlap_prefix(statement.get("Resource")):
                    # A transport-only deny cannot refuse the HTTPS requests
                    # this backend hands out, so it does not override an allow.
                    if (self._deny_is_transport_only(statement)
                            and urlparse(self.endpoint_url or "").scheme == "https"):
                        details["transport_only_deny"] = True
                    else:
                        matching_deny = True
                continue
            if statement.get("Effect") != "Allow":
                continue
            if any(key in statement for key in ("NotPrincipal", "NotAction", "NotResource")):
                # An allow written by exclusion may reach anonymous GetObject on
                # this prefix; it is never conclusive either way.
                if (("NotPrincipal" in statement
                        or self._principal_is_public(statement.get("Principal")))
                        and self._statement_can_get_object(statement)
                        and ("NotResource" in statement
                             or self._resource_may_overlap_prefix(statement.get("Resource")))):
                    ambiguous_allow = True
                continue
            if not self._principal_is_public(statement.get("Principal")):
                continue
            if not self._action_can_get_object(statement.get("Action")):
                continue
            if statement.get("Condition"):
                if self._resource_may_overlap_prefix(statement.get("Resource")):
                    ambiguous_allow = True
                continue
            if self._resource_covers_entire_prefix(statement.get("Resource")):
                covering_allow = True
            elif self._resource_may_overlap_prefix(statement.get("Resource")):
                ambiguous_allow = True

        if matching_deny:
            details["status"] = "unknown"
            return False, ["A matching deny may override anonymous GetObject access."], details
        if not covering_allow:
            if ambiguous_allow:
                details["status"] = "unknown"
                return False, ["The bucket policy has only conditional or partial public access."], details
            details["status"] = "private"
            return False, ["Bucket policy does not grant anonymous GetObject for the entire prefix."], details

        try:
            response = self.client.get_public_access_block(Bucket=self.bucket_name)
            bucket_pab = response.get("PublicAccessBlockConfiguration") or {}
        except ClientError as exc:
            code = self._error_code(exc)
            if code in ("NoSuchPublicAccessBlockConfiguration", "NoSuchPublicAccessBlock", "404"):
                bucket_pab = {}
            else:
                details["status"] = "unknown"
                details["failure"] = safe_error_detail(
                    exc, "s3.get_public_access_block",
                    "s3:GetBucketPublicAccessBlock")
                return False, ["Unable to read bucket Public Access Block safely."], details
        details["bucket_public_access_block"] = bucket_pab

        try:
            account_pab = self._get_account_public_access_block()
        except ClientError as exc:
            code = self._error_code(exc)
            if code in ("NoSuchPublicAccessBlockConfiguration", "NoSuchPublicAccessBlock", "404"):
                account_pab = {}
            else:
                details["status"] = "unknown"
                details["failure"] = safe_error_detail(
                    exc, "s3control.get_public_access_block",
                    "s3:GetAccountPublicAccessBlock")
                return False, ["Unable to read account Public Access Block safely."], details
        except Exception as exc:
            details["status"] = "unknown"
            details["failure"] = safe_error_detail(
                exc, "s3control.get_public_access_block",
                "s3:GetAccountPublicAccessBlock")
            return False, ["Unable to read account Public Access Block safely."], details
        details["account_public_access_block"] = account_pab

        for scope, config in (("Bucket", bucket_pab), ("Account", account_pab)):
            # BlockPublicPolicy rejects future PutBucketPolicy calls but does
            # not disable an existing policy. RestrictPublicBuckets changes the
            # effective read posture and is therefore conclusive here.
            if config.get("RestrictPublicBuckets"):
                issues.append(f"{scope} Public Access Block prevents effective public bucket policies.")
        if issues:
            details["status"] = "private"
            return False, issues, details

        details["status"] = "public"
        return True, [], details

    def make_path_public(self):
        # Get the current bucket policy (if any)
        current_policy, policy_text = self._read_policy_for_rewrite()
        statements = current_policy.get("Statement", [])

        # Check if our public-read rule for the prefix already exists
        public_read_sid = f"AllowPublicReadForPrefix_{self.folder_path.replace('/', '_')}"
        already_exists = any(stmt.get("Sid") == public_read_sid for stmt in statements)

        if already_exists:
            return

        self._require_exact_numbers(policy_text)

        # Construct the public read statement for the given prefix
        new_statement = {
            "Sid": public_read_sid,
            "Effect": "Allow",
            "Principal": "*",
            "Action": "s3:GetObject",
            "Resource": f"arn:aws:s3:::{self.bucket_name}/{self.folder_path}*"
        }

        # Add and apply the new policy
        current_policy["Statement"].append(new_statement)
        self.client.put_bucket_policy(
            Bucket=self.bucket_name,
            Policy=json.dumps(current_policy))

    def make_path_private(self):
        # Get the current bucket policy (if any)
        current_policy, policy_text = self._read_policy_for_rewrite()
        statements = current_policy.get("Statement", [])

        # Check if our public-read rule for the prefix exists
        public_read_sid = f"AllowPublicReadForPrefix_{self.folder_path.replace('/', '_')}"
        exists = any(stmt.get("Sid") == public_read_sid for stmt in statements)

        if not exists:
            return

        self._require_exact_numbers(policy_text)

        # Remove the public read statement for the given prefix
        statements = [stmt for stmt in statements if stmt.get("Sid") != public_read_sid]

        # Apply the updated policy
        current_policy["Statement"] = statements
        self.client.put_bucket_policy(
            Bucket=self.bucket_name,
            Policy=json.dumps(current_policy))

    def download(self, file_path: str, local_path: str) -> None:
        """Download a file from S3 to a local path"""
        try:
            with open(local_path, 'wb') as local_file:
                self.client.download_fileobj(self.bucket_name, file_path, local_file)
        except ClientError as e:
            raise Exception(f"Failed to download file from S3: {e}")

    # -------------------------------
    # CORS MANAGEMENT FOR DIRECT UPLOADS
    # -------------------------------
    def get_cors_configuration(self) -> Optional[Dict[str, Any]]:
        """
        Return the current CORS configuration for the bucket, or None if not set.
        """
        try:
            resp = self.client.get_bucket_cors(Bucket=self.bucket_name)
            return resp
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") == "NoSuchCORSConfiguration":
                return None
            raise

    def _default_direct_upload_cors_rule(
        self,
        allowed_origins: List[str],
        allowed_methods: Optional[List[str]] = None,
        allowed_headers: Optional[List[str]] = None,
        expose_headers: Optional[List[str]] = None,
        max_age_seconds: int = 3000,
    ) -> Dict[str, Any]:
        """
        Build a single CORS rule suitable for direct uploads via pre-signed PUT/POST.
        Note: S3 CORS applies at the bucket level, not per-prefix. Access is still
        enforced by IAM policies and the fact that we use pre-signed URLs.
        """
        if not allowed_origins or not any(str(o).strip() for o in allowed_origins):
            raise ValueError("allowed_origins must contain at least one origin")
        methods = allowed_methods or ["PUT", "HEAD"]
        headers = allowed_headers or ["*"]  # simplest and safest for signed uploads
        expose = expose_headers or ["ETag", "x-amz-request-id", "x-amz-id-2", "x-amz-version-id"]

        return {
            "CORSRules": [
                {
                    "AllowedOrigins": allowed_origins,
                    "AllowedMethods": methods,
                    "AllowedHeaders": headers,
                    "ExposeHeaders": expose,
                    "MaxAgeSeconds": max_age_seconds,
                }
            ]
        }

    def check_cors_configuration_for_direct_upload(
        self,
        allowed_origins: List[str],
        required_methods: Optional[List[str]] = None,
        required_headers: Optional[List[str]] = None,
    ) -> Tuple[bool, List[str], Optional[Dict[str, Any]]]:
        """
        Validate current CORS config can support direct uploads from the given origins.

        Returns:
            (ok, issues, current_config)
        """
        if not allowed_origins or not any(str(o).strip() for o in allowed_origins):
            raise ValueError("allowed_origins must contain at least one origin")
        issues: List[str] = []
        config = self.get_cors_configuration()
        if config is None:
            return False, ["No CORS configuration set on this bucket."], None

        if required_methods is None:
            required_methods = ["POST", "HEAD"] if self.server_side_encryption else ["PUT", "HEAD"]
        required_methods = [m.upper() for m in required_methods]
        # For PUT we often need Content-Type. For POST, headers are not required (fields are in the form).
        # Using "*" for AllowedHeaders is the simplest and reduces edge cases.
        if required_headers is None:
            required_headers = [] if self.server_side_encryption else ["content-type"]
        required_headers = [h.lower() for h in required_headers]

        # Flatten rules
        cors_rules: List[Dict[str, Any]] = config.get("CORSRules", [])

        def origin_is_covered(origin: str) -> bool:
            for rule in cors_rules:
                origins = rule.get("AllowedOrigins", [])
                if "*" in origins or origin in origins:
                    # methods
                    methods = [m.upper() for m in rule.get("AllowedMethods", [])]
                    if not all(m in methods for m in required_methods):
                        continue
                    # headers
                    hdrs = [h.lower() for h in rule.get("AllowedHeaders", [])]
                    if "*" in hdrs:
                        return True
                    if not all(h in hdrs for h in required_headers):
                        continue
                    return True
            return False

        for origin in allowed_origins:
            if not origin_is_covered(origin):
                issues.append(f"Origin not covered for direct upload: {origin}")

        return (len(issues) == 0), issues, config

    def update_cors_configuration_for_direct_upload(
        self,
        allowed_origins: List[str],
        allowed_methods: Optional[List[str]] = None,
        allowed_headers: Optional[List[str]] = None,
        expose_headers: Optional[List[str]] = None,
        max_age_seconds: int = 3000,
        merge: bool = True,
    ) -> Dict[str, Any]:
        """
        Ensure CORS allows direct uploads from allowed_origins.
        If merge=True, append our rule to any existing rules instead of replacing.
        """
        # Validate input
        if not allowed_origins or not any(str(o).strip() for o in allowed_origins):
            raise ValueError("allowed_origins must contain at least one origin")
        # If current config already satisfies requirements, do nothing
        ok, issues, current = self.check_cors_configuration_for_direct_upload(
            allowed_origins=allowed_origins,
            required_methods=allowed_methods,
            required_headers=allowed_headers,
        )
        if ok:
            return {
                "changed": False,
                "message": "Existing CORS configuration already supports direct uploads.",
                "issues": [],
                "applied_configuration": current,
            }

        new_rule_config = self._default_direct_upload_cors_rule(
            allowed_origins=allowed_origins,
            allowed_methods=allowed_methods or (["POST", "HEAD"] if self.server_side_encryption else ["PUT", "HEAD"]),
            allowed_headers=allowed_headers or ["*"],
            expose_headers=expose_headers,
            max_age_seconds=max_age_seconds,
        )

        if merge and current:
            merged = dict(CORSRules=[*current.get("CORSRules", []), *new_rule_config["CORSRules"]])
            self.client.put_bucket_cors(Bucket=self.bucket_name, CORSConfiguration=merged)
            applied = merged
        else:
            # Replace entirely with our single rule
            self.client.put_bucket_cors(Bucket=self.bucket_name, CORSConfiguration=new_rule_config)
            applied = new_rule_config

        return {
            "changed": True,
            "message": "CORS configuration updated to support direct uploads.",
            "issues": issues,
            "applied_configuration": applied,
        }

    def ensure_cors_for_direct_upload(
        self,
        allowed_origins: List[str],
        allowed_methods: Optional[List[str]] = None,
        allowed_headers: Optional[List[str]] = None,
        expose_headers: Optional[List[str]] = None,
        max_age_seconds: int = 3000,
        merge: bool = True,
    ) -> Dict[str, Any]:
        """
        Convenience wrapper that checks and updates CORS as needed.

        Example:
            backend.ensure_cors_for_direct_upload(
                ["http://localhost:3000", "https://your-prod-domain.com"]
            )
        """
        if not allowed_origins or not any(str(o).strip() for o in allowed_origins):
            raise ValueError("allowed_origins must contain at least one origin")
        result = self.update_cors_configuration_for_direct_upload(
            allowed_origins=allowed_origins,
            allowed_methods=allowed_methods,
            allowed_headers=allowed_headers,
            expose_headers=expose_headers,
            max_age_seconds=max_age_seconds,
            merge=merge,
        )
        # Re-check to confirm
        ok, issues, current = self.check_cors_configuration_for_direct_upload(
            allowed_origins=allowed_origins,
            required_methods=allowed_methods,
            required_headers=allowed_headers,
        )
        result.update({
            "verified": ok,
            "post_update_issues": issues,
            "current_configuration": current,
        })
        return result
