"""Glue 5.0 Spark job: incrementally publish verified invoice headers as Parquet.

The bounded sandbox uses one canonical object per immutable document. A bookmark
is only a source checkpoint; it does not make append-only output replay-safe.
"""
from copy import deepcopy
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import json
import re
import sys
import uuid

MAX_DOCUMENTS = 100
CURRENCIES = {"USD", "EUR", "GBP", "INR", "CAD", "AUD"}
HEADER = ("document_id", "vendor", "invoice_number", "subtotal_minor", "tax_minor",
          "total_minor", "line_count", "ocr_used", "model_id", "source_key",
          "invoice_date", "currency")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def money(value):
    require(type(value) is int and 0 <= value < 2**63, "Invalid minor units")
    return value


def project(row):
    """Reject invalid upstream contracts rather than silently dropping data."""
    require(row.get("schema_version") == 1, "Unsupported invoice schema")
    doc = row.get("document_id")
    require(isinstance(doc, str) and re.fullmatch("[a-f0-9]{64}", doc), "Invalid ID")
    for field in ("vendor", "invoice_number", "source_key", "model_id"):
        require(isinstance(row.get(field), str) and row[field].strip(), "Invalid " + field)
    require(row["source_key"].startswith("incoming/"), "Invalid source key")
    require(row["model_id"] == "amazon.nova-micro-v1:0", "Unexpected model")
    require(row.get("ocr_used") is False, "Text-only milestone prohibits OCR claims")
    require(row.get("currency") in CURRENCIES, "Unsupported currency")
    day = row.get("invoice_date")
    require(isinstance(day, str) and date.fromisoformat(day).isoformat() == day, "Invalid date")
    sub, tax, total = (money(row[k]) for k in ("subtotal_minor", "tax_minor", "total_minor"))
    lines = row.get("line_items")
    require(isinstance(lines, list) and 0 < len(lines) <= 100, "Invalid line items")
    for line in lines:
        require(isinstance(line.get("quantity"), str), "Quantity must be a decimal string")
        try:
            qty = Decimal(line["quantity"])
        except InvalidOperation as exc:
            raise ValueError("Invalid quantity") from exc
        require(qty.is_finite() and qty > 0, "Invalid quantity")
        require((qty * money(line["unit_price_minor"])).quantize(Decimal("1"), rounding=ROUND_HALF_UP) == money(line["amount_minor"]),
                "Line arithmetic mismatch")
    require(sum(line["amount_minor"] for line in lines) == sub and sub + tax == total,
            "Header arithmetic mismatch")
    return {k: (len(lines) if k == "line_count" else row[k]) for k in HEADER}


def deduplicate(rows):
    unique = {}
    for row in rows:
        clean = project(row)
        doc = clean["document_id"]
        if doc in unique:
            require(unique[doc][0] == row, "Conflicting immutable document")
        else:
            unique[doc] = (row, clean)
    return [v[1] for v in unique.values()]


def partition_prefix(row):
    return f"curated/invoice_date={row['invoice_date']}/currency={row['currency']}/"


def key_for(row):
    return partition_prefix(row) + row["document_id"] + ".parquet"


def publish(s3, bucket, staging, row):
    # Spark wrote a unique temporary directory. S3 copy publishes one complete
    # Parquet object (old or new, never partially written) at its stable key.
    entries = list(s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=staging))
    keys = [x["Key"] for page in entries for x in page.get("Contents", [])]
    files = [k for k in keys if k.endswith(".parquet") and k.rsplit("/", 1)[-1].startswith("part-")]
    require(len(files) == 1, "Expected exactly one Spark Parquet part")
    s3.copy_object(Bucket=bucket, Key=key_for(row), CopySource={"Bucket":bucket,"Key":files[0]})
    for k in keys:
        s3.delete_object(Bucket=bucket, Key=k)


def ensure_partition(glue, bucket, database, table, descriptor, row):
    location = "s3://" + bucket + "/" + partition_prefix(row)
    sd = deepcopy(descriptor)
    sd["Location"] = location
    values = [row["invoice_date"], row["currency"]]
    result = glue.batch_create_partition(DatabaseName=database, TableName=table,
                         PartitionInputList=[{"Values":values, "StorageDescriptor":sd}])
    for error in result.get("Errors", []):
        require(error.get("ErrorDetail", {}).get("ErrorCode") == "AlreadyExistsException",
                "Catalog partition creation failed: " + str(error))
    current = glue.get_partition(DatabaseName=database, TableName=table,
                                 PartitionValues=values)["Partition"]["StorageDescriptor"]
    require(current["Location"] == location and current["Columns"] == sd["Columns"],
            "Existing catalog partition definition differs")


def fault_after_publish(s3, bucket, attempt, count, row, enabled):
    """Opt-in sandbox fault: journal one actual publication, then fail before commit."""
    if not enabled:
        return
    marker = {"attempt": attempt, "input_records": count,
              "published_document_id": row["document_id"], "phase": "AFTER_PUBLISH_BEFORE_BOOKMARK"}
    s3.put_object(Bucket=bucket, Key=f"audit/{attempt}-fault.json",
                  Body=json.dumps(marker).encode(), ContentType="application/json")
    print("M4_CONTROLLED_FAILURE " + attempt, flush=True)
    raise RuntimeError("M4_CONTROLLED_FAILURE " + attempt)


def main():
    import boto3
    from awsglue.context import GlueContext
    from awsglue.job import Job
    from awsglue.utils import getResolvedOptions
    from pyspark.context import SparkContext
    from pyspark.sql import functions as F, types as T

    options = ["JOB_NAME", "bucket", "database", "table", "attempt"]
    if any(x == "--demo_fault_after_publish" or x.startswith("--demo_fault_after_publish=") for x in sys.argv):
        options.append("demo_fault_after_publish")
    args = getResolvedOptions(sys.argv, options)
    fault = args.get("demo_fault_after_publish", "0")
    require(fault in {"0", "1"}, "Invalid demo fault setting")
    bucket, database, table, attempt = (args[k] for k in ("bucket", "database", "table", "attempt"))
    require(re.fullmatch("[a-f0-9]{16}", attempt), "Invalid attempt ID")
    if fault == "1":
        require(re.fullmatch(r"adp-m2-[a-f0-9]{16}", bucket)
                and args["JOB_NAME"] == "adp-m3-" + bucket.removeprefix("adp-m2-"),
                "Failure injection allowed only in a synthetic named sandbox")
    context = GlueContext(SparkContext.getOrCreate())
    spark = context.spark_session
    job = Job(context)
    job.init(args["JOB_NAME"], args)
    source = context.create_dynamic_frame.from_options(
        connection_type="s3", connection_options={"paths":["s3://" + bucket + "/validated/"],"recurse":True},
        format="json", transformation_ctx="validated_source_v1")
    count = source.count()
    require(count <= MAX_DOCUMENTS, "Sandbox document limit exceeded")
    raw = [r.asDict(recursive=True) for r in source.toDF().collect()] if count else []
    require(len(raw) == count, "Source count mismatch")
    rows = deduplicate(raw)
    # Explicit Spark types: financial minor units use bigint; never float.
    schema = T.StructType([T.StructField(k, T.LongType() if k.endswith("_minor")
        else T.IntegerType() if k == "line_count" else T.BooleanType() if k == "ocr_used"
        else T.StringType(), False) for k in HEADER])
    df = spark.createDataFrame(rows, schema)
    s3, glue = boto3.client("s3"), boto3.client("glue")
    original = glue.get_table(DatabaseName=database, Name=table)["Table"]["StorageDescriptor"]
    # Copy only StorageDescriptor fields accepted by PartitionInput; the
    # terraform-created Hive table uses these fields.
    descriptor = {k: original[k] for k in ("Columns","InputFormat","OutputFormat",
                   "Compressed","NumberOfBuckets","SerdeInfo","BucketColumns","SortColumns",
                   "Parameters","StoredAsSubDirectories") if k in original}
    for row in rows:
        staging = f"staging/{attempt}/{uuid.uuid4().hex}/"
        (df.filter(F.col("document_id") == row["document_id"])
           .drop("invoice_date", "currency").coalesce(1)
           .write.mode("errorifexists").parquet("s3://" + bucket + "/" + staging))
        publish(s3, bucket, staging, row)
        ensure_partition(glue, bucket, database, table, descriptor, row)
        fault_after_publish(s3, bucket, attempt, count, row, fault == "1")
    # If publication or partition registration failed, don't advance checkpoint.
    job.commit()
    marker = {"attempt":attempt, "input_records":count, "published_records":len(rows),
              "document_ids":sorted(x["document_id"] for x in rows)}
    s3.put_object(Bucket=bucket, Key=f"audit/{attempt}.json",
                  Body=json.dumps(marker).encode(), ContentType="application/json")
    print("M3_GLUE_AUDIT=" + json.dumps(marker, sort_keys=True))


if __name__ == "__main__":
    main()
