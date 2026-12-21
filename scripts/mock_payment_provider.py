import hmac
import json
import os
import sys
import time
import uuid

import httpx

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass


def signed(i, amount, event=None, t=None):
    raw = json.dumps(
        dict(
            id=event or str(uuid.uuid4()),
            type="payment.succeeded",
            data=dict(order_id=i, amount=amount),
        )
    ).encode()
    ts = str(t or int(time.time()))
    sig = hmac.new(
        os.environ["PAYMENT_WEBHOOK_SECRET"].encode(),
        ts.encode() + b"." + raw,
        "sha256",
    ).hexdigest()
    return dict(
        content=raw,
        headers={"X-Signature": f"t={ts},v1={sig}", "Content-Type": "application/json"},
    )


if __name__ == "__main__":
    print(
        httpx.post(
            sys.argv[1] + "/api/payments/webhook",
            **signed(sys.argv[2], int(sys.argv[3])),
        )
        .raise_for_status()
        .json()
    )
