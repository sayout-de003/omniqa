"""Evidence objects. Keys start with the organisation id. Objects are write-once."""

from functools import lru_cache
from pathlib import Path
from typing import Protocol

from .config import get_settings
from .errors import Conflict, NotFound


class Storage(Protocol):
    def put(self, key: str, data: bytes, mime_type: str) -> str: ...
    def get(self, key: str) -> bytes: ...
    def delete(self, key: str) -> None: ...


class FilesystemStorage:
    def __init__(self, root: str):
        self.root = Path(root).resolve()

    def _path(self, key: str) -> Path:
        p = (self.root / key).resolve()
        if not p.is_relative_to(self.root):
            raise NotFound("Object not found")
        return p

    def put(self, key: str, data: bytes, mime_type: str) -> str:
        p = self._path(key)
        p.parent.mkdir(parents=True, exist_ok=True)
        try:
            with p.open("xb") as f:
                f.write(data)
        except FileExistsError:
            if p.read_bytes() != data:
                raise Conflict("Evidence is immutable") from None
        return key

    def get(self, key: str) -> bytes:
        try:
            return self._path(key).read_bytes()
        except FileNotFoundError:
            raise NotFound("Object not found") from None

    def delete(self, key: str) -> None:
        self._path(key).unlink(missing_ok=True)


class S3Storage:
    def __init__(self, bucket: str, endpoint: str | None):
        import boto3

        self.bucket = bucket
        self.c = boto3.client("s3", endpoint_url=endpoint)

    def put(self, key: str, data: bytes, mime_type: str) -> str:
        try:
            self.c.put_object(Bucket=self.bucket, Key=key, Body=data, ContentType=mime_type, IfNoneMatch="*")
        except self.c.exceptions.ClientError as e:
            if e.response["ResponseMetadata"]["HTTPStatusCode"] != 412:
                raise
            if self.get(key) != data:
                raise Conflict("Evidence is immutable") from None
        return key

    def get(self, key: str) -> bytes:
        try:
            return self.c.get_object(Bucket=self.bucket, Key=key)["Body"].read()
        except self.c.exceptions.NoSuchKey:
            raise NotFound("Object not found") from None

    def delete(self, key: str) -> None:
        self.c.delete_object(Bucket=self.bucket, Key=key)


@lru_cache
def get_storage() -> Storage:
    s = get_settings()
    return S3Storage(s.s3_bucket, s.s3_endpoint) if s.storage_backend == "s3" else FilesystemStorage(s.storage_path)
