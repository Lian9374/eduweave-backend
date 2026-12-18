from dataclasses import dataclass
from os import environ
from typing import BinaryIO

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError


class ObjectStoreUnavailable(RuntimeError):
    pass


class ObjectRangeUnsatisfiable(RuntimeError):
    pass


@dataclass
class ObjectContent:
    body: BinaryIO
    size: int
    content_range: str | None


class S3ObjectStore:
    def __init__(self, client, bucket: str):
        self.client = client
        self.bucket = bucket

    @classmethod
    def from_environment(cls):
        bucket = environ.get("S3_BUCKET")
        if not bucket:
            return None
        client = boto3.client(
            "s3",
            endpoint_url=environ.get("S3_ENDPOINT_URL"),
            region_name=environ.get("AWS_DEFAULT_REGION", "us-east-1"),
            config=Config(
                connect_timeout=3,
                read_timeout=8,
                retries={"total_max_attempts": 2, "mode": "standard"},
                s3={"addressing_style": "path"},
            ),
        )
        return cls(client, bucket)

    def put(self, key: str, data: bytes, sha256: str) -> None:
        try:
            self.client.put_object(
                Bucket=self.bucket,
                Key=key,
                Body=data,
                ContentType="application/pdf",
                Metadata={"sha256": sha256},
                IfNoneMatch="*",
            )
        except ClientError as error:
            if error.response["ResponseMetadata"]["HTTPStatusCode"] != 412:
                raise ObjectStoreUnavailable from error
            self._verify_existing(key, len(data), sha256)
        except BotoCoreError as error:
            raise ObjectStoreUnavailable from error

    def _verify_existing(self, key: str, size: int, sha256: str) -> None:
        try:
            head = self.client.head_object(Bucket=self.bucket, Key=key)
        except (ClientError, BotoCoreError) as error:
            raise ObjectStoreUnavailable from error
        if head["ContentLength"] != size or head["Metadata"].get("sha256") != sha256:
            raise ObjectStoreUnavailable("Stored object differs from the reserved version")

    def open(self, key: str, byte_range: str | None) -> ObjectContent:
        options = {"Range": byte_range} if byte_range is not None else {}
        try:
            result = self.client.get_object(Bucket=self.bucket, Key=key, **options)
        except ClientError as error:
            if error.response["ResponseMetadata"]["HTTPStatusCode"] == 416:
                raise ObjectRangeUnsatisfiable from error
            raise ObjectStoreUnavailable from error
        except BotoCoreError as error:
            raise ObjectStoreUnavailable from error
        return ObjectContent(result["Body"], result["ContentLength"], result.get("ContentRange"))
