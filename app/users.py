"""
v5.0 Emergency user commands on the server (when nobody can sign in, e.g. the super admin lost his phone and codes):

    docker compose exec web python -m app.users list
    docker compose exec web python -m app.users reset-2fa <email>        authenticator set up again at the next sign-in
    docker compose exec web python -m app.users reset-password <email>   prints a new temporary password
    docker compose exec web python -m app.users unlock <email>           clears a lock after wrong tries

Only someone with access to the server can run these. Each one is written to the sign-in log.
"""
import sys

from . import auth, db


def main(argv: list[str]) -> int:
    if not argv or argv[0] not in ("list", "reset-2fa", "reset-password", "unlock"):
        print(__doc__)
        return 1
    db.init_schema()
    auth.seed()
    if argv[0] == "list":
        for u in auth.users():
            print(f"{u['id']:>4}  {(u['email'] or '(' + (u['legacy_username'] or '') + ')'):<36} {u['role_name']:<14} "
                  f"{'on ' if u['active'] else 'off'}  2FA {'yes' if u['totp_secret'] else 'no '}  {u['full_name']}")
        return 0
    if len(argv) < 2:
        print("Which user? Give the email.")
        return 1
    u = auth.find_login(argv[1])
    if not u:
        print(f"No user with the email {argv[1]}")
        return 1
    if argv[0] == "reset-2fa":
        auth.reset_2fa(u["id"], by=None)
        print(f"2FA reset for {u['email'] or u['legacy_username']}. They set up the authenticator at the next sign-in.")
    elif argv[0] == "reset-password":
        pw = auth.reset_password(u["id"], by=None)
        print(f"Temporary password for {u['email'] or u['legacy_username']}: {pw}")
        print("They choose their own at the next sign-in.")
    else:
        with db.conn() as c:
            c.execute("UPDATE users SET failed_logins = 0, locked_until = NULL WHERE id = %s", (u["id"],))
        auth.log_event("unlocked", user_id=u["id"], detail="server command")
        print("Unlocked.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
