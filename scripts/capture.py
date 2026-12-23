from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "apps" / "web"
EVIDENCE = ROOT / "docs" / "evidence"
VIDEO_OUTPUT = EVIDENCE / "generated"


def main() -> int:
    web_url = os.environ.get("LEDGERFLOW_WEB_URL", "http://127.0.0.1:3100")
    try:
        import urllib.request

        with urllib.request.urlopen(web_url, timeout=5) as response:  # noqa: S310
            if response.status != 200:
                print(
                    "Live capture stopped: the configured web release is not healthy.",
                    file=sys.stderr,
                )
                return 2
    except Exception:
        print("Live capture stopped: the configured web release is not reachable.", file=sys.stderr)
        return 2

    env = os.environ.copy()
    env["LEDGERFLOW_CAPTURE"] = "1"
    command = ["npm", "run", "e2e:live"]
    if os.name == "nt":
        command = ["cmd.exe", "/d", "/s", "/c", "npm run e2e:live"]
    result = subprocess.run(  # noqa: S603
        command, cwd=WEB, env=env, capture_output=True, text=True, check=False
    )
    if result.stdout:
        print(result.stdout, end="")
    if result.returncode != 0 and result.stderr:
        print(result.stderr, file=sys.stderr, end="")

    screenshot_names = (
        "overview.png",
        "payments.png",
        "payment-unknown.png",
        "payment-timeline.png",
        "ledger.png",
        "payout-approval.png",
        "reconciliation-mismatch.png",
        "reconciliation-clean.png",
        "activity.png",
        "demo-lab.png",
        "settings.png",
        "mobile-overview.png",
    )
    for name in screenshot_names:
        screenshot = EVIDENCE / name
        if screenshot.is_file():
            print(f"Live screenshot: {screenshot.relative_to(ROOT)}")

    if result.returncode != 0:
        print(
            "No walkthrough recording was retained because the six-step live Demo lab "
            "did not pass.",
            file=sys.stderr,
        )
        return result.returncode

    videos = sorted(
        (WEB / "test-results" / "live-video").rglob("*.webm"),
        key=lambda path: path.stat().st_mtime_ns,
        reverse=True,
    )
    if not videos:
        print(
            "Live capture completed without producing the walkthrough recording.", file=sys.stderr
        )
        return 2

    VIDEO_OUTPUT.mkdir(parents=True, exist_ok=True)
    destination = VIDEO_OUTPUT / "walkthrough.webm"
    shutil.copy2(videos[0], destination)
    print(f"Live walkthrough recording: {destination.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
