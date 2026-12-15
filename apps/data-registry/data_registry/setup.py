"""Select a Registry authentication profile and optionally register an endpoint."""

import argparse
import re
import sys
import uuid
from getpass import getpass

import httpx

from .server_directory import ServerRegistration, endpoint_origin


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("icy-seas", "manual"))
    parser.add_argument(
        "--directory", help="Admin-accessible HTTPS origin of the Courier directory"
    )
    parser.add_argument("--server-id", help="Stable directory identifier, such as plankline-7")
    parser.add_argument("--name", help="Display name shown in Courier Desktop")
    parser.add_argument("--url", help="Client-accessible HTTPS origin of this Registry")
    parser.add_argument(
        "--user",
        action="append",
        default=[],
        type=uuid.UUID,
        help="Directory account UUID to grant. Repeat for each user.",
    )
    args = parser.parse_args()
    mode = args.mode
    if mode is None and sys.stdin.isatty():
        print(
            "Choose server authentication [1] Icy Seas (default) [2] Manual invitations: ",
            file=sys.stderr,
            end="",
            flush=True,
        )
        choice = input().strip()
        if choice not in {"", "1", "2"}:
            parser.error("Select 1 or 2")
        mode = "manual" if choice == "2" else "icy-seas"
    mode = mode or "icy-seas"

    if any((args.directory, args.server_id, args.name, args.url, args.user)):
        if mode != "icy-seas" or not all((args.directory, args.server_id, args.name, args.url)):
            parser.error(
                "Registration requires Icy Seas mode, --directory, --server-id, --name and --url"
            )
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", args.server_id):
            parser.error("Use a lowercase server ID with letters, numbers, and hyphens")
        try:
            directory = endpoint_origin(args.directory)
            registration = ServerRegistration(name=args.name, url=args.url, user_ids=args.user)
        except ValueError:
            parser.error("Supply valid HTTPS origins and a display name")
        admin_key = getpass("Directory admin key: ")
        totp_code = getpass("Directory authenticator code: ").strip()
        if not admin_key or not re.fullmatch(r"[0-9]{6}", totp_code):
            parser.error("Supply the admin key and six-digit authenticator code")
        try:
            with httpx.Client(timeout=10, follow_redirects=False, trust_env=False) as client:
                login = client.post(
                    f"{directory}/api/v1/admin/authentication/session",
                    json={"admin_key": admin_key, "totp_code": totp_code},
                )
                if login.status_code != 200:
                    parser.exit(1, f"Directory admin sign-in returned HTTP {login.status_code}\n")
                response = client.put(
                    f"{directory}/api/v1/admin/sso/servers/{args.server_id}",
                    headers={"Authorization": f"Bearer {login.json()['access_token']}"},
                    json=registration.model_dump(mode="json"),
                )
        except httpx.RequestError as error:
            parser.exit(1, f"Could not reach the directory ({type(error).__name__})\n")
        except (ValueError, KeyError, TypeError):
            parser.exit(1, "Directory returned an invalid admin session\n")
        if response.status_code != 200:
            parser.exit(1, f"Directory registration returned HTTP {response.status_code}\n")
        print(f"Registered {args.server_id} for {len(set(args.user))} account(s)", file=sys.stderr)

    print(f"REGISTRY_SSO_ENABLED={'true' if mode == 'icy-seas' else 'false'}")


if __name__ == "__main__":
    main()
