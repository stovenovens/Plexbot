#!/usr/bin/env python3
"""
Daily apt and Docker Compose updates for a home server or Raspberry Pi.

A systemd timer starts this hourly and shortly after boot. It does the work at most
once a day, so it suits both an always-on Pi and a server that is off overnight.

Each run leaves a report in /var/lib/auto-update/report.json, which Plexbot reads for
/updates and its Telegram messages. Any user can read it, so it never holds secrets.

Plexbot's "Update now" button leaves an empty file in /var/lib/auto-update/requests.
auto-update.path notices it and starts this, and request.json says how it went.

  auto-update           what the timer runs: update if today's hasn't been done
  auto-update --now     update now, even if today's is done (still waits for streams)
  auto-update --check   show what is covered, change nothing
"""
import argparse
import fcntl
import json
import os
import pwd
import re
import signal
import socket
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

CONFIG_FILE = Path(os.getenv("AUTO_UPDATE_CONFIG", "/etc/auto-update.conf"))
STATE_DIR = Path(os.getenv("AUTO_UPDATE_STATE", "/var/lib/auto-update"))
REQUEST_DIR = STATE_DIR / "requests"
DONE_FILE = STATE_DIR / "last-success"
REBOOT_FLAG = Path("/var/run/reboot-required")
MODULES_DIR = Path("/lib/modules")

DEFAULTS = {
    "EARLIEST_HOUR": "4",
    "TAUTULLI_URL": "",
    "TAUTULLI_API_KEY": "",
    "AUTO_REBOOT": "no",
}

APT = [
    "apt-get", "-y",
    "-o", "DPkg::Lock::Timeout=600",
    "-o", "APT::Update::Error-Mode=any",
    # Keep config files that were edited by hand instead of stopping to ask
    "-o", "Dpkg::Options::=--force-confdef",
    "-o", "Dpkg::Options::=--force-confold",
]

# Seconds to wait before trying a refused image download again. ghcr.io turns
# downloads away for a moment when too many arrive at once.
PULL_RETRY_WAITS = (30, 90)

stopping = False


class Stopped(Exception):
    """The machine is shutting down"""


def log(message):
    print(message, flush=True)


def on_sigterm(signum, frame):
    # Don't interrupt the running step: cutting dpkg off midway can break the system.
    # The unit's KillMode=mixed keeps the signal away from child processes.
    global stopping
    stopping = True


def run(cmd, env=None):
    """Run one step, showing its output. Returns True on success."""
    if stopping:
        raise Stopped
    log("$ " + " ".join(cmd))
    return subprocess.run(cmd, env=env, stdin=subprocess.DEVNULL).returncode == 0


def pause(seconds):
    """Sleep, but stop early if the machine starts shutting down"""
    end = time.monotonic() + seconds
    while not stopping and time.monotonic() < end:
        time.sleep(1)
    if stopping:
        raise Stopped


def capture(cmd, env=None):
    return subprocess.run(
        cmd, env=env, stdin=subprocess.DEVNULL, check=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
    ).stdout


def load_config():
    config = dict(DEFAULTS)
    if CONFIG_FILE.exists():
        for line in CONFIG_FILE.read_text().splitlines():
            key, sep, value = line.strip().partition("=")
            if sep and key in config:
                config[key] = value.strip().strip("\"'")
    return config


# --- Streams ---

def active_streams(config):
    """Number of Plex streams, or None if Tautulli isn't configured. Raises if unreadable."""
    if not config["TAUTULLI_URL"] or not config["TAUTULLI_API_KEY"]:
        return None
    query = urllib.parse.urlencode({"apikey": config["TAUTULLI_API_KEY"], "cmd": "get_activity"})
    url = config["TAUTULLI_URL"].rstrip("/") + "/api/v2?" + query
    with urllib.request.urlopen(url, timeout=15) as response:
        body = json.load(response)["response"]
    if body.get("result") != "success":
        raise ValueError(body.get("message") or "Tautulli refused the request")
    return int(body["data"]["stream_count"])


# --- Report ---

def new_report():
    return {"host": socket.gethostname(), "time": datetime.now().astimezone().isoformat(),
            "packages": 0, "updated": [], "skipped": [], "problems": [], "reboot_needed": False}


def save_json(name, data):
    tmp = STATE_DIR / (name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    os.chmod(str(tmp), 0o644)
    os.replace(str(tmp), str(STATE_DIR / name))


def save_report(report):
    save_json("report.json", report)


def refresh_reboot_flag():
    """A restart since the last run clears its "reboot needed", so keep that part current"""
    try:
        report = json.loads((STATE_DIR / "report.json").read_text())
        needed = reboot_needed()
        if report["reboot_needed"] != needed:
            report["reboot_needed"] = needed
            save_report(report)
    except (OSError, ValueError, KeyError):
        pass


def fail(report, problem):
    log("FAILED " + problem)
    report["problems"].append(problem)


# --- Requests from Plexbot ---

def waiting_requests():
    """Request files, named after the ID Plexbot gave them. Their contents are never read."""
    try:
        return sorted(REQUEST_DIR.iterdir())
    except OSError:
        return []


def take_requests():
    ids = []
    for path in waiting_requests():
        try:
            path.unlink()
            ids.append(path.name)
        except OSError as e:
            log("Can't remove the request {}: {}".format(path, e))
    return ids


def retry_today():
    """Forget that today's update was done, so the timer has another go"""
    try:
        DONE_FILE.unlink()
    except FileNotFoundError:
        pass


# --- apt ---

def update_apt(report):
    env = dict(os.environ, DEBIAN_FRONTEND="noninteractive", NEEDRESTART_MODE="a")
    # Finish anything a power cut left half-installed
    if not run(["dpkg", "--force-confdef", "--force-confold", "--configure", "-a"], env):
        fail(report, "apt: couldn't finish an earlier install")
    if not run(APT + ["update"], env):
        fail(report, "apt: couldn't refresh the package lists")
    # --with-new-pkgs is what lets kernel updates through; nothing is ever removed
    upgrade = APT + ["--with-new-pkgs", "upgrade"]
    try:
        planned = len(re.findall(r"^Inst ", capture(upgrade + ["--simulate"], env), re.M))
    except subprocess.CalledProcessError:
        planned = 0  # the real run below reports what is wrong
    if run(upgrade, env):
        report["packages"] = planned
    else:
        fail(report, "apt: couldn't install the upgrades")


# --- Docker ---

def running_containers():
    ids = capture(["docker", "ps", "-q"]).split()
    return json.loads(capture(["docker", "inspect"] + ids)) if ids else []


def group_projects(containers):
    """Split running containers into Compose projects and everything else"""
    projects, others = {}, []
    for container in containers:
        labels = container["Config"].get("Labels") or {}
        name = labels.get("com.docker.compose.project")
        if not name:
            others.append(container["Name"].lstrip("/"))
        elif labels.get("com.docker.compose.oneoff") != "True":
            projects.setdefault(name, []).append(container)
    return projects, sorted(others)


class Project:
    """A running Compose project, described by the labels Compose put on its containers"""

    def __init__(self, name, containers):
        self.name = name
        self.containers = containers
        labels = containers[0]["Config"]["Labels"]
        prefix = "com.docker.compose.project."
        self.directory = labels.get(prefix + "working_dir", "")
        self.files = [f for f in labels.get(prefix + "config_files", "").split(",") if f]
        self.env_files = [f for f in labels.get(prefix + "environment_file", "").split(",") if f]
        # Only what is running now, so a service stopped on purpose stays stopped
        self.services = sorted({
            c["Config"]["Labels"]["com.docker.compose.service"] for c in containers
        })

    def command(self, *args):
        cmd = ["docker", "compose", "-p", self.name, "--project-directory", self.directory]
        for path in self.files:
            cmd += ["-f", path]
        for path in self.env_files:
            cmd += ["--env-file", path]
        return cmd + list(args)

    def environment(self):
        """Compose files may use ~ or $HOME, which must mean their owner's home, not root's"""
        env = dict(os.environ)
        try:
            owner = pwd.getpwuid(os.stat(self.files[0]).st_uid)
            env.update(HOME=owner.pw_dir, USER=owner.pw_name)
        except (KeyError, OSError):
            pass
        return env

    def problem(self):
        """Why this project can't be updated safely, or None"""
        missing = [f for f in self.files + self.env_files if not os.path.isfile(f)]
        if missing or not self.files:
            return "its compose file isn't on this machine ({}); Portainer stacks look like this".format(
                ", ".join(missing) or "none recorded")
        try:
            resolved = json.loads(capture(self.command("config", "--format", "json", *self.services), self.environment()))
        except subprocess.CalledProcessError as e:
            # Only in the log: Compose can quote values from .env in its errors
            log(e.stderr.strip())
            return "its compose file can't be read"
        # If a folder now resolves elsewhere, recreating the container would start it
        # with an empty config, so leave it for a person to look at.
        services = resolved.get("services", {})
        for container in self.containers:
            service = container["Config"]["Labels"]["com.docker.compose.service"]
            mounted = {
                m["Destination"]: os.path.realpath(m["Source"])
                for m in container.get("Mounts", []) if m["Type"] == "bind"
            }
            wanted = {
                v["target"].rstrip("/") or "/": os.path.realpath(v["source"])
                for v in services.get(service, {}).get("volumes") or [] if v["type"] == "bind"
            }
            for target in sorted(wanted):
                if mounted.get(target) != wanted.get(target):
                    return ("'{}' has {} from {} but its compose file now says {}; "
                            "run 'docker compose up -d' there yourself if that's intended").format(
                                service, target, mounted.get(target), wanted.get(target))
        return None

    def update(self):
        env = self.environment()
        # Locally built images have nothing to pull
        pull = self.command("pull", "--quiet", "--ignore-buildable", *self.services)
        pulled = run(pull, env)
        for wait in PULL_RETRY_WAITS:
            if pulled:
                break
            log("Download failed, trying again in {} seconds".format(wait))
            pause(wait)
            pulled = run(pull, env)
        return pulled and run(self.command("up", "-d", *self.services), env)


def update_docker(report):
    before = running_containers()
    projects, others = group_projects(before)
    for name, containers in sorted(projects.items()):
        project = Project(name, containers)
        problem = project.problem()
        if problem:
            log("SKIPPED {}: {}".format(name, problem))
            report["skipped"].append("{}: {}".format(name, problem))
        elif not project.update():
            fail(report, "docker: couldn't update '{}'".format(name))
    if others:
        log("SKIPPED (not started by Docker Compose): " + ", ".join(others))
        report["skipped"] += [name + ": not started by Docker Compose" for name in others]

    old_ids = {c["Id"] for c in before}
    after = running_containers()
    changed = sorted(c["Name"].lstrip("/") for c in after if c["Id"] not in old_ids)
    report["updated"] = changed
    log("Containers updated: " + (", ".join(changed) or "none, all were current"))
    missing = {c["Name"] for c in before} - {c["Name"] for c in after}
    if missing:
        fail(report, "docker: no longer running: " + ", ".join(sorted(n.lstrip("/") for n in missing)))
    # Untagged leftovers only; otherwise replaced images fill the disk
    if changed and not run(["docker", "image", "prune", "-f"]):
        fail(report, "docker: couldn't remove old images")


def docker_installed():
    return any(os.access(os.path.join(p, "docker"), os.X_OK)
               for p in os.environ.get("PATH", "").split(os.pathsep))


# --- Reboot ---

def split_kernel(release):
    """'6.8.0-45-generic' -> ((6, 8, 0, 45), '-generic'), so versions compare within a flavour"""
    match = re.match(r"(\d+(?:\.\d+)*(?:-\d+)?)(.*)", release)
    if not match:
        return (), release
    return tuple(int(n) for n in re.findall(r"\d+", match.group(1))), match.group(2)


def reboot_needed():
    if REBOOT_FLAG.exists():
        return True
    # Raspberry Pi OS doesn't set that flag, so look for a newer kernel of the same kind
    version, flavour = split_kernel(os.uname().release)
    if not MODULES_DIR.is_dir():
        return False
    installed = [split_kernel(p.name) for p in MODULES_DIR.iterdir()]
    return any(f == flavour and v > version for v, f in installed)


# --- Main ---

def check(config):
    try:
        streams = active_streams(config)
        log("Streams: " + ("not checked, Tautulli isn't set up" if streams is None else str(streams)))
    except Exception as e:
        log("Streams: can't read Tautulli ({}), so updates would wait".format(describe(e)))
    if not docker_installed():
        log("Docker: not installed")
    else:
        projects, others = group_projects(running_containers())
        for name, containers in sorted(projects.items()):
            project = Project(name, containers)
            problem = project.problem()
            log("{} {} ({}){}".format("SKIP  " if problem else "UPDATE", name,
                                      ", ".join(project.services), ": " + problem if problem else ""))
        for name in others:
            log("SKIP   {}: not started by Docker Compose".format(name))
    log("Reboot needed: " + ("yes" if reboot_needed() else "no"))
    return 0


def describe(error):
    # The request URL holds the API key, so never log more than the reason
    return str(getattr(error, "reason", None) or error)


def update(config, force):
    """Returns "done", "problems", "streams" (someone is watching) or "not due\""""
    now = datetime.now()
    today = now.strftime("%Y-%m-%d")
    if not force:
        if now.hour < int(config["EARLIEST_HOUR"]):
            return "not due"
        if DONE_FILE.exists() and DONE_FILE.read_text().strip() == today:
            refresh_reboot_flag()
            return "not due"

    report = new_report()

    try:
        streams = active_streams(config)
    except Exception as e:
        log("Can't read Tautulli ({}), so waiting in case someone is watching".format(describe(e)))
        report["problems"].append("waiting: can't read Tautulli to see if anyone is watching")
        save_report(report)
        retry_today()
        return "problems"
    if streams:
        log("{} active stream(s), waiting for the next try".format(streams))
        return "streams"

    update_apt(report)
    if docker_installed():
        try:
            update_docker(report)
        except subprocess.CalledProcessError as e:
            log(e.stderr.strip())
            fail(report, "docker: isn't responding")
    if stopping:
        raise Stopped
    report["time"] = datetime.now().astimezone().isoformat()
    needs_reboot = reboot_needed()
    will_reboot = needs_reboot and not report["problems"] and config["AUTO_REBOOT"].lower() == "yes"
    report["reboot_needed"] = needs_reboot and not will_reboot
    save_report(report)
    if report["problems"]:
        log("Finished with problems, will try again next hour")
        retry_today()
        return "problems"

    DONE_FILE.write_text(today + "\n")
    log("All updates done")
    if will_reboot:
        log("Rebooting to finish the updates")
        run(["systemctl", "--no-block", "reboot"])
    elif needs_reboot:
        log("A reboot is needed to finish the updates")
    return "done"


def locked_update(config, force, lock):
    """Update once no other run is going, and answer any requests from Plexbot"""
    while True:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except OSError:
            if not waiting_requests():
                log("Another update is already running")
                return 0
            # A request must be taken by someone, or systemd would start this again and again
            pause(5)

    requests = take_requests()
    if requests:
        log("Plexbot asked for this update")
    result = "failed"
    try:
        result = update(config, force or bool(requests))
    except Stopped:
        result = "stopped"
        retry_today()
        raise
    finally:
        if requests:
            save_json("request.json", {"ids": requests, "result": result})
    return 1 if result == "problems" else 0


def main():
    parser = argparse.ArgumentParser(description="Daily apt and Docker Compose updates")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--now", action="store_true", help="update even if today's is done")
    mode.add_argument("--check", action="store_true", help="show what is covered, change nothing")
    args = parser.parse_args()

    if os.geteuid() != 0:
        sys.exit("Run this with sudo")
    config = load_config()
    if args.check:
        return check(config)

    signal.signal(signal.SIGTERM, on_sigterm)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with open(str(STATE_DIR / "lock"), "w") as lock:
        try:
            return locked_update(config, args.now, lock)
        except Stopped:
            log("Shutting down, will finish at the next start")
            return 0


if __name__ == "__main__":
    sys.exit(main())
