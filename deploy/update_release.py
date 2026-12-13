"""Install the public commit whose main and ci-verified refs agree."""

import os
import re
import shutil
import subprocess
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory


REMOTE = "https://github.com/precox/random-street-view.git"
MAIN = "refs/heads/main"
VERIFIED = "refs/heads/ci-verified"
RELEASES = Path("/opt/random-street-view/releases")
DROP_IN = Path("/etc/systemd/system/random-street-view.service.d/10-release.conf")
FILES = ("poster.py", "street_sources.py", "kartaview.py", "regions.json")


def git(*args, cwd="/tmp"):
    return subprocess.check_output(
        ["/usr/bin/git", *args],
        cwd=cwd,
        user="nobody",
        group="nogroup",
        extra_groups=[],
        env={
            "PATH": "/usr/bin:/bin",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_TERMINAL_PROMPT": "0",
        },
        timeout=30,
    )


def verified_sha():
    rows = git("ls-remote", "--refs", REMOTE, MAIN, VERIFIED).decode("ascii").splitlines()
    refs = {ref: sha for sha, ref in (row.split("\t") for row in rows)}
    sha = refs.get(MAIN, "")
    if re.fullmatch(r"[a-f0-9]{40}", sha) and refs.get(VERIFIED) == sha:
        return sha
    return None


def stage_release(sha, release):
    with TemporaryDirectory(prefix="random-street-view-git-") as workdir:
        shutil.chown(workdir, user="nobody", group="nogroup")
        git("init", "--quiet", "--bare", "--template=", cwd=workdir)
        git("fetch", "--quiet", "--depth=1", "--no-tags", REMOTE, MAIN, cwd=workdir)
        if git("rev-parse", "FETCH_HEAD", cwd=workdir).decode("ascii").strip() != sha:
            return False

        with TemporaryDirectory(prefix=".staging-", dir=RELEASES) as staging_path:
            staging = Path(staging_path)
            for name in FILES:
                entry = git("ls-tree", sha, "--", name, cwd=workdir).split()
                if len(entry) != 4 or entry[:2] != [b"100644", b"blob"]:
                    raise ValueError(f"Expected a regular file for {name}")
                content = git("cat-file", "blob", entry[2].decode("ascii"), cwd=workdir)
                if name.endswith(".py"):
                    compile(content, name, "exec")
                (staging / name).write_bytes(content)
            staging.chmod(0o755)
            staging.rename(release)
    return True


def write_drop_in(content):
    with NamedTemporaryFile(dir=DROP_IN.parent, delete=False) as pending:
        try:
            pending.write(content)
            pending.flush()
            os.fchmod(pending.fileno(), 0o644)
            os.replace(pending.name, DROP_IN)
        finally:
            Path(pending.name).unlink(missing_ok=True)


def reload_systemd():
    subprocess.run(["/usr/bin/systemctl", "daemon-reload"], check=True, timeout=30)


def activate(content, previous):
    DROP_IN.parent.mkdir(mode=0o755, exist_ok=True)
    write_drop_in(content)
    try:
        reload_systemd()
    except (OSError, subprocess.SubprocessError):
        if previous is None:
            DROP_IN.unlink()
        else:
            write_drop_in(previous)
        reload_systemd()
        raise


def deploy():
    sha = verified_sha()
    if sha is None:
        return
    release = RELEASES / sha
    content = (
        f"[Service]\nWorkingDirectory={release}\nExecStart=\n"
        f"ExecStart=/usr/bin/python3 -B {release}/poster.py tick\n"
    ).encode("ascii")
    previous = DROP_IN.read_bytes() if DROP_IN.exists() else None
    if previous == content:
        return

    RELEASES.mkdir(mode=0o755, exist_ok=True)
    if not release.exists() and not stage_release(sha, release):
        return
    if verified_sha() != sha:
        return
    activate(content, previous)
    print(f"Deployed verified commit {sha}", flush=True)


if __name__ == "__main__":
    deploy()
