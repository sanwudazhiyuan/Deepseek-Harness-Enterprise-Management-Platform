#!/usr/bin/env python3
"""HTTP-level edge assertions for the M0 spike.

Every check prints PASS or FAIL; the process exits non-zero if any check
failed. The browser-facing platform session is the fixed spike cookie
`spike_session=ok`; the dsh bearer cookie is injected by Traefik and is never
read, printed, or forwarded by this script.
"""
from __future__ import annotations

import html
import re
import subprocess
import sys
import time
import uuid

import httpx

BASE = "http://127.0.0.1:8080"
MOUNT = "/dsh/spike/"
SESSION = {"spike_session": "ok"}
DSH_CONTAINER = "dshp-spike-dsh"
RESULTS: list[bool] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    RESULTS.append(ok)
    print(f"{'PASS' if ok else 'FAIL'} {name}" + (f" [{detail}]" if detail else ""))
    return ok


def json_rpc(client: httpx.Client, endpoint: str, args: dict) -> tuple[int, dict | None, str]:
    """POST one dsh Connection RPC envelope and return status, JSON, raw text."""
    body = {
        "type": "client-request",
        "rpcId": f"spike-{endpoint.replace('/', '-')}",
        "method": endpoint,
        "payload": {"args": args},
    }
    response = client.post(f"{MOUNT}api/{endpoint}", json=body)
    try:
        parsed = response.json()
    except ValueError:
        parsed = None
    return response.status_code, parsed, response.text


def observer_log_lines(marker: str) -> list[str]:
    """Return dsh-process log lines for one upload marker.

    dsh 0.2.2-rc.1 does not log storage failures itself; the spike-only
    `upload_observer.mjs` plugin logs the error it rethrows, including the
    request's session and file name. Lines are returned only, never printed
    wholesale: the container log also contains the launch token.
    """
    try:
        result = subprocess.run(
            ["docker", "logs", DSH_CONTAINER],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    output = (result.stdout or "") + (result.stderr or "")
    return [
        line
        for line in output.splitlines()
        if "spike-upload-observer" in line and marker in line
    ]


def ensure_session(client: httpx.Client) -> str | None:
    """Reuse the first visible session, or create one for the upload check."""
    status, parsed, raw = json_rpc(client, "session/list", {"_request": {}})
    if status == 200 and parsed is not None:
        result = parsed.get("result") or {}
        if result.get("ok") is True:
            items = (result.get("value") or {}).get("items") or []
            if items:
                return str(items[0].get("sessionId"))
    status, parsed, raw = json_rpc(client, "session/create", {"request": {}})
    if status == 200 and parsed is not None:
        result = parsed.get("result") or {}
        if result.get("ok") is True:
            return str((result.get("value") or {}).get("sessionId"))
    print(f"      session setup failed: status={status} body={raw[:160]}")
    return None


def main() -> int:
    with httpx.Client(
        base_url=BASE,
        cookies=SESSION,
        timeout=60.0,
        follow_redirects=False,
    ) as client:
        unauth = httpx.get(f"{BASE}{MOUNT}", follow_redirects=False, timeout=30.0)
        check(
            "1. /dsh/spike/ without the session cookie is rejected",
            unauth.status_code == 401,
            f"status={unauth.status_code}",
        )

        index = client.get(MOUNT)
        body = index.text
        check(
            "2. /dsh/spike/ with the session cookie serves HTML",
            index.status_code == 200
            and "text/html" in index.headers.get("content-type", ""),
            f"status={index.status_code} content-type={index.headers.get('content-type')}",
        )

        set_cookie = ", ".join(index.headers.get_list("set-cookie"))
        check(
            "3. the browser receives no dsh-auth-* Set-Cookie",
            "dsh-auth-" not in set_cookie,
            "no dsh-auth-* header" if not set_cookie else "Set-Cookie present",
        )
        check(
            "4. the platform session cookie is not echoed back",
            "spike_session" not in set_cookie,
            "not echoed" if "spike_session" not in set_cookie else "echoed",
        )

        # dsh 0.2.2-rc.1 ships `<base href="./">` and relative plugin/asset
        # paths; the literal `api/` lives in client JS, not the HTML. Accept
        # either form, but require a relative base so a browser resolves
        # `api/...` under the mount rather than at the origin root.
        relative_base = re.search(r'<base\s+href="\./"', body) is not None
        relative_refs = re.findall(r'(?:src|href)="(?!https?:|/|#)([^"]+)"', body)
        has_literal_api = "api/" in body
        check(
            "5. HTML uses a relative base for api/ resolution",
            relative_base and bool(relative_refs),
            f"<base href='./'>={relative_base} relative_refs={len(relative_refs)} "
            f"literal_api/={'yes' if has_literal_api else 'no (dsh 0.2.2-rc.1)'}",
        )

        script = re.search(r'<script\s+src="([^"]+)"', body)
        asset_ref = html.unescape(script.group(1)) if script else ""
        if asset_ref and not re.match(r"^(?:https?:|/)", asset_ref):
            asset = client.get(f"{MOUNT}{asset_ref}")
            content_type = asset.headers.get("content-type", "")
            check(
                "6. an asset under the mount serves 200 with a JS/CSS type",
                asset.status_code == 200
                and any(token in content_type for token in ("javascript", "css")),
                f"{asset_ref.split('?')[0]} status={asset.status_code} "
                f"content-type={content_type}",
            )
        else:
            check(
                "6. an asset under the mount serves 200 with a JS/CSS type",
                False,
                "no relative <script src> found",
            )

        session_id = ensure_session(client)
        if session_id is None:
            check(
                "7. a 100 MiB upload reaches the dsh upload route without 413",
                False,
                "no session available for the upload route",
            )
        else:
            payload = b"x" * (100 * 1024 * 1024)
            marker = f"spike-upload-{uuid.uuid4().hex}.bin"
            upload_path = (
                f"{MOUNT}api/session/uploadFileBinary"
                f"?sessionId={session_id}&name={marker}"
            )
            before = observer_log_lines(marker)
            upload_status: int | None = None
            upload_body = ""
            try:
                upload = client.post(
                    upload_path,
                    content=payload,
                    headers={"Content-Type": "application/octet-stream"},
                    timeout=300.0,
                )
                upload_status = upload.status_code
                upload_body = upload.text[:200].replace("\n", " ")
                try:
                    upload_json = upload.json()
                except ValueError:
                    upload_json = None
            except httpx.HTTPError as exc:
                upload_json = None
                upload_body = f"request failed: {type(exc).__name__}"

            # dsh's route only logs the storage error because the spike-only
            # observer rethrows it; poll briefly in case the line trails the
            # response. A 502 with no such line must FAIL: that is what a dead
            # dsh, a broken auth hop, or a proxy-only failure looks like.
            evidence: list[str] = []
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                evidence = observer_log_lines(marker)
                if len(evidence) > len(before):
                    break
                time.sleep(0.1)
            new_lines = evidence[len(before):]
            abort_evidenced = any(
                "EPERM" in line and "chmod" in line for line in new_lines
            )
            ok_200 = (
                upload_status == 200
                and isinstance(upload_json, dict)
                and upload_json.get("ok") is True
            )
            abort_status = upload_status is None or (upload_status or 0) >= 500
            route_reached = upload_status not in (404, 413)
            check(
                "7. a 100 MiB upload succeeds or aborts with dsh storage evidence",
                route_reached and (ok_200 or (abort_status and abort_evidenced)),
                f"status={upload_status} 200_ok={ok_200} abort_log={abort_evidenced} "
                f"body={upload_body!r}",
            )

            # A small upload is the control: the route is alive and dsh returns
            # the same storage EPERM as a JSON body instead of aborting.
            control_marker = f"spike-control-{uuid.uuid4().hex}.bin"
            try:
                control = client.post(
                    f"{MOUNT}api/session/uploadFileBinary"
                    f"?sessionId={session_id}&name={control_marker}",
                    content=b"x" * (16 * 1024),
                    headers={"Content-Type": "application/octet-stream"},
                    timeout=60.0,
                )
                control_json = control.json()
                control_ok = (
                    control.status_code == 200
                    and control_json.get("ok") is False
                    and "EPERM" in str(control_json.get("error", {}))
                )
                check(
                    "7a. a 16 KiB control reaches dsh and returns its storage EPERM",
                    control_ok,
                    f"status={control.status_code} ok={control_json.get('ok')}",
                )
            except (httpx.HTTPError, ValueError, AttributeError) as exc:
                check(
                    "7a. a 16 KiB control reaches dsh and returns its storage EPERM",
                    False,
                    f"request failed: {type(exc).__name__}",
                )

            # Supplemental transport proof: a buffered dsh RPC route reads the
            # whole body before parsing it, so a 100 MiB non-JSON body that
            # comes back as 400 proves Traefik forwarded all 100 MiB. The dsh
            # 300 MiB cap applies only to buffered routes; uploadFileBinary is
            # a streaming route. Elapsed time must scale with the body size,
            # which a proxy-side rejection before the body would not exhibit.
            try:
                small_payload = b"x" * (1024 * 1024)
                started = time.monotonic()
                small = client.post(
                    f"{MOUNT}api/settings/describe",
                    content=small_payload,
                    headers={"Content-Type": "application/json"},
                    timeout=120.0,
                )
                small_elapsed = time.monotonic() - started
                started = time.monotonic()
                large = client.post(
                    f"{MOUNT}api/settings/describe",
                    content=payload,
                    headers={"Content-Type": "application/json"},
                    timeout=300.0,
                )
                large_elapsed = time.monotonic() - started
                check(
                    "7b. a 100 MiB body is fully read by a buffered dsh route (supplemental)",
                    small.status_code == 400
                    and "not JSON" in small.text
                    and large.status_code == 400
                    and "not JSON" in large.text
                    and large_elapsed > max(0.5, small_elapsed * 2),
                    f"status={large.status_code} small_elapsed={small_elapsed:.2f}s "
                    f"large_elapsed={large_elapsed:.2f}s",
                )
            except httpx.HTTPError as exc:
                check(
                    "7b. a 100 MiB body is fully read by a buffered dsh route (supplemental)",
                    False,
                    f"request failed: {type(exc).__name__}",
                )

        # Streaming, not buffering: a buffered 200 delivers every frame in one
        # burst (ttff ~0, gaps ~0, span ~0), so time-to-first-frame, per-frame
        # spacing, and total span must all be asserted.
        started = time.monotonic()
        first_at: float | None = None
        frame_times: list[float] = []
        try:
            with client.stream("GET", "/sse/", timeout=30.0) as response:
                for line in response.iter_lines():
                    if not line:
                        continue
                    now = time.monotonic()
                    if first_at is None:
                        first_at = now
                    frame_times.append(now)
                    if len(frame_times) >= 5:
                        break
            ttff = (first_at - started) if first_at is not None else float("inf")
            gaps = [
                later - earlier
                for earlier, later in zip(frame_times, frame_times[1:])
            ]
            span = frame_times[-1] - frame_times[0] if len(frame_times) >= 2 else 0.0
            check(
                "8. /sse/ streams spaced frames (not one buffered burst)",
                len(frame_times) >= 5
                and ttff < 2.0
                and bool(gaps)
                and min(gaps) >= 0.5
                and max(gaps) < 2.5
                and span >= 3.5,
                f"frames={len(frame_times)} ttff={ttff:.2f}s "
                f"min_gap={min(gaps):.2f}s max_gap={max(gaps):.2f}s span={span:.2f}s"
                if gaps
                else f"frames={len(frame_times)} ttff={ttff:.2f}s no inter-frame gap",
            )
        except httpx.HTTPError as exc:
            check(
                "8. /sse/ streams spaced frames (not one buffered burst)",
                False,
                f"request failed: {type(exc).__name__}",
            )

        sse_unauth = httpx.get(f"{BASE}/sse/", follow_redirects=False, timeout=30.0)
        check(
            "9. /sse/ without the session cookie is rejected",
            sse_unauth.status_code == 401,
            f"status={sse_unauth.status_code}",
        )

        redirect = httpx.get(f"{BASE}/dsh/spike", follow_redirects=False, timeout=30.0)
        location = redirect.headers.get("location") or ""
        # Traefik 3.2.5 resolves the redirectRegex replacement against the
        # request URL and emits an absolute Location; its path is the contract.
        redirect_path = httpx.URL(location).path if location else ""
        check(
            "10. /dsh/spike (no slash) redirects to /dsh/spike/",
            redirect.status_code == 302 and redirect_path == "/dsh/spike/",
            f"status={redirect.status_code} location={location}",
        )

    failed = RESULTS.count(False)
    print(f"\n{len(RESULTS) - failed}/{len(RESULTS)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())