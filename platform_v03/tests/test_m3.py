import copy
from datetime import datetime, timezone
import importlib.util
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch, Mock

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"scripts"))
import m3


def load(name,path):
    spec=importlib.util.spec_from_file_location(name,path)
    module=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


etl=load("m3_etl",ROOT/"m3"/"infra"/"etl.py")
api=load("m3_status",ROOT/"m3"/"infra"/"lambda"/"status.py")


def invoice(doc="a"*64):
    return {"schema_version":1,"document_id":doc,"source_key":"incoming/test.txt",
            "source_etag":"b"*32,"model_id":"amazon.nova-micro-v1:0","ocr_used":False,
            "vendor":"Synthetic","invoice_number":"T-1","invoice_date":"2026-01-01",
            "currency":"USD","line_items":[{"description":"Paper","quantity":"3",
                 "unit_price_minor":1000,"amount_minor":3000}],
            "subtotal_minor":3000,"tax_minor":300,"total_minor":3300}


class FakeS3:
    def __init__(self):
        self.objects={}
    def get_paginator(self,name):
        assert name=="list_objects_v2"
        return self
    def paginate(self,Bucket,Prefix):
        yield {"Contents":[{"Key":k} for k in self.objects if k.startswith(Prefix)]}
    def copy_object(self,Bucket,Key,CopySource):
        self.objects[Key]=self.objects[CopySource["Key"]]
    def delete_object(self,Bucket,Key):
        del self.objects[Key]


class ETLTests(unittest.TestCase):
    def test_projection_and_minor_units(self):
        row=etl.project(invoice())
        self.assertEqual(set(row),set(etl.HEADER))
        self.assertEqual(row["total_minor"],3300)
        self.assertEqual(row["line_count"],1)
        self.assertEqual(etl.key_for(row),"curated/invoice_date=2026-01-01/currency=USD/"+"a"*64+".parquet")
    def test_reject_bad_contract(self):
        for k,v in (("document_id","../../bad"),("currency","XYZ"),("invoice_date","2026-02-30"),
                    ("total_minor",3301),("subtotal_minor",3000.0),("ocr_used",True),
                    ("schema_version",2),("source_key","curated/test.txt")):
            with self.subTest(k=k), self.assertRaises(ValueError):
                etl.project({**invoice(),k:v})
    def test_rounded_decimal_matches_m2(self):
        row=invoice()
        row["line_items"][0].update(quantity="1.5",unit_price_minor=5,amount_minor=8)
        row.update(subtotal_minor=8,tax_minor=1,total_minor=9)
        self.assertEqual(etl.project(row)["total_minor"],9)
        row["line_items"][0]["amount_minor"]=7
        with self.assertRaises(ValueError):
            etl.project(row)
    def test_duplicate_or_conflict(self):
        row=invoice()
        self.assertEqual(len(etl.deduplicate([row,copy.deepcopy(row)])),1)
        with self.assertRaises(ValueError):
            etl.deduplicate([row,{**row,"vendor":"Another"}])
    def test_replay_replaces_only_same_key(self):
        s=FakeS3(); row=etl.project(invoice())
        second=etl.project(invoice("b"*64))
        s.objects["staging/first/part-0.parquet"]=b"old"
        s.objects["staging/first/_SUCCESS"]=b""
        etl.publish(s,"bucket","staging/first/",row)
        s.objects["staging/second/part-0.parquet"]=b"other"
        etl.publish(s,"bucket","staging/second/",second)
        s.objects["staging/replay/part-0.parquet"]=b"new"
        etl.publish(s,"bucket","staging/replay/",row)
        self.assertEqual(s.objects,{etl.key_for(row):b"new",etl.key_for(second):b"other"})
    def test_ambiguous_output_not_published(self):
        s=FakeS3()
        s.objects={"staging/x/part-1.parquet":b"a","staging/x/part-2.parquet":b"b"}
        with self.assertRaises(ValueError):
            etl.publish(s,"bucket","staging/x/",etl.project(invoice()))
        self.assertEqual(len(s.objects),2)
    def test_partition_existing_verified(self):
        glue=Mock()
        row=etl.project(invoice())
        sd={"Columns":[{"Name":"document_id","Type":"string"}]}
        glue.batch_create_partition.return_value={"Errors":[{"ErrorDetail":{"ErrorCode":"AlreadyExistsException"}}]}
        glue.get_partition.return_value={"Partition":{"StorageDescriptor":{
                    **sd,"Location":"s3://bucket/"+etl.partition_prefix(row)}}}
        etl.ensure_partition(glue,"bucket","db","table",sd,row)
        glue.get_partition.return_value["Partition"]["StorageDescriptor"]["Location"]="s3://other/"
        with self.assertRaises(ValueError):
            etl.ensure_partition(glue,"bucket","db","table",sd,row)
    def test_partition_error_not_swallowed(self):
        glue=Mock()
        glue.batch_create_partition.return_value={"Errors":[{"ErrorDetail":{"ErrorCode":"AccessDeniedException"}}]}
        with self.assertRaises(ValueError):
            etl.ensure_partition(glue,"bucket","db","table",{"Columns":[]},etl.project(invoice()))


class ApiTests(unittest.TestCase):
    def event(self,doc="a"*64,method="GET"):
        return {"requestContext":{"http":{"method":method}},"pathParameters":{"document_id":doc}}
    def test_allowlist_read(self):
        ddb=Mock()
        ddb.get_item.return_value={"Item":{"status":{"S":"ACCEPTED"},"owner":{"S":"secret"},
                   "output_key":{"S":"validated/a.json"},"ocr_used":{"S":"false"}}}
        result=api.process(self.event(),ddb,"table")
        self.assertEqual(result["statusCode"],200)
        self.assertEqual(json.loads(result["body"]),{"document_id":"a"*64,"status":"ACCEPTED",
                         "output_key":"validated/a.json","ocr_used":False})
        ddb.get_item.assert_called_once_with(TableName="table",Key={"document_id":{"S":"a"*64}},ConsistentRead=True)
    def test_bad_and_missing(self):
        ddb=Mock()
        self.assertEqual(api.process(self.event("bad"),ddb,"table")["statusCode"],400)
        self.assertEqual(api.process(self.event(method="POST"),ddb,"table")["statusCode"],405)
        ddb.get_item.assert_not_called()
        ddb.get_item.return_value={}
        self.assertEqual(api.process(self.event(),ddb,"table")["statusCode"],404)
    def test_signing_scope_and_auth(self):
        creds={"AccessKeyId":"TEST","SecretAccessKey":"NOT-A-REAL-KEY","SessionToken":"SYNTHETIC"}
        when=datetime(2026,1,1,tzinfo=timezone.utc)
        domain="https://abc123.execute-api.us-east-1.amazonaws.com/documents/"
        headers=m3.signature_headers(domain+"a"*64,"us-east-1",creds,when)
        self.assertEqual(headers["x-amz-date"],"20260101T000000Z")
        self.assertIn("TEST/20260101/us-east-1/execute-api/aws4_request",headers["Authorization"])
        self.assertIn("SignedHeaders=host;x-amz-date;x-amz-security-token",headers["Authorization"])
        self.assertIn("Signature=",headers["Authorization"])
        changed=m3.signature_headers(domain+"b"*64,"us-east-1",creds,when)
        self.assertNotEqual(headers["Authorization"],changed["Authorization"])
        with self.assertRaises(RuntimeError):
            m3.signature_headers("https://example.com/documents/"+"a"*64,"us-east-1",creds,when)
    def test_run_scope(self):
        run="abcd"*4
        cfg=m3.make_config("us-east-1","123456789012",run)
        self.assertEqual(cfg["intake"]["name"],"adp-m2-"+run)
        self.assertEqual(cfg["database"],"adp_m3_"+run)
        self.assertEqual(m3.expected_keys([invoice()]),{etl.key_for(etl.project(invoice()))})


if __name__=="__main__":
    unittest.main()
