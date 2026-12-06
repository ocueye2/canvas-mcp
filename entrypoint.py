#!/usr/bin/env python3
"""Container entrypoint: fix ownership, then drop privileges and run the app.

Why this exists: v0.2.0 switched the image to a non-root `app` user, but the
mounted data volume (`./data` on the host, or a Dokploy volume) is owned by
root on the host — so `app` could not create `canvas.db` and gunicorn workers
died with `sqlite3.OperationalError: unable to open database file`
(plus a gunicorn control-server error, because the `app` user's home
`/home/app` did not exist either).

So the container still *starts* as root, this script chowns the data dir
(including any already-present files) and the home dir to `app`, then drops
to `app` and execs the real command (gunicorn). The server itself never
runs as root. If the container is already running as `app`, the chown is
skipped and we just exec.
"""
import os
import pwd
import sys


def _chown_tree(path, uid, gid):
    for root, dirs, files in os.walk(path):
        try:
            os.chown(root, uid, gid)
        except OSError:
            pass
        for name in dirs + files:
            try:
                os.chown(os.path.join(root, name), uid, gid)
            except (OSError, FileNotFoundError):
                pass


def main():
    if len(sys.argv) < 2:
        print("entrypoint: no command given", file=sys.stderr)
        return 2
    if os.getuid() == 0:
        try:
            pw = pwd.getpwnam("app")
        except KeyError:
            os.execvp(sys.argv[1], sys.argv[1:])
        uid, gid, home = pw.pw_uid, pw.pw_gid, pw.pw_dir
        data_dir = os.environ.get("CANVAS_DATA_DIR", "/app/data")
        os.makedirs(data_dir, exist_ok=True)
        os.makedirs(home, exist_ok=True)
        _chown_tree(data_dir, uid, gid)
        try:
            os.chown(home, uid, gid)
        except OSError:
            pass
        try:
            os.chmod(data_dir, 0o750)
            os.chmod(home, 0o750)
        except OSError:
            pass
        os.setgroups([])
        os.setgid(gid)
        os.setuid(uid)
        os.environ["HOME"] = home
    os.execvp(sys.argv[1], sys.argv[1:])


if __name__ == "__main__":
    sys.exit(main())
