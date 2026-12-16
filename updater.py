"""
Keeps this copy of the project up to date with GitHub, so each Mac updates itself.

The app calls check() now and then (it only downloads, never changes anything), and
apply() once nothing is being translated. apply() fast-forwards to the new version,
installs new packages if requirements.txt changed, and says what needs restarting.

It never touches a copy with local edits, or one on a branch other than main, so a
Mac used for developing this project is left alone.
"""
import os
import subprocess

HERE = os.path.dirname(os.path.abspath(__file__))
BRANCH = "main"

# Files whose change needs the whole app (not just the translator) restarted.
APP_FILES = ("app.py", "desktop_capture.py", "updater.py")


def _git(*args, timeout=60):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")  # never hang waiting for a password
    return subprocess.run(["git", *args], cwd=HERE, env=env, capture_output=True,
                          text=True, timeout=timeout)


def _out(*args):
    r = _git(*args)
    return r.stdout.strip() if r.returncode == 0 else None


def current_version() -> str:
    return _out("rev-parse", "--short", "HEAD") or "?"


def check():
    """Download what's new. Returns (status, files): status is "update" (files lists
    what changed), "current", or a short reason updates are skipped/failed."""
    if not os.path.isdir(os.path.join(HERE, ".git")):
        return "not installed with git", []
    if _out("rev-parse", "--abbrev-ref", "HEAD") != BRANCH:
        return f"not on {BRANCH} (developer copy)", []
    if _out("status", "--porcelain", "--untracked-files=no"):
        return "has local changes (developer copy)", []
    try:
        r = _git("fetch", "--quiet", "origin", BRANCH, timeout=90)
    except subprocess.TimeoutExpired:
        return "couldn't reach GitHub", []
    if r.returncode != 0:
        err = (r.stderr or "").lower()
        if "authentication" in err or "could not read username" in err or "permission" in err:
            return "GitHub sign-in needed (run git pull once in Terminal)", []
        return "couldn't reach GitHub", []
    remote = f"origin/{BRANCH}"
    if _out("rev-parse", "HEAD") == _out("rev-parse", remote):
        return "current", []
    if _git("merge-base", "--is-ancestor", "HEAD", remote).returncode != 0:
        return "has local commits (developer copy)", []
    files = (_out("diff", "--name-only", "HEAD", remote) or "").splitlines()
    return "update", files


def apply(files, log=print):
    """Move to the downloaded version. Returns "rebuild", "app", "server" or "none"
    (what needs restarting), or raises RuntimeError."""
    r = _git("merge", "--ff-only", f"origin/{BRANCH}")
    if r.returncode != 0:
        raise RuntimeError(f"git merge failed: {r.stderr.strip()}")
    log(f"Updated to {current_version()}: {', '.join(files)}")
    if "requirements.txt" in files:
        pip = os.path.join(HERE, ".venv", "bin", "pip")
        r = subprocess.run([pip, "install", "-q", "-r", "requirements.txt"], cwd=HERE,
                           capture_output=True, text=True, timeout=1800)
        if r.returncode != 0:
            log(f"pip install failed: {r.stderr[-500:]}")
    if "build_app.sh" in files:
        return "rebuild"
    if any(f in APP_FILES for f in files):
        return "app"
    if any(f.endswith(".py") or f == "requirements.txt" for f in files):
        return "server"
    return "none"  # e.g. README or extension only (the extension reloads itself)
