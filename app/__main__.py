"""Command line: `python -m app reset-password` (in the Docker image: `model-hub reset-password`).

reset-password (AoN Sign-In Spec S-SETUP-7) clears the administrator's password, ends all of its sessions and takes its
second sign-in step away. It does not print a setup code: the code lives only in the running server, which notices the
reset within a minute (its health check reads the state from the database) and prints a new code to its own log.
"""
import sys

USAGE = "usage: model-hub reset-password"


def reset_password() -> int:
    from sqlmodel import Session

    from app.auth import reset_admin_password
    from app.db import engine, init_db

    init_db()
    with Session(engine) as session:
        done = reset_admin_password(session)
    if not done["username"]:
        print("There is no administrator account yet. Start Model Hub: it prints a setup code to its log.")
        return 0
    print(f"The password of the administrator {done['username']} is cleared and {done['sessions_ended']} session(s) ended.")
    if done["second_step_removed"]:
        print("Its two-step sign-in was removed too; set it up again after signing in.")
    if done.get("sso_link_removed"):
        print("Its single sign-on link was removed too; link it again from Settings after signing in.")
    print("The server log (Unraid: Docker > ModelHub > Logs, or `docker logs ModelHub`) shows a new setup code within a minute.")
    print("Open Model Hub from your home network and enter that code to set a new password.")
    return 0


def main(argv: list) -> int:
    if argv[:1] == ["reset-password"] and len(argv) == 1:
        return reset_password()
    print(USAGE, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
