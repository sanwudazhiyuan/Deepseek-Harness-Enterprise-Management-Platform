#!/usr/bin/env python3
"""Phase-1 acceptance: ingest, audited timeline, audit list, and archive.

Run against a live Compose stack::

    export DSHP_ADMIN_PASSWORD=...
    export SMOKE_BASE=http://localhost:8080
    python scripts/smoke_m4.py

Requires a running instance (the M2 smoke leaves one; re-open it through the
portal if it has stopped) and Docker CLI access to that instance's container
for its environment.

Every check prints PASS/FAIL and the script exits non-zero on the first
failure, so a partial run is never mistaken for acceptance.
"""

from __future__ import annotations

import io
import os
import subprocess
import sys
import zipfile
from typing import Any

import httpx

BASE = os.environ.get("SMOKE_BASE", "http://localhost:8080")
ADMIN_PASSWORD = os.environ.get("DSHP_ADMIN_PASSWORD", "")
COMPOSE = ["docker", "compose"]


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"{'PASS' if ok else 'FAIL'} {name}{f' [{detail}]' if detail else ''}")
    if not ok:
        raise SystemExit(1)


def admin_client() -> tuple[httpx.Client, dict[str, str]]:
    client = httpx.Client(base_url=BASE, timeout=30.0)
    response = client.post(
        "/api/auth/login",
        json={
            "username": os.environ.get("DSHP_ADMIN_USERNAME", "admin"),
            "password": ADMIN_PASSWORD,
        },
    )
    check("admin login", response.status_code in (200, 204), str(response.status_code))
    return client, {"X-CSRF-Token": client.cookies["dshp_csrf"]}


def instance_credentials(public_id: str) -> tuple[str, str]:
    name = f"dshp-{public_id.replace('-', '')}"
    output = subprocess.run(
        ["docker", "inspect", "-f", "{{range .Config.Env}}{{println .}}{{end}}", name],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    env = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
    return env["DSH_PLATFORM_INSTANCE_TOKEN"], env["DSH_PLATFORM_INSTANCE_SECRET"]


def _first_running_instance(admin: httpx.Client) -> dict[str, Any]:
    payload = admin.get("/api/admin/instances").json()
    running = [item for item in payload["items"] if item["state"] == "running"]
    check("a running instance exists", bool(running), str(len(running)))
    instance: dict[str, Any] = running[0]
    return instance


def main() -> int:
    if not ADMIN_PASSWORD:
        print("DSHP_ADMIN_PASSWORD is required (it is the bootstrap admin password)")
        return 2

    admin, headers = admin_client()
    instance = _first_running_instance(admin)
    public_id = instance["public_id"]
    token, secret = instance_credentials(public_id)

    probe = subprocess.run(
        [
            *COMPOSE,
            "exec",
            "-T",
            "platform-api",
            "python",
            "/app/scripts/ingest_probe.py",
            "--instance",
            instance["id"],
            "--token",
            token,
            "--secret",
            secret,
        ],
        capture_output=True,
        text=True,
    )
    check("ingest accepted", probe.returncode == 0, (probe.stdout + probe.stderr).strip()[:300])

    conversations = admin.get("/api/admin/conversations").json()["items"]
    match = next(
        (row for row in conversations if row["title"].startswith("这是验收对话")),
        None,
    )
    check("conversation listed", match is not None, f"total={len(conversations)}")
    assert match is not None  # narrowed by the check above

    missing_reason = admin.get(f"/api/admin/conversations/{match['id']}")
    check(
        "timeline requires a reason",
        missing_reason.status_code == 400
        and missing_reason.json()["error"]["code"] == "reason_required",
        str(missing_reason.status_code),
    )

    timeline = admin.get(
        f"/api/admin/conversations/{match['id']}", params={"reason": "phase-1 acceptance"}
    )
    body = timeline.json()
    check(
        "timeline served",
        timeline.status_code == 200 and len(body["timeline"]) == 2,
        str(timeline.status_code),
    )
    check("view recorded", body["view_recorded"] is True)

    audit = admin.get("/api/admin/audit", params={"action": "conversation.view"}).json()["items"]
    check("view appears in audit", len(audit) >= 1, str(len(audit)))

    # Drop a transcript into the instance home, archive it, then download.
    # Staged from inside the worker container: the data root is a container
    # path, and on Windows (Docker Desktop) it is not reachable from the host.
    fixture = (
        "from pathlib import Path; "
        f"path = Path('/data/dsh/homes') / {instance['user']['id']!r} / "
        f"{instance['project']['id']!r} / 'sessions' / 'acceptance-session.jsonl'; "
        "path.parent.mkdir(parents=True, exist_ok=True); "
        'path.write_text(\'{"seq":1,"type":"user/message"}\\n\', encoding=\'utf-8\'); '
        "print(path)"
    )
    seeded = subprocess.run(
        [*COMPOSE, "exec", "-T", "worker", "python", "-c", fixture],
        capture_output=True,
        text=True,
    )
    check(
        "session transcript staged",
        seeded.returncode == 0,
        (seeded.stdout + seeded.stderr).strip()[:200],
    )

    archive_job = subprocess.run(
        [*COMPOSE, "exec", "-T", "worker", "python", "-m", "worker.cli", "archive"],
        capture_output=True,
        text=True,
    )
    check("archive job ran", archive_job.returncode == 0, archive_job.stdout.strip()[:200])

    download = admin.get(f"/api/admin/conversations/{match['id']}/archive")
    check(
        "archive download",
        download.status_code == 200 and download.headers["content-type"] == "application/zip",
        str(download.status_code),
    )
    with zipfile.ZipFile(io.BytesIO(download.content)) as bundle:
        names = bundle.namelist()
    check(
        "archive contains the transcript",
        any(name.endswith(".jsonl") for name in names),
        str(names),
    )

    print("PASS Phase-1 acceptance")
    return 0


if __name__ == "__main__":
    sys.exit(main())
