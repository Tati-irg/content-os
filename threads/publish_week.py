import json
import os
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen

PROFILE = "28685339387816848"
HERE = Path(__file__).parent
STATE = HERE / "receipts.json"


def api(path, data=None):
    request = Request("https://graph.threads.net/v1.0/" + path,
                      data=urlencode(data).encode() if data is not None else None,
                      headers={"Authorization": "Bearer " + os.environ["THREADS_TOKEN"]})
    with urlopen(request, timeout=30) as response:
        return json.load(response)


def checkpoint(records):
    STATE.write_text(json.dumps(records, indent=2) + "\n")
    subprocess.run(["git", "add", str(STATE)], check=True)
    subprocess.run(["git", "-c", "user.name=Content OS", "-c",
                    "user.email=github-actions[bot]@users.noreply.github.com",
                    "commit", "-m", "Record Threads publication progress"], check=True)
    subprocess.run(["git", "push", "origin", "HEAD:main"], check=True)


def run():
    slots = json.loads((HERE / "week.json").read_text())
    now = datetime.now(timezone.utc)
    for slot, parts in slots.items():
        delta = (datetime.fromisoformat(slot) - now).total_seconds()
        if not -300 < delta <= 900:
            continue
        records = json.loads(STATE.read_text()) if STATE.exists() else {}
        steps = records.setdefault(slot, [])
        if len(steps) == len(parts) and steps[-1].get("post"):
            return
        profile = api("me?fields=id,username")
        if profile != {"id": PROFILE, "username": "irg_psy"}:
            raise RuntimeError("Unexpected Threads profile")
        time.sleep(max(delta - (datetime.now(timezone.utc) - now).total_seconds(), 0))
        for index, body in enumerate(parts):
            if index == len(steps):
                payload = {"media_type": "TEXT", "text": body}
                if index:
                    payload["reply_to_id"] = steps[index - 1]["post"]
                container = api(PROFILE + "/threads", payload)["id"]
                steps.append({"container": container})
                checkpoint(records)
            step = steps[index]
            if step.get("post"):
                continue
            if step.get("publishing"):
                raise RuntimeError("Check previous publication before retrying")
            for attempt in range(20):
                status = api(step["container"] + "?fields=status")["status"]
                if status == "FINISHED":
                    break
                if status != "IN_PROGRESS":
                    raise RuntimeError("Container status: " + status)
                time.sleep(3)
            else:
                raise RuntimeError("Container still processing")
            step["publishing"] = True
            checkpoint(records)
            step["post"] = api(PROFILE + "/threads_publish", {"creation_id": step["container"]})["id"]
            checkpoint(records)
        return


if __name__ == "__main__":
    run()
