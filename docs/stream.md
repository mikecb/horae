# Event stream

How a client hears about changes without polling. Back to the [README](../README.md).

`GET /v1/stream` is a server-sent event stream that tells a client when something
changes, so it does not have to poll.

```sh
curl -N -H "Authorization: Bearer $HORAE_TOKENS" http://localhost:8750/v1/stream
```

```
id: 0
event: hello
data: {"version": "0.1.0"}

id: 1
event: anomaly.opened
data: {"anomaly_id": 12, "series": "reading:sensor.hall_temperature"}
```

Events are notices, not records: each names what changed and carries its id, and the
client fetches the record from its own endpoint.

| Event | Sent when |
|---|---|
| `hello` | The client connects. |
| `anomaly.opened`, `anomaly.closed` | A live anomaly opens or closes. |
| `rival_set.tested` | A rival set has been tested, so its probabilities may have moved. |
| `recommendation.opened`, `recommendation.<status>` | A recommendation is made, or its status changes. |
| `action.approved`, `action.due`, `action.<status>` | An action is created, falls due, or changes status. |
| `actions.halted`, `actions.resumed` | Everything is stopped, or allowed again. |
| `objective.<status>` | An objective's standing changes, for example to `at_risk`. |
| `resync` | The client fell behind and events were dropped. Refetch everything. |

Things to know:

- A comment line is sent every 15 seconds to keep the connection open.
- Events are not replayed. After a reconnect, refetch what you show.
- `action.due` is announced within 30 seconds of an action falling due. A client that
  carries out actions should still poll `GET /v1/actions?due=true` now and then, in
  case it was not connected at that moment.
- When Horae stops it drops stream connections after at most five seconds.
- Anomalies recorded by a replay are not announced.
