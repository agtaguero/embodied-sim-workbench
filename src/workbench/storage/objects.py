"""Read the bytes being published. Only the trusted publisher can touch the final bucket."""

from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from hashlib import sha256

from botocore.exceptions import ClientError

from contracts.api import Grant
from contracts.artifacts import Member
from workbench.storage.content import Mismatch, verify

PART_SIZE = 16 * 1024 * 1024
GRANT_SECONDS = 300


def object_key(project, version_id, manifest_digest, index):
    return f"{project}/{version_id}/{manifest_digest}/{index}"


def error_code(exc):
    return exc.response["Error"]["Code"]


@dataclass(frozen=True)
class Objects:
    signer: object
    publisher: object
    stage: str
    final: str
    prefix: str = ""
    before_clear: Callable[[object, str, list[str]], None] | None = None

    def destination(self, key):
        # A restored site can use a different physical prefix. Logical keys,
        # multipart records and staging grants retain the original version IDs.
        return Member.relative_name(self.prefix) + "/" + key if self.prefix else key

    def grant(self, key: str, member: Member) -> Grant:
        url = self.signer.generate_presigned_url(
            "put_object",
            Params={"Bucket": self.stage, "Key": key, "ContentLength": member.size},
            ExpiresIn=GRANT_SECONDS,
        )
        return Grant(url=url, size=member.size, expires_in=GRANT_SECONDS)

    def read(self, key, member, output=None):
        try:
            response = self.publisher.get_object(Bucket=self.final, Key=self.destination(key))
        except ClientError as exc:
            if error_code(exc) == "NoSuchKey":
                return False
            raise
        with closing(response["Body"]) as stream:
            verify(stream, member, output)
        return True

    def confirmed(self, db, key, member, output=None):
        """Only settle a checkpoint after a matching read and a consumed upload ID."""
        if not self.read(key, member, output):
            return False
        if member.size > PART_SIZE:
            row = db.execute(
                "SELECT upload_id FROM transfers WHERE object_key=%s", (key,)
            ).fetchone()
            if row:
                if row["upload_id"] in self.uploads(key):
                    raise Mismatch("unresolved multipart upload")
                db.execute(
                    "DELETE FROM transfers WHERE object_key=%s AND upload_id=%s",
                    (key, row["upload_id"]),
                )
        return True

    def publish(self, db, key, member, output=None):
        if self.confirmed(db, key, member, output):
            return
        response = self.publisher.get_object(Bucket=self.stage, Key=key)
        with closing(response["Body"]) as stream:
            if response["ContentLength"] != member.size:
                row = db.execute(
                    "SELECT upload_id FROM transfers WHERE object_key=%s", (key,)
                ).fetchone()
                if row:
                    self._abort(key, row["upload_id"])
                    db.execute("DELETE FROM transfers WHERE object_key=%s", (key,))
                raise Mismatch
            self.install(db, key, member, stream)
        # Includes the case where another writer won a conditional completion.
        if not self.confirmed(db, key, member, output):
            raise Mismatch

    def install(self, db, key, member, stream):
        """Write from a verified publishing or recovery stream. Always read back afterwards."""
        try:
            if member.size <= PART_SIZE:
                content = stream.read()
                if len(content) != member.size or sha256(content).hexdigest() != member.sha256:
                    raise Mismatch
                self.publisher.put_object(
                    Bucket=self.final, Key=self.destination(key), Body=content, IfNoneMatch="*"
                )
            else:
                self._multipart(db, key, member, stream)
        except ClientError as exc:
            if exc.response["ResponseMetadata"]["HTTPStatusCode"] not in (409, 412):
                raise

    def _multipart(self, db, key, member, stream):
        target = {"Bucket": self.final, "Key": self.destination(key)}
        row = db.execute("SELECT upload_id FROM transfers WHERE object_key=%s", (key,)).fetchone()
        saved = db.execute(
            "SELECT * FROM parts WHERE object_key=%s ORDER BY part_no", (key,)
        ).fetchall()
        if row:
            target["UploadId"] = row["upload_id"]
        else:
            target["UploadId"] = self.publisher.create_multipart_upload(**target)["UploadId"]
            db.execute("INSERT INTO transfers VALUES (%s,%s)", (key, target["UploadId"]))
        try:
            remote = [
                part
                for page in self.publisher.get_paginator("list_parts").paginate(**target)
                for part in page.get("Parts", [])
            ]
            if [(part["PartNumber"], part["Size"], part["ETag"]) for part in remote] != [
                (part["part_no"], part["size"], part["etag"]) for part in saved
            ]:
                raise Mismatch
            parts = []
            checksum = sha256()
            remaining = member.size
            while remaining:
                number = len(parts) + 1
                size = min(PART_SIZE, remaining)
                content = stream.read(size)
                if len(content) != size:
                    raise Mismatch
                checksum.update(content)
                digest = sha256(content).hexdigest()
                if number <= len(saved):
                    old = saved[number - 1]
                    if (old["part_no"], old["size"], old["sha256"]) != (number, size, digest):
                        raise Mismatch
                    etag = old["etag"]
                else:
                    etag = self.publisher.upload_part(**target, PartNumber=number, Body=content)[
                        "ETag"
                    ]
                    db.execute(
                        "INSERT INTO parts VALUES (%s,%s,%s,%s,%s)",
                        (key, number, size, etag, digest),
                    )
                parts.append({"PartNumber": number, "ETag": etag})
                remaining -= size
            if len(saved) > len(parts) or checksum.hexdigest() != member.sha256:
                raise Mismatch
            self.publisher.complete_multipart_upload(
                **target, MultipartUpload={"Parts": parts}, IfNoneMatch="*"
            )
        except Mismatch:
            self._abort(key, target["UploadId"])
            db.execute("DELETE FROM transfers WHERE object_key=%s", (key,))
            raise
        except ClientError as exc:
            if error_code(exc) == "NoSuchUpload":
                db.execute("DELETE FROM transfers WHERE object_key=%s", (key,))
            raise

    def _abort(self, key, upload_id):
        try:
            self.publisher.abort_multipart_upload(
                Bucket=self.final, Key=self.destination(key), UploadId=upload_id
            )
        except ClientError as exc:
            if error_code(exc) != "NoSuchUpload":
                raise

    def uploads(self, key):
        pages = self.publisher.get_paginator("list_multipart_uploads").paginate(
            Bucket=self.final, Prefix=self.destination(key)
        )
        return [
            obj["UploadId"]
            for page in pages
            for obj in page.get("Uploads", [])
            if obj["Key"] == self.destination(key)
        ]

    def clear(self, db, key, *, remove_final):
        # Include abandoned initiations where no upload ID made it into PostgreSQL.
        uploads = self.uploads(key)
        if self.before_clear:
            self.before_clear(db, key, uploads)
        for upload_id in uploads:
            self._abort(key, upload_id)
        if self.before_clear and uploads and self.uploads(key):
            raise Mismatch("multipart abort not confirmed")
        db.execute("DELETE FROM transfers WHERE object_key=%s", (key,))
        self.signer.delete_object(Bucket=self.stage, Key=key)
        if remove_final:
            self.publisher.delete_object(Bucket=self.final, Key=self.destination(key))
