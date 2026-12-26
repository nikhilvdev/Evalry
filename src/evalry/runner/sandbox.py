"""Docker sandbox for untrusted code (plan §7, §9). Model-generated code never runs outside this module."""

import hashlib
import json
import os
import re
import subprocess
import threading
import time
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import IO, NamedTuple

from evalry.log import get_logger
from evalry.runner import k8s
from evalry.runner.images import PYTHON_IMAGE

_MAX_OUTPUT = 10_000
BOOT_MARKER = (
    b"EVALRY-BOOT\n"  # the first bytes each rpc driver writes to stderr (see _driver_s.py and _driver_t.py)
)
DOCKER_FAILURE = 125  # exit codes 125 to 127 are Docker's own (it could not run the container); the drivers use 1, 3, 4 and 5
STARTUP_TIMEOUT_S = 60  # how long Docker may take to get both containers running; it is not part of the solution's time budget
SLOW_START_S = 5  # a start slower than this is logged, because under load it is what used to eat a solution's whole budget
SEED = 0  # fixed PYTHONHASHSEED so set/dict ordering cannot flip a score; recorded on every sample

# Runs inside the container. The solution is imported in a child process first; the hidden tests are sent over a pipe only
# after the import finished, and never written to disk. Module-level solution code therefore cannot read them from the
# workspace or stdin. shortcut: code that survives import (threads, frame inspection) can still reach the tests in-process;
# closing that needs an out-of-process test driver (phase 4 isolation work).
_BOOT = """
import json, os, subprocess, sys
p = json.load(sys.stdin)
open('/work/solution.py', 'w').write(p['code'])
r, w = os.pipe()
child = subprocess.Popen([sys.executable, '-c', CHILD, str(w)], cwd='/work', stdin=subprocess.PIPE, pass_fds=[w])
os.close(w)
if os.read(r, 5) != b'READY':
    sys.exit(child.wait() or 1)
child.stdin.write(p['tests'].encode())
child.stdin.close()
sys.exit(child.wait())
"""
_CHILD = """
import os, sys
sys.path.insert(0, '/work')
import solution
os.write(int(sys.argv[1]), b'READY')
os.close(int(sys.argv[1]))
ns = dict(vars(solution))
exec(compile(sys.stdin.read(), 'tests', 'exec'), ns)
"""

__all__ = ["PYTHON_IMAGE"]  # re-exported from evalry.runner.images: callers and tests import it from here

log = get_logger("runner")


class SandboxFailure(RuntimeError):
    """The sandbox could not run the job (Docker failed, or the containers did not start in time). It says nothing about the
    solution, so it must never be scored: callers raise it and the job is retried, instead of recording a 0."""


class SandboxResult(NamedTuple):
    exit_code: int
    stdout: str
    stderr: str
    timed_out: bool


RUNNER_LABEL = "evalry.runner"
# Docker's default seccomp profile (moby/profiles, fetched 2026-11-13) with the syscalls a no-network grading sandbox never needs
# removed: ptrace, process_vm_readv, process_vm_writev (reading another process's memory) and name_to_handle_at, and socket()
# limited to the UNIX, INET and INET6 families (no netlink, packet or vsock sockets). Everything else is Docker's default.
SECCOMP_PROFILE = Path(__file__).parent / "seccomp.json"
_NAME = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._-]*$"
)  # starts with a letter or digit, so it can never look like a docker option


def hardening_flags(env: Mapping[str, str] | None = None) -> list[str]:
    """Limits every sandbox container gets, plus the optional stronger isolation an operator chooses (security review F1, F2, F7).

    Always: open files capped, core dumps off, single file size capped. Optional, from the environment, failing closed (a
    setting that cannot be honoured is an error, never a silent fallback to weaker isolation):
    ``EVALRY_DOCKER_RUNTIME`` (for example ``runsc`` for gVisor), ``EVALRY_SECCOMP_PROFILE`` (a profile file; ``default`` uses
    Docker's own profile instead of the stricter one shipped here, which is on by default) and ``EVALRY_APPARMOR_PROFILE``
    (name of a loaded profile).
    """
    env = os.environ if env is None else env
    flags = ["--ulimit", "nofile=1024:1024", "--ulimit", "core=0", "--ulimit", "fsize=268435456"]
    if runtime := env.get("EVALRY_DOCKER_RUNTIME"):
        if not _NAME.fullmatch(runtime):
            raise ValueError("EVALRY_DOCKER_RUNTIME must be a runtime name such as runsc.")
        flags += ["--runtime", runtime]
    profile = env.get("EVALRY_SECCOMP_PROFILE") or str(SECCOMP_PROFILE)
    if profile != "default":  # "default" opts back into Docker's own profile
        if not Path(profile).is_file():
            raise ValueError(
                f"EVALRY_SECCOMP_PROFILE {profile!r} is not a file. Fix the path rather than run without it."
            )
        flags += ["--security-opt", f"seccomp={profile}"]
    if apparmor := env.get("EVALRY_APPARMOR_PROFILE"):
        if not _NAME.fullmatch(apparmor):
            raise ValueError("EVALRY_APPARMOR_PROFILE must be the name of a loaded AppArmor profile.")
        flags += ["--security-opt", f"apparmor={apparmor}"]
    return flags


_slots = threading.Condition()
_in_use = 0


def host_load() -> float | None:
    """One-minute load average of the host, for grading records: a score that flips between runs is often a run that was slow
    because the node was busy. None where the platform has no load average."""
    try:
        return round(os.getloadavg()[0], 2)
    except (OSError, AttributeError):
        return None


def max_containers(env: Mapping[str, str] | None = None) -> int:
    env = os.environ if env is None else env
    raw = env.get("EVALRY_MAX_CONTAINERS", "16")
    if not raw.isdigit() or int(raw) < 2:
        raise ValueError(
            "EVALRY_MAX_CONTAINERS must be a number of at least 2 (a tier 1 rpc job runs two containers)."
        )
    return int(raw)


def acquire_slots(n: int = 1, *, wait_s: float = 600) -> None:
    """Wait until ``n`` more containers fit under the cap, taking them together so two jobs cannot each hold half of what they
    need (security review F11). The cap is per worker process: run one worker process per runner node, or divide the node's
    capacity between them. Raises RuntimeError after ``wait_s`` so the job is retried instead of piling up."""
    global _in_use
    cap = max_containers()
    deadline = time.monotonic() + wait_s
    with _slots:
        while _in_use + n > cap:
            left = deadline - time.monotonic()
            if left <= 0:
                raise RuntimeError(
                    f"Runner is at its container limit ({cap}). The job will be retried; raise EVALRY_MAX_CONTAINERS if the node has room."
                )
            _slots.wait(left)
        _in_use += n


def release_slots(n: int = 1) -> None:
    global _in_use
    with _slots:
        _in_use = max(0, _in_use - n)
        _slots.notify_all()


@contextmanager
def container_slots(n: int = 1) -> Iterator[None]:
    acquire_slots(n)
    try:
        yield
    finally:
        release_slots(n)


def container_labels(deadline_s: float) -> list[str]:
    """Mark a container as ours and say when it must be gone, so ``reap_orphans`` can remove it if its worker died.

    Also turns the Docker log driver off: by default Docker stores everything a container prints on the host's disk with no
    size limit, so a container that floods its output would fill the daemon's disk even though we only keep the tail. We read
    output through the attached streams and never use ``docker logs``.
    """
    return [
        "--label", f"{RUNNER_LABEL}=1", "--label", f"evalry.deadline={int(time.time() + deadline_s)}",
        "--log-driver", "none", *hardening_flags(),
    ]  # fmt: skip


def _docker_cmd(name: str, image: str, source: str, *, deadline_s: float = 120) -> list[str]:
    """One hardened container per process: no network, non-root, read-only root, capped resources, no shared volumes."""
    return [
        "docker", "run", "--rm", "-i", "--name", name, *container_labels(deadline_s),
        "--network", "none", "--read-only", "--user", "65534:65534",
        "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        "--pids-limit", "64", "--memory", "256m", "--memory-swap", "256m", "--cpus", "1",
        "--tmpfs", "/work:rw,nosuid,size=16m,mode=1777",
        "--env", "PYTHONDONTWRITEBYTECODE=1", "--env", f"PYTHONHASHSEED={SEED}",
        image, "python", "-c", source,
    ]  # fmt: skip


def _k8s() -> k8s.K8sSettings | None:
    """The Kubernetes backend's settings when ``EVALRY_RUNNER_BACKEND=kubernetes``, None for Docker. Raises ``K8sConfigError``
    (a ValueError) when it is selected but not configured, so a worker never starts on a half-set isolation backend."""
    return k8s.load_settings(os.environ) if k8s.backend_name(os.environ) == "kubernetes" else None


def _container_cmd(name: str, image: str, source: str, *, deadline_s: float) -> list[str]:
    """The command that starts one sandbox container (Docker) or pod (Kubernetes), with the same stdio contract."""
    if (ks := _k8s()) is None:
        return _docker_cmd(name, image, source, deadline_s=deadline_s)
    return k8s.run_cmd(
        name, image, source, deadline_s, ks, {"PYTHONDONTWRITEBYTECODE": "1", "PYTHONHASHSEED": str(SEED)}
    )


def _remove_runners(*names: str) -> None:
    if (ks := _k8s()) is None:
        _kill_and_wait(*names)
    elif not k8s.delete_pods(list(names), ks):
        log.warn("pod still present after delete", pods=",".join(names))  # noqa: G010 (LogQuill API)


def _confirmed_exit(name: str, code: int, ks: k8s.K8sSettings) -> int:
    """A zero from the client is believed only when the pod recorded zero too: the exit code decides a score, and a wrong 0
    would pass a failing solution. A non-zero is never softened. If the pod's code cannot be read the job is not scored."""
    if code != 0:
        return code
    recorded = k8s.pod_exit_code(name, ks)
    if recorded is None:
        raise SandboxFailure(
            f"the exit code of pod {name} could not be confirmed with the cluster; the job will be retried"
        )
    if recorded != 0:
        log.warn("client and pod disagree on the exit code", pod=name, recorded=recorded)  # noqa: G010 (LogQuill API)
    return recorded


def _kill_and_wait(*names: str, wait_s: float = 10) -> None:
    """Kill containers and wait until Docker has really removed them, so "cleaned up" is true when the caller resumes.

    ``docker kill`` returns before ``--rm`` has finished removing the container; callers that check for leftovers (or start
    the next job against a resource limit) would otherwise race with the removal.
    """
    try:
        for n in names:
            subprocess.run(["docker", "kill", n], check=False, capture_output=True, timeout=15)
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline:
            left = [
                n
                for n in names
                if subprocess.run(
                    ["docker", "ps", "-aq", "--filter", f"name=^{n}$"],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=15,
                ).stdout.strip()
            ]
            if not left:
                return
            time.sleep(0.05)
    except subprocess.TimeoutExpired:
        pass  # a Docker daemon that stops answering must not hang the worker; the warning below and the reaper cover it
    log.warn("container still present after kill", containers=",".join(names))  # noqa: G010 (LogQuill API)


def _tail(src: IO[bytes], sink: bytearray, limit: int) -> None:
    """Read a stream to its end but keep only the last ``limit`` bytes, so a container that floods its output costs the host
    a fixed amount of memory (and never blocks on a full pipe). The end is what matters: test summaries and tracebacks."""
    try:
        while chunk := src.read1(65536):  # type: ignore[attr-defined]  # BufferedReader
            sink += chunk
            if len(sink) > limit:
                del sink[: len(sink) - limit]
    except (OSError, ValueError):
        pass


def _feed(dst: IO[bytes], data: bytes) -> None:
    try:
        dst.write(data)
    except (OSError, ValueError):
        pass  # the container exited before reading everything; its exit code tells the story
    finally:
        try:
            dst.close()
        except (OSError, ValueError):
            pass


def run_bounded(
    cmd: list[str],
    *,
    stdin: bytes | None,
    timeout_s: float,
    container: str | None = None,
    limit: int = _MAX_OUTPUT,
) -> tuple[int, bytes, bytes, bool]:
    """Run a docker client command with bounded host memory. Returns (exit code, stdout tail, stderr tail, timed out).

    Output never accumulates beyond ``limit`` bytes per stream. On timeout the container (when named) is killed first, because
    killing the docker client does not stop it.
    """
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assert proc.stdin and proc.stdout and proc.stderr  # PIPE was requested for all three
    out, err = bytearray(), bytearray()
    threads = [
        threading.Thread(target=_tail, args=(proc.stdout, out, limit), daemon=True),
        threading.Thread(target=_tail, args=(proc.stderr, err, limit), daemon=True),
        threading.Thread(target=_feed, args=(proc.stdin, stdin or b""), daemon=True),
    ]
    for t in threads:
        t.start()
    timed_out = False
    try:
        proc.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        timed_out = True
        if container:
            _kill_and_wait(container)
        proc.kill()
        proc.wait()
    for t in threads:
        t.join(timeout=2)
    return (-1 if timed_out else proc.returncode), bytes(out), bytes(err), timed_out


def reap_orphans(now: float | None = None) -> list[str]:
    """Remove runner containers whose deadline has passed (their worker died or hung). Returns the names removed.

    Every container carries its own deadline label, so this never touches a live job: a container is only reaped once its job
    should long be over. Safe to call from any worker at any time.
    """
    now = time.time() if now is None else now
    if (ks := _k8s()) is not None:
        expired = k8s.list_expired(now, ks)
        if expired:
            k8s.delete_pods(expired, ks)
            log.warn("reaped orphaned pods", count=len(expired), pods=",".join(expired))  # noqa: G010 (LogQuill API)
        return expired
    try:
        listed = subprocess.run(
            ["docker", "ps", "-a", "--filter", f"label={RUNNER_LABEL}=1", "--format", '{{.Names}}\t{{.Label "evalry.deadline"}}'],
            check=False, capture_output=True, text=True, timeout=30,
        )  # fmt: skip
    except (OSError, subprocess.TimeoutExpired) as e:
        log.warn("could not list sandbox containers to reap", error=type(e).__name__)  # noqa: G010 (LogQuill API)
        return []
    expired = []
    for line in listed.stdout.splitlines():
        name, _, deadline = line.partition("\t")
        try:
            if float(deadline) < now:
                expired.append(name)
        except ValueError:
            continue  # no readable deadline: not ours to judge
    if expired:
        _kill_and_wait(*expired)
        log.warn("reaped orphaned containers", count=len(expired), containers=",".join(expired))  # noqa: G010 (LogQuill API)
    return expired


PULL_TIMEOUT_S = 600  # a pull is bounded too: a registry that never answers must not hang a worker forever
_IMAGE_LOCK = threading.Lock()  # one pull at a time, so four workers starting together do not pull four times
_IMAGES_READY: set[str] = set()


def ensure_image(image: str) -> None:
    """Have the image on this node before a timed run starts, pulling it once per process if it is missing.

    ``docker run`` pulls a missing image by itself, but then the pull happens inside the grading timeout: on a fresh node or a CI
    runner a slow pull made the first job time out and score 0, and a hard gate then blocked a pull request over a task that
    was never graded. Best effort on purpose: any failure is logged and left to ``docker run``, which fails exactly as it
    always did, so exit codes (and what callers make of them) do not change.
    """
    if _k8s() is not None:
        return  # the kubelet pulls on the node that runs the pod; a pull there is not part of the grading budget (rpc startup phase)
    with _IMAGE_LOCK:
        if image in _IMAGES_READY:
            return
        try:
            have = subprocess.run(
                ["docker", "image", "inspect", image], check=False, capture_output=True, timeout=30
            )
            if have.returncode != 0:
                log.info("pulling sandbox image", image=image)
                pulled = subprocess.run(
                    ["docker", "pull", "--quiet", image],
                    check=False,
                    capture_output=True,
                    timeout=PULL_TIMEOUT_S,
                )
                if pulled.returncode != 0:
                    log.warn("could not pull sandbox image", image=image, exit_code=pulled.returncode)  # noqa: G010 (LogQuill API)
                    return
        except (OSError, subprocess.TimeoutExpired) as e:
            log.warn("could not prepare sandbox image", image=image, error=type(e).__name__)  # noqa: G010 (LogQuill API)
            return
        _IMAGES_READY.add(image)


def run_python_tests(
    code: str, tests: str, *, timeout_s: float = 10, image: str = PYTHON_IMAGE
) -> SandboxResult:
    ensure_image(image)
    with container_slots(1):
        return _run_python_tests(code, tests, timeout_s=timeout_s, image=image)


def _run_python_tests(code: str, tests: str, *, timeout_s: float, image: str) -> SandboxResult:
    """Run ``tests`` against ``code`` in a throwaway container: no network, non-root, read-only root fs, capped resources."""
    if _k8s() is not None:
        raise ValueError(
            "inprocess isolation is not available on the Kubernetes runner: pod start-up would count against the solution's "
            "time budget. Use rpc isolation (the default)."
        )
    name = f"evalry-{uuid.uuid4().hex[:12]}"
    cmd = _docker_cmd(name, image, "CHILD = " + repr(_CHILD) + _BOOT, deadline_s=timeout_s + 30)
    payload = json.dumps({"code": code, "tests": tests})
    code_, out, err, timed_out = run_bounded(
        cmd, stdin=payload.encode(), timeout_s=timeout_s, container=name  # the docker client dying does not stop the container
    )  # fmt: skip
    if timed_out:
        log.warn("sandbox timeout", container=name, timeout_s=timeout_s)  # noqa: G010 (LogQuill API)
        return SandboxResult(-1, "", "", True)
    return SandboxResult(code_, out.decode(errors="replace"), err.decode(errors="replace"), False)


# --- Out-of-process test driver (closes threat T5): solution and tests run in separate containers ---------------------

_MAX_LINE = 1 << 20  # one relayed message; a larger line kills the run
_MAX_MESSAGES = (
    100_000  # messages relayed in one direction; more kills the run (a legitimate test makes far fewer calls)
)
_PKG = Path(__file__).parent
# Registers evalry.runner._codec inside the container (evalry itself is not installed there), then runs a driver's main().
_BOOTSTRAP = (
    "import sys, types\n"
    "_p = types.ModuleType('evalry'); _p.__path__ = []\n"
    "_r = types.ModuleType('evalry.runner'); _r.__path__ = []\n"
    "_c = types.ModuleType('evalry.runner._codec'); exec(CODEC, _c.__dict__)\n"
    "_p.runner = _r; _r._codec = _c\n"
    "sys.modules.update({'evalry': _p, 'evalry.runner': _r, 'evalry.runner._codec': _c})\n"
)


def _driver_source(driver: str) -> str:
    codec = (_PKG / "_codec.py").read_text()
    return f"CODEC = {codec!r}\n{_BOOTSTRAP}{(_PKG / driver).read_text()}\nmain()\n"


def _relay(
    src: IO[bytes],
    dst: IO[bytes],
    violation: list[str],
    stop: threading.Event,
    label: str,
    max_messages: int = _MAX_MESSAGES,
) -> None:
    """Copy JSON lines src -> dst without looking inside them. Never raises; closes dst when src ends."""
    count = 0
    try:
        while line := src.readline(_MAX_LINE + 1):
            count += 1
            if count > max_messages:
                violation.append(f"{label} sent more than {max_messages} messages")
                stop.set()
                break
            if len(line) > _MAX_LINE or not line.endswith(b"\n"):
                violation.append(f"{label} sent a message over {_MAX_LINE} bytes")
                stop.set()
                break
            dst.write(line)
            dst.flush()
    except (OSError, ValueError):
        pass
    finally:
        try:
            dst.close()
        except (OSError, ValueError):
            pass


def _drain(src: IO[bytes], sink: list[bytes], booted: threading.Event | None = None) -> None:
    """Keep the first bytes of a stream and discard the rest, so a chatty process can never block on a full pipe.

    With ``booted``, a stream that begins with the drivers' boot marker sets it (and the marker is not kept): that is how the host
    learns the container is running. It reads what is available instead of waiting for a full buffer, or the marker would only be
    seen at the end of the run. Only the driver can write the marker first: solution code does not exist in its container yet.
    """
    kept = 0
    first = True
    fd = src.fileno()
    while chunk := os.read(fd, 4096):
        if first:
            first = False
            if chunk.startswith(BOOT_MARKER):
                chunk = chunk[len(BOOT_MARKER) :]
                if booted is not None:
                    booted.set()
        if kept < _MAX_OUTPUT:
            sink.append(chunk[: _MAX_OUTPUT - kept])
            kept += len(chunk)


def run_python_tests_rpc(
    code: str, tests: str, *, timeout_s: float = 10, image: str = PYTHON_IMAGE
) -> SandboxResult:
    ensure_image(image)
    with container_slots(2):  # solution and tests run in separate containers
        return _run_python_tests_rpc(code, tests, timeout_s=timeout_s, image=image)


def _run_python_tests_rpc(code: str, tests: str, *, timeout_s: float, image: str) -> SandboxResult:
    """Run the solution (container S) and the hidden tests (container T) apart, joined only by a byte relay on the host.

    The tests never exist in any process or filesystem the solution can reach. Exit code is T's verdict; see _driver_t.

    The time budget (``timeout_s``) is for running the solution and the tests, not for Docker: it starts when both containers
    have announced they are running. Before that the host waits up to ``STARTUP_TIMEOUT_S``, and a start that does not happen
    is reported as a Docker failure (exit 125), never as a solution that timed out, so it cannot be scored as a 0.
    """
    uid = uuid.uuid4().hex[:12]
    names = {"s": f"evalry-s-{uid}", "t": f"evalry-t-{uid}"}
    began = time.monotonic()
    procs = {
        k: subprocess.Popen(
            _container_cmd(names[k], image, _driver_source(f"_driver_{k}.py"), deadline_s=timeout_s + STARTUP_TIMEOUT_S),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        for k in ("s", "t")
    }  # fmt: skip
    s, t = procs["s"], procs["t"]
    assert (
        s.stdin and s.stdout and s.stderr and t.stdin and t.stdout and t.stderr
    )  # PIPE was requested for all
    violation: list[str] = []
    stop = threading.Event()  # set by a relay on a violation so the run ends at once, not at the timeout
    errs: dict[str, list[bytes]] = {"s": [], "t": []}
    booted = {"s": threading.Event(), "t": threading.Event()}
    try:
        s.stdin.write(json.dumps({"code": code}).encode() + b"\n")
        s.stdin.flush()
        t.stdin.write(json.dumps({"tests": tests}).encode() + b"\n")
        t.stdin.flush()
    except OSError:
        pass  # a container that died at start is reported through its exit code below
    threads = [
        threading.Thread(target=_relay, args=(s.stdout, t.stdin, violation, stop, "solution"), daemon=True),
        threading.Thread(target=_relay, args=(t.stdout, s.stdin, violation, stop, "tests"), daemon=True),
        threading.Thread(target=_drain, args=(s.stderr, errs["s"], booted["s"]), daemon=True),
        threading.Thread(target=_drain, args=(t.stderr, errs["t"], booted["t"]), daemon=True),
    ]
    for th in threads:
        th.start()
    # Phase 1: Docker gets both containers running. A container that dies here ends the wait (its exit code is the answer).
    start_by = began + STARTUP_TIMEOUT_S
    while not (booted["s"].is_set() and booted["t"].is_set()) and s.poll() is None and t.poll() is None:
        if stop.is_set() or time.monotonic() >= start_by:
            break
        stop.wait(0.02)
    start_failed = (
        not (booted["s"].is_set() and booted["t"].is_set())
        and s.poll() is None and t.poll() is None and not stop.is_set()
    )  # fmt: skip
    started = time.monotonic()
    if started - began > SLOW_START_S and not start_failed:
        log.warn("slow sandbox start", container=uid, seconds=round(started - began, 1))  # noqa: G010 (LogQuill API)
    # Phase 2: the solution and the tests run, against the budget.
    deadline = started + timeout_s
    while not start_failed and t.poll() is None and not stop.is_set() and time.monotonic() < deadline:
        stop.wait(0.02)
    timed_out = not start_failed and t.poll() is None and not violation
    # The run is over: never leave either container behind.
    still_running = [names[k] for k in ("s", "t") if procs[k].poll() is None]
    for p in procs.values():
        if p.poll() is None:
            p.kill()  # first: a client blocked on a full pipe stops Docker finishing the removal (killing it does not stop the container)
    if still_running:
        _remove_runners(*still_running)
    for p in procs.values():
        try:
            p.wait(timeout=2)
        except subprocess.TimeoutExpired:
            p.kill()  # the container is already gone; a client blocked writing into a pipe nobody reads must not hang us
            p.wait()
    for th in threads:
        th.join(timeout=2)
    exits = {k: procs[k].returncode for k in ("s", "t")}
    if (
        ks := _k8s()
    ) is not None:  # pods are kept until their recorded exit code has been read, then always removed
        try:
            exits = {k: _confirmed_exit(names[k], exits[k], ks) for k in ("s", "t")}
        finally:
            k8s.delete_pods([names["s"], names["t"]], ks)
    ended = time.monotonic()
    stderr_s, stderr_t = b"".join(errs["s"]), b"".join(errs["t"])
    # Everything needed to compare two gradings of the same solution that disagreed, without any code, test or output text:
    # how it ended, how long each phase took, both containers' exit codes, and a hash and size of what each wrote to stderr.
    log.info(
        "sandbox run", container=uid, isolation="rpc", image=image, timeout_s=timeout_s,
        outcome="start_failed" if start_failed else "timeout" if timed_out else "violation" if violation else "completed",
        startup_s=round(started - began, 3), run_s=round(ended - started, 3), solution_exit=exits["s"], tests_exit=exits["t"],
        solution_stderr_bytes=len(stderr_s), solution_stderr_sha256=hashlib.sha256(stderr_s).hexdigest()[:16],
        tests_stderr_bytes=len(stderr_t), tests_stderr_sha256=hashlib.sha256(stderr_t).hexdigest()[:16],
        containers_in_use=_in_use, load_1m=host_load(),
    )  # fmt: skip
    if start_failed:
        log.warn("sandbox did not start", container=uid, seconds=STARTUP_TIMEOUT_S)  # noqa: G010 (LogQuill API)
        msg = f"the sandbox did not start within {STARTUP_TIMEOUT_S}s: Docker could not get the containers running"
        return SandboxResult(DOCKER_FAILURE, "", msg, False)
    if timed_out:
        log.warn("sandbox timeout", container=uid, timeout_s=timeout_s)  # noqa: G010 (LogQuill API)
        return SandboxResult(-1, "", "", True)
    err = b"".join(errs["s"]).decode(errors="replace")[:2000] + b"".join(errs["t"]).decode(errors="replace")
    if violation:
        log.warn("relay violation", container=uid, reason=violation[0])  # noqa: G010 (LogQuill API)
        return SandboxResult(-2, "", f"relay violation: {violation[0]}\n{err}"[:_MAX_OUTPUT], False)
    return SandboxResult(exits["t"], "", err[-_MAX_OUTPUT:], False)
