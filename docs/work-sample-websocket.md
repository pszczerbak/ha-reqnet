# Live work samples

REQNET 0.3.4 exposes an authenticated, read-only Home Assistant WebSocket subscription for the measured airflows and their corresponding fan drive outputs. Use the existing Home Assistant connection at `/api/websocket`.

```json
{"id": 17, "type": "reqnet/subscribe_work_samples", "entity_id": "sensor.reqnet_supply_airflow"}
```

Supply and extract use separate subscriptions. Pass the current entity ID from the entity registry, including any rename. The integration checks its configuration entry and matches the corresponding enabled fan-output sensor for the same unit. The caller needs Home Assistant read permission for both entities.

After the standard success response, an event with the same subscription ID contains `sample` and `sent_at_ms`. The latter is the server's wall-clock Unix time when the event is sent, in milliseconds.

```json
{
  "id": 17,
  "type": "event",
  "event": {
    "sample": {"received_at_ms": 1796119200000, "airflow": 180, "fan_output": 45},
    "sent_at_ms": 1796119200130
  }
}
```

`airflow` uses m³/h. `fan_output` is the reported drive output percentage. Both originate in the same validated work frame. `received_at_ms` is the server receipt time of that frame. A newly received frame can therefore refresh the sample while its measurements stay constant. The initial snapshot or a later invalidation can carry `"sample": null`. A stale, invalid, or disconnected source cannot make a current sample. Retained MQTT work frames do not refresh it. Clients should expire cached data locally and discard it immediately when navigating away or when the connection ends.

Use the standard `unsubscribe_events` request with the subscription ID to end the stream. Connection shutdown and integration unload also dispose of the subscription. A removed, disabled or renamed entity, or insufficient access, stops further delivery. Resubscribe with the current sensor after a reconnect or registry change. Unknown entities or configuration entries return `not_found`; missing read permission returns `unauthorized`.

The sample stream does not add attributes to the existing airflow sensors. Their entity IDs, state values, units and Recorder statistics metadata remain independent of the stream.
