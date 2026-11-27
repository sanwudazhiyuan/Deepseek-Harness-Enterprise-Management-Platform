"""M2 end-to-end acceptance smoke against a running DSH Platform stack.

Exercises the full M2 flow: admin login (including the forced password
change), group/user/model/project provisioning, portal visibility, instance
open and status polling, dsh UI routing without leaked auth cookies,
idempotent second open, and admin stop.

Environment:
  SMOKE_BASE           public entry point (default http://localhost:8080)
  DSHP_ADMIN_USERNAME  bootstrap admin username (default "admin")
  DSHP_ADMIN_PASSWORD  bootstrap admin password (required)

Every step prints a PASS/FAIL line; the first failure exits with code 1.
"""

from __future__ import annotations

import os
import time

import httpx

ADMIN_NEW_PASSWORD = "AdminNewPassword123!"
USER_PASSWORD = "SmokePassword123!"
USER_NEW_PASSWORD = "SmokeNewPassword123!"
POLL_TIMEOUT_SECONDS = 120.0
POLL_INTERVAL_SECONDS = 2.0


def check(name: str, ok: bool, detail: str = "") -> None:
    """Print one PASS/FAIL evidence line and abort on the first failure."""
    print(f"{'PASS' if ok else 'FAIL'} {name} {detail}".rstrip())
    if not ok:
        raise SystemExit(1)


def main() -> int:
    base = os.environ.get("SMOKE_BASE", "http://localhost:8080").rstrip("/")
    admin_username = os.environ.get("DSHP_ADMIN_USERNAME", "admin")
    admin_password = os.environ.get("DSHP_ADMIN_PASSWORD", "")
    if not admin_password:
        print("FAIL environment DSHP_ADMIN_PASSWORD is required")
        return 1

    stamp = int(time.time())
    with httpx.Client(base_url=base, timeout=30.0) as admin:
        login = admin.post(
            "/api/auth/login",
            json={"username": admin_username, "password": admin_password},
        )
        check("admin login", login.status_code == 200, f"status={login.status_code}")
        # ``Cookies.get`` is typed optional even with a default; narrow it so
        # the header mapping stays ``dict[str, str]`` for httpx's strict types.
        csrf = admin.cookies.get("dshp_csrf") or ""
        check("admin csrf cookie", bool(csrf))
        headers = {"X-CSRF-Token": csrf}

        # The bootstrap admin defaults to must_change_password=True and the
        # auth dependency 403s every non-auth route until it is rotated.
        # change-password keeps this session and the dshp_csrf cookie, so the
        # same headers stay valid for the rest of the admin flow.
        if login.json().get("must_change_password"):
            rotated = admin.post(
                "/api/auth/change-password",
                json={"current_password": admin_password, "new_password": ADMIN_NEW_PASSWORD},
                headers=headers,
            )
            check(
                "admin forced password change",
                rotated.status_code == 204,
                f"status={rotated.status_code}",
            )
        else:
            check("admin forced password change", True, "not required")

        group = admin.post(
            "/api/admin/groups",
            json={"name": f"smoke-{stamp}", "max_active_turns": 3},
            headers=headers,
        )
        check("group created", group.status_code == 201, f"status={group.status_code}")
        group_id = group.json()["id"]

        user = admin.post(
            "/api/admin/users",
            json={"username": f"smoke-{stamp}", "password": USER_PASSWORD, "role": "user"},
            headers=headers,
        )
        check("user created", user.status_code == 201, f"status={user.status_code}")
        user_id = user.json()["id"]
        username = user.json()["username"]

        members = admin.put(
            f"/api/admin/groups/{group_id}/members",
            json={"user_ids": [user_id]},
            headers=headers,
        )
        check("group member added", members.status_code == 200, f"status={members.status_code}")

        model = admin.post(
            "/api/admin/models",
            json={
                "key": f"smoke-model-{stamp}",
                "display_name": "Smoke Model",
                "protocol": "anthropic-messages",
                "upstream_base_url": "http://127.0.0.1:9",
                "upstream_api_key": "sk-smoke",
                "upstream_model_id": "smoke",
                "context_window": 32000,
                "max_output_tokens": 1024,
            },
            headers=headers,
        )
        check("model created", model.status_code == 201, f"status={model.status_code}")
        model_id = model.json()["id"]

        project = admin.post(
            "/api/admin/projects",
            json={
                "key": f"smoke-{stamp}",
                "name": "Smoke Project",
                "token_quota_monthly": 1000000,
            },
            headers=headers,
        )
        check("project created", project.status_code == 201, f"status={project.status_code}")
        project_id = project.json()["id"]

        assigned_groups = admin.put(
            f"/api/admin/projects/{project_id}/groups",
            json={"groups": [{"group_id": group_id, "weight": 1}]},
            headers=headers,
        )
        check(
            "project group assigned",
            assigned_groups.status_code == 200,
            f"status={assigned_groups.status_code}",
        )

        assigned_models = admin.put(
            f"/api/admin/projects/{project_id}/models",
            json={"models": [{"model_route_id": model_id, "enabled": True}]},
            headers=headers,
        )
        check(
            "project model enabled",
            assigned_models.status_code == 200,
            f"status={assigned_models.status_code}",
        )

        with httpx.Client(base_url=base, timeout=30.0) as user_client:
            user_login = user_client.post(
                "/api/auth/login", json={"username": username, "password": USER_PASSWORD}
            )
            check("user login", user_login.status_code == 200, f"status={user_login.status_code}")
            # Admin-created users always have must_change_password=True;
            # rotate before any portal call or the auth dependency answers
            # 403 password_change_required. The CSRF cookie is unchanged.
            user_headers = {"X-CSRF-Token": user_client.cookies["dshp_csrf"]}
            user_rotated = user_client.post(
                "/api/auth/change-password",
                json={"current_password": USER_PASSWORD, "new_password": USER_NEW_PASSWORD},
                headers=user_headers,
            )
            check(
                "user forced password change",
                user_rotated.status_code == 204,
                f"status={user_rotated.status_code}",
            )

            projects = user_client.get("/api/portal/projects", headers=user_headers)
            check("portal projects", projects.status_code == 200, f"status={projects.status_code}")
            items = projects.json()["items"]
            check("portal shows only authorized project", len(items) == 1, f"items={len(items)}")

            opened = user_client.post(
                f"/api/portal/projects/{project_id}/open", headers=user_headers
            )
            check(
                "open accepted",
                opened.status_code in (200, 202),
                f"status={opened.status_code} body={opened.text[:200]}",
            )
            public_id = opened.json()["public_id"]

            state = "unknown"
            deadline = time.monotonic() + POLL_TIMEOUT_SECONDS
            while time.monotonic() < deadline:
                status = user_client.get(
                    f"/api/portal/instances/{public_id}/status", headers=user_headers
                )
                check("status readable", status.status_code == 200, f"status={status.status_code}")
                state = status.json()["instance"]["state"]
                if state == "running":
                    break
                if state == "error":
                    check(
                        "instance reaches running",
                        False,
                        f"state=error body={status.text[:200]}",
                    )
                time.sleep(POLL_INTERVAL_SECONDS)
            check("instance reaches running", state == "running", f"state={state}")

            ui = user_client.get(f"/dsh/{public_id}/")
            check("dsh ui served", ui.status_code == 200, f"status={ui.status_code}")
            set_cookies = ui.headers.get_list("set-cookie")
            check(
                "browser never receives dsh-auth cookies",
                not any("dsh-auth-" in value for value in set_cookies),
                f"set-cookie={set_cookies}",
            )

            again = user_client.post(
                f"/api/portal/projects/{project_id}/open", headers=user_headers
            )
            check("second open idempotent", again.status_code == 200, f"status={again.status_code}")

        # Stop takes the internal primary-key id, not the public id; resolve
        # it from the admin instance list instead of probing a guaranteed 404.
        listed = admin.get("/api/admin/instances", headers=headers)
        check("admin instances listed", listed.status_code == 200, f"status={listed.status_code}")
        matches = [item for item in listed.json()["items"] if item["public_id"] == public_id]
        check("instance found in admin list", len(matches) == 1, f"matches={len(matches)}")
        stopped = admin.post(f"/api/admin/instances/{matches[0]['id']}/stop", headers=headers)
        check("admin stop accepted", stopped.status_code == 202, f"status={stopped.status_code}")

    print("M2 smoke passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
