# Send audit events to Splunk

Audit events and guard decisions go to a Splunk HTTP Event Collector (HEC). The same steps work for Sumo Logic and for any HTTPS endpoint that accepts CEF or NDJSON.

!!! warning "Verification"
    Delivery was tested against a local stand-in that records requests and answers scripted statuses. It has **not** been sent to a real Splunk or Sumo Logic.

## Steps

1. In Splunk, create a HEC token (Settings > Data inputs > HTTP Event Collector) and note its index.
2. Put the token in the server's environment, for example `SPLUNK_HEC_TOKEN`. AgentQila stores only the reference `env:SPLUNK_HEC_TOKEN`.
3. Open **Integrations > Add from gallery > Splunk**, enter the collector URL (`https://<host>:8088/services/collector/event`), the reference and optionally the index. Or:

```
agentqila connectors presets create splunk_hec --set url=https://splunk.example.com:8088/services/collector/event --set token=env:SPLUNK_HEC_TOKEN
```

4. Press **Test**: one marker event (`cc:test:...`) is sent and only the status is reported. Turn it on.

Events arrive with `sourcetype=cc_audit`. Search `index=<yours> sourcetype=cc_audit event.class=guard`. The event id (`event.event_id`) is stable, so de-duplicate on it: delivery is at least once.

## Variants

* **Sumo Logic**: preset *Sumo Logic*; the HTTP source URL carries a token, so give a reference to it (`env:SUMO_COLLECTOR_URL`).
* **CEF to a SIEM collector**: preset *CEF over HTTPS*.
* **Signature check at the receiver**: preset *Signed webhook*; the receiver recomputes `HMAC-SHA256(secret, body)` and compares it with `X-CC-Signature`.

Set the failure mode to *fail closed* only if an audited action must stop when the sink cannot keep up (see [Connectors](../concepts/connectors.md#failure-modes)).
