"""Offline M2 contract tests: no AWS credentials or clients."""
from copy import deepcopy
import hashlib
import io
import json
from pathlib import Path
import sys
import unittest
from unittest import mock

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"m2"/"infra"/"lambda"))
from finance import InvalidDocument, parse_candidate, validate_invoice
from worker import Services, claim, normalize, extract, validate, review, failure, dispatch, TransientStageError, OperationalError

CANDIDATE={"vendor":"Test","invoice_number":"T-001","invoice_date":"2026-01-01","currency":"USD",
           "line_items":[{"description":"Paper","quantity":"2","unit_price":"12.50","amount":"25.00"}],
           "subtotal":"25.00","tax":"2.50","total":"27.50"}
SOURCE="Currency: USD\nSubtotal: 25.00\nTax: 2.50\nTotal: 27.50\n"


class AwsError(Exception):
    def __init__(self, code):
        self.response={"Error":{"Code":code}}


class FakeS3:
    def __init__(self):
        self.objects={}
    def get_object(self,Bucket,Key,IfMatch=None):
        if Key not in self.objects:
            raise AwsError("NoSuchKey")
        raw=self.objects[Key]
        if IfMatch is not None and IfMatch.strip('"')!=hashlib.md5(raw).hexdigest():
            raise AwsError("PreconditionFailed")
        return {"Body":io.BytesIO(raw),"ContentLength":len(raw)}
    def put_object(self,Bucket,Key,Body,IfNoneMatch,ContentType):
        assert IfNoneMatch=="*"
        if Key in self.objects:
            raise AwsError("PreconditionFailed")
        self.objects[Key]=Body


class FakeDDB:
    def __init__(self):
        self.rows={}
    def put_item(self,TableName,Item,ConditionExpression):
        assert ConditionExpression=="attribute_not_exists(document_id)"
        doc=Item["document_id"]["S"]
        if doc in self.rows:
            raise AwsError("ConditionalCheckFailedException")
        self.rows[doc]=deepcopy(Item)
    def get_item(self,TableName,Key,ConsistentRead):
        assert ConsistentRead
        return {"Item":deepcopy(self.rows.get(Key["document_id"]["S"],{}))}
    def update_item(self,**kw):
        row=self.rows[kw["Key"]["document_id"]["S"]]
        vals=kw["ExpressionAttributeValues"]
        if row["owner"]!=vals[":ow"]:
            raise AwsError("ConditionalCheckFailedException")
        if "demo_retry" in kw["UpdateExpression"]:
            if "demo_retry" in row:
                raise AwsError("ConditionalCheckFailedException")
            row["demo_retry"]=vals[":yes"]
        else:
            if row["status"]!=vals[":processing"]:
                raise AwsError("ConditionalCheckFailedException")
            row["status"]=vals[":st"]
            for i in range(len(vals)-3):
                row[kw["ExpressionAttributeNames"][f"#f{i}"]]=vals[f":v{i}"]


class FakeBedrock:
    def __init__(self):
        self.calls=0
        self.raw=json.dumps(CANDIDATE)
        self.stop="end_turn"
        self.error=None
    def converse(self,**kwargs):
        self.calls+=1
        if self.error:
            raise AwsError(self.error)
        return {"output":{"message":{"content":[{"text":self.raw}]}},
                "usage":{"inputTokens":42,"outputTokens":17},"stopReason":self.stop}


class FakeTextract:
    def __init__(self):
        self.calls=0
    def detect_document_text(self,Document):
        self.calls+=1
        return {"Blocks":[{"BlockType":"LINE","Text":line} for line in SOURCE.splitlines()]}


class FakeSQS:
    def __init__(self):
        self.messages={}
    def send_message(self,**kwargs):
        self.messages.setdefault(kwargs["MessageDeduplicationId"], json.loads(kwargs["MessageBody"]))


class M2Test(unittest.TestCase):
    def setUp(self):
        self.s3=FakeS3()
        self.db=FakeDDB()
        self.bedrock=FakeBedrock()
        self.textract=FakeTextract()
        self.queue=FakeSQS()
        self.svc=Services(self.s3,self.db,self.bedrock,self.textract,self.queue,"bucket","table","queue","model",True)

    def event(self,key="incoming/a.txt",raw=SOURCE.encode(),owner="execution"):
        self.s3.objects[key]=raw
        return {"owner":owner,"event":{"source":"aws.s3","detail-type":"Object Created","detail":{
            "bucket":{"name":"bucket"},"object":{"key":key,"etag":hashlib.md5(raw).hexdigest()}}}}

    def claimed(self,**kwargs):
        state=self.event(**kwargs)
        state["claim"]={"result":claim(state,self.svc)}
        return state

    def stage(self,state,name,fn):
        result=fn(state,self.svc)
        state[name]={"result":result}
        return result

    def full(self,state):
        self.stage(state,"normalized",normalize)
        self.stage(state,"extraction",extract)
        return self.stage(state,"validation",validate)

    def test_schema_and_totals(self):
        doc=validate_invoice(CANDIDATE,SOURCE)
        self.assertEqual(doc["total_minor"],2750)
        self.assertEqual(doc["line_items"][0]["amount_minor"],2500)

    def test_wrong_total(self):
        bad={**CANDIDATE,"total":"99.00"}
        with self.assertRaisesRegex(InvalidDocument,"TOTAL_ARITHMETIC"):
            validate_invoice(bad,"Currency: USD\n")

    def test_currency_requires_explicit_consistent_source_evidence(self):
        for source in (SOURCE.replace("Currency: USD\n", ""),
                       SOURCE.replace("Currency: USD", "Currency: EUR"),
                       SOURCE.replace("Total: 27.50", "Total: EUR 27.50"),
                       SOURCE.replace("Currency: USD", "Note: use USD"),
                       SOURCE.replace("Currency: USD", "Currency: $")):
            with self.subTest(source=source), self.assertRaisesRegex(InvalidDocument, "SCHEMA_CURRENCY"):
                validate_invoice(CANDIDATE, source)
        for source in ("currency: usd\nTotal: 27.50\n", "Total: USD 27.50\n", "Total: 27.50 USD\n"):
            with self.subTest(source=source):
                self.assertEqual(validate_invoice(CANDIDATE, source)["currency"], "USD")

    def test_fabricated_currency_routes_to_review_without_publication(self):
        state=self.claimed(raw=SOURCE.replace("Currency: USD\n", "").encode())
        outcome=self.full(state)
        self.assertEqual(outcome, {"status":"REVIEW_REQUIRED", "reason":"SCHEMA_CURRENCY"})
        self.assertEqual(review(state, self.svc)["status"], "REVIEW_REQUIRED")
        self.assertFalse(any(k.startswith("validated/") for k in self.s3.objects))

    def test_silent_model_correction_caught(self):
        with self.assertRaisesRegex(InvalidDocument,"SOURCE_AMOUNT_MISMATCH"):
            validate_invoice(CANDIDATE,SOURCE.replace("27.50","99.00"))

    def test_forbid_extra_keys_and_float_amounts(self):
        for bad in [{**CANDIDATE,"extra":"x"},{**CANDIDATE,"total":27.5},
                    {**CANDIDATE,"invoice_date":"2026-02-31"},{**CANDIDATE,"currency":"XYZ"}]:
            with self.subTest(bad=bad), self.assertRaises(InvalidDocument):
                validate_invoice(bad,SOURCE)

    def test_parser_fence_duplicate_and_truncated(self):
        raw=json.dumps(CANDIDATE)
        self.assertEqual(parse_candidate("```json\n"+raw+"\n```"),CANDIDATE)
        for bad in ['{"x":1,"x":2}','{"x":','{} extra','[1]','{"x": NaN}']:
            with self.subTest(bad=bad), self.assertRaises(InvalidDocument):
                parse_candidate(bad)

    def test_text_full_and_same_event_replay(self):
        state=self.claimed()
        result=self.full(state)
        self.assertEqual(result["status"],"ACCEPTED")
        self.assertEqual(self.bedrock.calls,1)
        self.assertEqual(self.textract.calls,0)
        self.assertEqual(self.svc.item(result["document_id"])["status"],"ACCEPTED")
        # Retry after terminal write returns the same validated object.
        self.assertEqual(validate(state,self.svc),result)
        replay=self.event(owner="second")
        self.assertEqual(claim(replay,self.svc)["status"],"DUPLICATE")
        duplicate=self.event(key="incoming/copy.txt",owner="third")
        self.assertEqual(claim(duplicate,self.svc)["status"],"DUPLICATE")
        self.assertEqual(self.bedrock.calls,1)

    def test_claim_same_owner_and_inflight(self):
        state=self.claimed()
        self.assertEqual(claim(state,self.svc)["status"],"CLAIMED")
        self.assertEqual(claim(self.event(owner="other"),self.svc)["status"],"IN_FLIGHT")

    def test_ocr(self):
        state=self.claimed(key="incoming/a.png",raw=b"\x89PNG\r\n\x1a\nimage")
        result=self.full(state)
        self.assertTrue(result["ocr_used"])
        self.assertEqual(self.textract.calls,1)

    def test_disabled_ocr_routes_image_to_review_without_service_calls(self):
        self.svc.ocr_enabled=False
        self.svc.textract=None
        state=self.claimed(key="incoming/a.png",raw=b"\x89PNG\r\n\x1a\nimage")
        self.assertEqual(self.stage(state,"normalized",normalize),
                         {"status":"REVIEW_REQUIRED","reason":"OCR_DISABLED_BY_ACCOUNT"})
        result=review(state,self.svc)
        self.assertEqual(result["status"],"REVIEW_REQUIRED")
        self.assertEqual(result["reason"],"OCR_DISABLED_BY_ACCOUNT")
        self.assertEqual(self.bedrock.calls,0)
        self.assertEqual(self.textract.calls,0)
        self.assertEqual(len(self.queue.messages),1)
        self.assertFalse(any(k.startswith("validated/") for k in self.s3.objects))
        self.assertEqual(self.full(self.claimed(key="incoming/normal.txt"))["status"],"ACCEPTED")

    def test_native_ocr_subscription_error_not_silently_skipped(self):
        state=self.claimed(key="incoming/a.png",raw=b"\x89PNG\r\n\x1a\nimage")
        def blocked(**kwargs):
            raise AwsError("SubscriptionRequiredException")
        with mock.patch.object(self.textract,"detect_document_text",side_effect=blocked):
            with self.assertRaises(AwsError):
                normalize(state,self.svc)
        self.assertEqual(self.bedrock.calls,0)

    def test_unsupported_no_model_review_idempotent(self):
        state=self.claimed(key="incoming/a.csv",raw=b"csv")
        result=review(state,self.svc)
        self.assertEqual(result["reason"],"UNSUPPORTED_INPUT")
        self.assertEqual(review(state,self.svc),result)
        self.assertEqual(len(self.queue.messages),1)
        self.assertEqual(self.bedrock.calls,0)

    def test_rejected_extension_does_not_poison_valid_content(self):
        invalid=self.claimed(key="incoming/a.csv",raw=SOURCE.encode())
        review(invalid,self.svc)
        good=self.claimed(key="incoming/a.txt",raw=SOURCE.encode(),owner="other")
        self.assertEqual(good["claim"]["result"]["status"],"CLAIMED")
        self.assertEqual(self.full(good)["status"],"ACCEPTED")

    def test_bad_finance_review(self):
        state=self.claimed(raw=SOURCE.replace("27.50","99.00").encode())
        self.stage(state,"normalized",normalize)
        self.stage(state,"extraction",extract)
        outcome=self.stage(state,"validation",validate)
        self.assertEqual(outcome["reason"],"SOURCE_AMOUNT_MISMATCH")
        self.assertEqual(review(state,self.svc)["status"],"REVIEW_REQUIRED")
        self.assertFalse(any(k.startswith("validated/") for k in self.s3.objects))

    def test_controlled_retry_before_model_call(self):
        state=self.claimed(key="incoming/retry.txt")
        self.stage(state,"normalized",normalize)
        with self.assertRaises(TransientStageError):
            extract(state,self.svc)
        self.assertEqual(self.bedrock.calls,0)
        self.assertEqual(extract(state,self.svc)["status"],"EXTRACTED")
        self.assertEqual(extract(state,self.svc)["status"],"EXTRACTED")
        self.assertEqual(self.bedrock.calls,1)

    def test_model_output_truncated(self):
        state=self.claimed()
        self.stage(state,"normalized",normalize)
        self.bedrock.stop="max_tokens"
        self.assertEqual(self.stage(state,"extraction",extract)["reason"],"MODEL_OUTPUT_INCOMPLETE")
        self.assertEqual(review(state,self.svc)["status"],"REVIEW_REQUIRED")

    def test_transient_vs_access_denied(self):
        state=self.claimed()
        self.stage(state,"normalized",normalize)
        self.bedrock.error="ThrottlingException"
        with self.assertRaises(TransientStageError):
            dispatch({"op":"extract","state":state},self.svc)
        self.bedrock.error="AccessDeniedException"
        with self.assertRaises(AwsError):
            dispatch({"op":"extract","state":state},self.svc)
        self.assertEqual(failure(state,self.svc)["status"],"ERROR")
        self.assertEqual(self.svc.item(state["claim"]["result"]["document_id"])["status"],"ERROR")

    def test_source_change_fails_closed(self):
        state=self.claimed()
        self.s3.objects["incoming/a.txt"]=b"different"
        with self.assertRaises(AwsError):
            normalize(state,self.svc)

    def test_invalid_event_rejected(self):
        state=self.event()
        state["event"]["detail"]["bucket"]["name"]="other"
        with self.assertRaises(OperationalError):
            claim(state,self.svc)

    def test_asl_targets_and_routes(self):
        states=json.loads((ROOT/"m2"/"infra"/"workflow.asl.json").read_text())["States"]
        for name,s in states.items():
            destinations=([s["Next"]] if "Next" in s else [])+([s["Default"]] if "Default" in s else [])
            destinations += [x["Next"] for x in s.get("Choices",[])+s.get("Catch",[])]
            self.assertTrue(all(d in states for d in destinations),name)
        self.assertEqual(states["RouteClaim"]["Choices"][0]["Next"],"Duplicate")
        self.assertIn("TransientStageError",states["Extract"]["Retry"][0]["ErrorEquals"])
        self.assertEqual(states["Extract"]["Catch"][0]["Next"],"OperationalFailure")


if __name__=="__main__":
    unittest.main()
