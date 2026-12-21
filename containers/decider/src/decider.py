import time
from pathlib import Path

from sdk import rpc, result


def main():
    cursor = Path("/data/schedule-cursor")
    while True:
        try:
            message = result(rpc("receive"))
            if message and message["from"]["type"] == "$scheduler":
                body = message["body"]
                if isinstance(body, dict) and body.get("type") == "decide":
                    targets = body["targets"]
                    try:
                        index = int(cursor.read_text())
                    except (FileNotFoundError, ValueError):
                        index = 0
                    target = targets[index % len(targets)] if targets else None
                    delivery = {"to": target, "body": {"type": "heartbeat", "at": int(time.time())}} if target else None
                    response = rpc("schedule_decision", nonce=body["nonce"], delivery=delivery, parent=message.get("event_id"))
                    if targets and ("ok" in response or response.get("error") == "scheduler_target_denied"):
                        cursor.write_text(str((index + 1) % len(targets)))
        except (OSError, ValueError, RuntimeError):
            pass
        time.sleep(1)


if __name__ == "__main__":
    main()
