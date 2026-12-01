"""Safe Railway entrypoint for the persistent Content OS coordinator."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time


def required(name):
    value = os.environ.get(name, "").strip()
    if not value:
        raise SystemExit(f"missing required environment variable: {name}")
    return value


def main():
    if os.environ.get("CONTENT_OS_LIVE") != "YES":
        raise SystemExit("worker is locked; set CONTENT_OS_LIVE=YES only after the no-publish review")

    root = Path(os.environ.get("CONTENT_OS_STATE_DIR", "/data"))
    # Stable Railway domain for the protected director bridge. The domain is
    # public metadata; access to inbox data still requires a random 256-bit token.
    os.environ.setdefault(
        "CONTENT_OS_PUBLIC_URL",
        "https://content-os-production-489f8ad1.up.railway.app",
    )
    root.mkdir(parents=True, exist_ok=True)
    raw_commands = os.environ.get("CONTENT_OS_COMMANDS_JSON", "").strip()
    if raw_commands:
        commands = json.loads(raw_commands)
    else:
        required("GEMINI_API_KEY")
        adapter = str(Path(__file__).with_name("gemini_role.py"))
        commands = {
            stage: [sys.executable, adapter, stage]
            for stage in ("research", "plan06", "text07", "factcheck08",
                          "text07_final", "visual09", "audit", "package")
        }
    needed = {"research", "plan06", "text07", "text07_final", "visual09", "audit", "package"}
    missing = sorted(needed - commands.keys())
    if missing:
        raise SystemExit("real role adapters are missing: " + ", ".join(missing))

    telegram_raw = os.environ.get("CONTENT_OS_TELEGRAM_CONFIG_JSON", "").strip()
    if telegram_raw:
        telegram = json.loads(telegram_raw)
    else:
        telegram = {
            "control_chat_id": required("TELEGRAM_CONTROL_CHAT_ID"),
            "allowed_user_ids": [int(x) for x in required("TELEGRAM_ALLOWED_USER_IDS").split(",")],
            "topics": {
                "research": int(required("TELEGRAM_TOPIC_RESEARCH")),
                "plan06": int(required("TELEGRAM_TOPIC_PLAN")),
                "text07": int(required("TELEGRAM_TOPIC_TEXT")),
                "factcheck08": int(required("TELEGRAM_TOPIC_FACTCHECK")),
                "visual09": int(required("TELEGRAM_TOPIC_VISUAL")),
                "publication/gates": int(required("TELEGRAM_TOPIC_PUBLICATION")),
                "decisions": int(required("TELEGRAM_TOPIC_DECISIONS")),
            },
        }
    saved_topics = root / "telegram_topics.json"
    if saved_topics.exists():
        try:
            telegram.setdefault("topics", {}).update(
                json.loads(saved_topics.read_text(encoding="utf-8"))
            )
        except (OSError, ValueError, TypeError):
            pass
    config = {
        "commands": commands,
        "telegram": telegram,
        # Telegram is an inbox and review surface. Ordinary findings are kept
        # for the director instead of starting an expensive production run.
        "hybrid_director": True,
    }
    config_path = root / "config.json"
    temporary = root / "config.json.tmp"
    temporary.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(config_path)
    bridge = subprocess.Popen([
        sys.executable, str(Path(__file__).with_name("director_bridge.py"))
    ])
    worker = subprocess.Popen([
        sys.executable, str(Path(__file__).with_name("orchestrator.py")),
        "--root", str(root), "--config", str(config_path), "serve", "--interval", "2"
    ])
    while True:
        if bridge.poll() is not None:
            worker.terminate()
            raise SystemExit(f"director bridge stopped: {bridge.returncode}")
        if worker.poll() is not None:
            bridge.terminate()
            raise SystemExit(f"coordinator stopped: {worker.returncode}")
        time.sleep(2)


if __name__ == "__main__":
    main()
