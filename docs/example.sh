#!/bin/bash
# Run from repository root with the evaluation .env, activated venv, curl and jq.
set -euo pipefail
base=${API:-http://127.0.0.1:8000}
actors=$(curl -fsS "$base/api/eval/actors" --json '{"riders":1,"restaurants":1,"customers":1,"near":{"lat":16.3067,"lng":80.4365},"rider_capacity":2}')
field(){ jq -r ".$1[0].$2" <<<"$actors"; }
customer=$(field customers token)
shop=$(field restaurants token)
rider=$(field riders token)
rid=$(field riders id)
post(){ curl -fsS "$base/api/$1" -H "Authorization: Bearer $2" --json "$3"; }
post riders/$rid/location "$rider" '{"lat":16.3067,"lng":80.4365}'
id=$(curl -fsS "$base/api/orders" -H "Authorization: Bearer $customer" -H "Idempotency-Key: $(python -c 'import uuid;print(uuid.uuid4())')" --json "{\"restaurant_id\":\"$(field restaurants id)\",\"delivery\":{\"lat\":16.31,\"lng\":80.44},\"total\":499}" | jq -r .id)
python scripts/mock_payment_provider.py "$base" "$id" 499
for s in ACCEPTED READY;do post orders/$id/status "$shop" "{\"status\":\"$s\"}";done
for n in {1..30};do
 offer=$(curl -fsS "$base/api/riders/$rid/offers" -H "Authorization: Bearer $rider" | jq -r --arg id "$id" '.offers[]|select(.order_id==$id)|.offer_id')
 if [ -n "$offer" ];then break;fi
 sleep 1
done
test -n "$offer"
post riders/$rid/offers/$offer/accept "$rider" '{}'
curl -fsSN --max-time 15 "$base/api/orders/$id/track" -H "Authorization: Bearer $customer" &
stream=$!
sleep 1
post riders/$rid/location "$rider" '{"lat":16.308,"lng":80.439}'
post orders/$id/status "$rider" '{"status":"PICKED_UP"}'
post support/ask "$customer" "{\"order_id\":\"$id\",\"question\":\"Where is my order?\"}"
post orders/$id/status "$rider" '{"status":"DELIVERED"}'
wait "$stream"
