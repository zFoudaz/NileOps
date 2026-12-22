from botocore.exceptions import ClientError


class _FakeBody:
    def __init__(self, data: bytes) -> None:
        self._data = data

    def read(self) -> bytes:
        return self._data


class FakeS3Client:
    """Minimal in-memory boto3 S3 client stub for offline unit tests."""

    def __init__(self, existing_buckets=None, page_size: int = 2) -> None:
        self.buckets: dict[str, dict[str, tuple[bytes, str]]] = {
            b: {} for b in (existing_buckets or [])
        }
        self.page_size = page_size
        self.fail_get_with: ClientError | None = None
        self.fail_head_with: ClientError | None = None
        self.create_bucket_calls = 0

    def head_bucket(self, Bucket: str):
        if self.fail_head_with is not None:
            raise self.fail_head_with
        if Bucket not in self.buckets:
            raise ClientError(
                {"Error": {"Code": "404", "Message": "Not Found"}, "ResponseMetadata": {"HTTPStatusCode": 404}},
                "HeadBucket",
            )
        return {}

    def create_bucket(self, Bucket: str):
        self.create_bucket_calls += 1
        if Bucket in self.buckets:
            raise ClientError(
                {"Error": {"Code": "BucketAlreadyOwnedByYou", "Message": "Already exists"}},
                "CreateBucket",
            )
        self.buckets[Bucket] = {}
        return {}

    def put_object(self, Bucket: str, Key: str, Body: bytes, ContentType: str = "application/octet-stream"):
        if Bucket not in self.buckets:
            raise ClientError(
                {"Error": {"Code": "NoSuchBucket", "Message": "No such bucket"}, "ResponseMetadata": {"HTTPStatusCode": 404}},
                "PutObject",
            )
        self.buckets[Bucket][Key] = (Body, ContentType)
        return {}

    def get_object(self, Bucket: str, Key: str):
        if self.fail_get_with is not None:
            raise self.fail_get_with
        bucket = self.buckets.get(Bucket)
        if bucket is None or Key not in bucket:
            raise ClientError(
                {"Error": {"Code": "NoSuchKey", "Message": "The specified key does not exist."}, "ResponseMetadata": {"HTTPStatusCode": 404}},
                "GetObject",
            )
        data, content_type = bucket[Key]
        return {"Body": _FakeBody(data), "ContentType": content_type}

    def list_objects_v2(self, Bucket: str, Prefix: str = "", ContinuationToken: str | None = None):
        bucket = self.buckets.get(Bucket, {})
        matching = sorted(k for k in bucket.keys() if k.startswith(Prefix))
        start = int(ContinuationToken) if ContinuationToken else 0
        page = matching[start : start + self.page_size]
        next_idx = start + self.page_size
        is_truncated = next_idx < len(matching)
        resp = {
            "Contents": [{"Key": k} for k in page],
            "IsTruncated": is_truncated,
        }
        if is_truncated:
            resp["NextContinuationToken"] = str(next_idx)
        return resp

    def delete_objects(self, Bucket: str, Delete: dict):
        bucket = self.buckets.get(Bucket, {})
        deleted = []
        for obj in Delete.get("Objects", []):
            key = obj["Key"]
            if key in bucket:
                del bucket[key]
                deleted.append({"Key": key})
        return {"Deleted": deleted}
