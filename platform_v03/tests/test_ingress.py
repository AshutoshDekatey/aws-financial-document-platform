import hashlib
import io
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "infra" / "lambda"))
from handler import MAX_BYTES, process


class AwsError(Exception):
    def __init__(self, code):
        self.response = {"Error": {"Code": code}}


class FakeS3:
    def __init__(self):
        self.objects = {}
        self.reads = 0
        self.writes = 0
        self.failures = []

    def get_object(self, Bucket, Key):
        self.reads += 1
        raw = self.objects[Key]
        return {"ContentLength": len(raw), "Body": io.BytesIO(raw)}

    def put_object(self, Bucket, Key, Body, ContentType, IfNoneMatch):
        self.writes += 1
        assert IfNoneMatch == "*"
        if self.failures:
            raise AwsError(self.failures.pop(0))
        if Key in self.objects:
            raise AwsError("PreconditionFailed")
        self.objects[Key] = Body


class IntakeTest(unittest.TestCase):
    def setUp(self):
        self.s3 = FakeS3()
        self.key = "incoming/invoice.txt"
        self.raw = b"synthetic invoice 100 INR"
        self.s3.objects[self.key] = self.raw

    def invoke(self, key=None):
        return process({"key": self.key if key is None else key},
                       self.s3, "sandbox", sleep=lambda _: None)

    def test_accept_and_receipt(self):
        result = self.invoke()
        digest = hashlib.sha256(self.raw).hexdigest()
        self.assertEqual(result["status"], "ACCEPTED")
        self.assertEqual(result["receipt_key"], f"receipts/{digest}.json")
        self.assertEqual(json.loads(self.s3.objects[result["receipt_key"]]), {
            "schema_version": 1, "sha256": digest, "source_key": self.key,
            "byte_count": len(self.raw), "status": "ACCEPTED",
        })

    def test_replay_same_key(self):
        first = self.invoke()
        old = self.s3.objects[first["receipt_key"]]
        self.assertEqual(self.invoke()["status"], "DUPLICATE")
        self.assertEqual(old, self.s3.objects[first["receipt_key"]])

    def test_replay_different_key(self):
        first = self.invoke()
        self.s3.objects["incoming/copy.txt"] = self.raw
        second = self.invoke("incoming/copy.txt")
        self.assertEqual(second["status"], "DUPLICATE")
        self.assertEqual(first["receipt_key"], second["receipt_key"])
        self.assertEqual(len([k for k in self.s3.objects if k.startswith("receipts/")]), 1)

    def test_changed_bytes(self):
        first = self.invoke()
        self.s3.objects[self.key] += b" changed"
        second = self.invoke()
        self.assertEqual(second["status"], "ACCEPTED")
        self.assertNotEqual(second["receipt_key"], first["receipt_key"])

    def test_reject_bad_keys(self):
        for key in ["receipts/fake.txt", "incoming/a.pdf", "incoming/../a.txt",
                    "incoming/x/y.txt", "incoming/.txt", None, 123, "incoming/a.txt\n"]:
            with self.subTest(key=key):
                self.assertEqual(self.invoke(key=key if key is not None else "")["status"], "REJECTED")
        self.assertEqual(self.s3.reads, 0)

    def test_bad_event(self):
        for value in [None, [], {}, {"key": self.key, "bucket": "other"}, {"key": None}]:
            self.assertEqual(process(value, self.s3, "sandbox")["reason"], "INVALID_EVENT" if not isinstance(value, dict) or set(value) != {"key"} else "INVALID_KEY")

    def test_empty(self):
        self.s3.objects[self.key] = b" \n"
        self.assertEqual(self.invoke()["reason"], "EMPTY_DOCUMENT")

    def test_bad_encoding(self):
        self.s3.objects[self.key] = b"\xff"
        self.assertEqual(self.invoke()["reason"], "INVALID_UTF8")

    def test_oversized(self):
        self.s3.objects[self.key] = b"x" * (MAX_BYTES + 1)
        self.assertEqual(self.invoke()["reason"], "TOO_LARGE")
        self.assertEqual(self.s3.writes, 0)

    def test_boundary(self):
        self.s3.objects[self.key] = b"x" * MAX_BYTES
        self.assertEqual(self.invoke()["status"], "ACCEPTED")

    def test_transient_conflict_retried(self):
        self.s3.failures = ["ConditionalRequestConflict", "409"]
        self.assertEqual(self.invoke()["status"], "ACCEPTED")
        self.assertEqual(self.s3.writes, 3)

    def test_retry_is_bounded(self):
        self.s3.failures = ["409"] * 3
        with self.assertRaises(AwsError):
            self.invoke()
        self.assertEqual(self.s3.writes, 3)

    def test_permissions_surface(self):
        self.s3.failures = ["AccessDenied"]
        with self.assertRaises(AwsError):
            self.invoke()


if __name__ == "__main__":
    unittest.main()
