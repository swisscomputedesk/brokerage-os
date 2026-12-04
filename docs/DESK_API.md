# Desk API

One desk, one JSON document. All paths relative to the desk URL (local: http://127.0.0.1:8787).

| Method | Path | What |
|---|---|---|
| GET | `/api/health` | `{"ok": true, "rev": N}` |
| GET | `/api/state` | The whole desk state, with `_rev` |
| POST | `/api/state` | Replace the state. Send `_baseRev` = the `_rev` you read. If someone saved in between you get `409 {"error":"stale","rev":N,"state":{...}}`: merge your change into that state, retry |
| GET | `/api/floor` | The Counter as this desk sees it: `orders`, `matches`, `criteria`, `commitments` |
| POST | `/api/floor/order` | Sync `{side, sku, nodes, gpus, region, term_months, price_min, price_max, rfs_from, rfs_to, interconnect, specs, commitment, principal_fp, status}`. With `id`: update. With `id` and `delete: true`: withdraw. Other fields are dropped before anything is sent to a remote floor |
| GET | `/api/pricing` | Reference prices and the term ladder |

Writes must come from the same site (the browser sends `Origin`). Scripts on the same machine can
call it directly. A Counter answers the same `/api/floor` paths (alias `/api/counter`) with `Authorization: Bearer <Counter key>`.

`principal_fp` is `hex(sha256(salt + "|" + end_party.strip().lower()))[:12]` with a random salt you
keep. Never send the end party itself.

## State shape (main collections)

```
orders     [{id, side: Bid|Offer, status, company, sku, nodes, quantity, region, term_months, price, currency,
             form_factor, interconnect, availability, contact, notes, ...}]
deals      [{id, stage, customer, supplier, sku, nodes, quantity, term_months, region, demand_price,
             supply_price, amount, total_margin, cobroker, deal_type, additional_info}]
contacts   [{id, name, company, email, role, type, warmth, notes}]
pipelines  {supplier: [...], customer: [...], deskaas: [...]}   cards: {id, kind, name, stage, next_step}
brokers    [{id, name, stage, notes}]
tasks      [{id, title, priority, status, due, created, notes, link}]
```

Unknown fields are kept. Always read, change, write back with `_baseRev`. Never write a state you
did not read first.

## A minimal client

```python
import json, urllib.request
URL = "http://127.0.0.1:8787"
def get():  return json.load(urllib.request.urlopen(URL + "/api/state"))
def put(st):
    st["_baseRev"] = st.get("_rev", 0)
    req = urllib.request.Request(URL + "/api/state", data=json.dumps(st).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    return json.load(urllib.request.urlopen(req))
st = get(); st.setdefault("tasks", []).append({"id": "T-demo", "title": "EXAMPLE: test task", "status": "open"}); print(put(st))
```
