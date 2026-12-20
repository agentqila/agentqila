# Send audit events to Elastic

Audit events and guard decisions are written to an Elasticsearch index or data stream through the `_bulk` API.

!!! warning "Verification"
    The body shape (an action line then the document) is unit tested and delivered to a local stand-in; it has **not** been sent to a real Elasticsearch or Elastic Cloud.

## Steps

1. Create an API key allowed to `create_doc` on the target index or data stream. Put the header value `ApiKey <key>` in an environment variable such as `ELASTIC_AUTH`.
2. **Add from gallery > Elastic**: the cluster URL, the index (default `cc-audit`) and the reference `env:ELASTIC_AUTH`.
3. **Test**, then turn it on.

Each event is one `{"create":{}}` action followed by the event. For a data stream use a name that matches an index template. Elastic Cloud also accepts OpenTelemetry directly: use the *OpenTelemetry Collector* preset against your APM endpoint for run telemetry.

## Archive instead

The preset *Archive to a file* appends NDJSON to a local file (rotated at a size). Point Filebeat, Fluent Bit, rclone or azcopy at it to reach Elastic, S3, GCS or Azure Blob. Object storage is not a built-in connector.
