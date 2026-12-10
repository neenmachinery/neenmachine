"""Manual: uv run python tests/soak_native_agent.py /absolute/path/to/pinned/zeta/.venv/bin/zeta."""

import json
import os
import signal
import socket
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import httpx2
from nm_platform.agent_zeta import launch, prepare_state
from nm_svc_agent.provision import settings


def until(check, timeout=20):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if result := check():
                return result
        except httpx2.TransportError:
            pass
        time.sleep(0.02)
    raise AssertionError("readiness or turn timed out")


def resident(path):
    with socket.socket(socket.AF_UNIX) as conn:
        conn.settimeout(5)
        conn.connect(str(path))
        with conn.makefile("rwb") as wire:

            def rpc(number, method, params):
                wire.write(
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": number,
                            "method": method,
                            "params": params,
                        }
                    ).encode()
                    + b"\n"
                )
                wire.flush()
                return json.loads(wire.readline())["result"]

            rpc(
                1,
                "hello",
                {
                    "protocol_version": "1.2",
                    "role": "observer",
                    "features": ["serve_observers"],
                },
            )
            return sum(
                row.get("resident") is True
                for row in rpc(2, "list_sessions", {})["sessions"]
            )


def soak(root, zeta):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    data = root / "data"
    args, zenv = launch(zeta, data, "codex", None)
    path = Path(args[3])
    home = root / "nm-home"
    home.mkdir(mode=0o700)
    for private in (
        home,
        data,
        Path(zenv["ZETA_HOME"]),
        Path(zenv["ZETA_ACCOUNT_HOME"]),
    ):
        assert private.resolve().is_relative_to(root)
        assert not any(
            private.resolve().is_relative_to(Path.home() / name)
            for name in (".neenmachine", ".zeta")
        )
    aenv = {
        "HOME": str(home),
        "PATH": "/usr/bin:/bin",
        "NM_HOME": str(home),
        "NM_DATA_DIR": str(data),
        "NM_LOG_DIR": str(root / "logs"),
        "NM_AGENT_DAILY_REQUEST_LIMIT": "521",
        "NM_AGENT_APPROVALS": "auto",
    }
    zenv.update(ZETA_TEST_SCRIPTED_PROVIDER="1")
    prepare_state(
        args, zenv, settings(port), lambda path, value: path.write_bytes(value)
    )
    process = {}
    seen = set()
    samples = []
    done = threading.Event()

    def start(name, argv, env):
        with (root / (name + ".stdio")).open("ab") as log:
            child = subprocess.Popen(
                argv,
                cwd=root,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
                start_new_session=True,
            )
        process[name] = child
        seen.add(child.pid)

    def stop(name, sig=signal.SIGTERM):
        child = process.pop(name, None)
        if child is None:
            return
        if child.poll() is None:
            os.killpg(child.pid, sig)
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(child.pid, signal.SIGKILL)
                child.wait(timeout=5)

    def api_start():
        start(
            "api",
            [
                sys.executable,
                "-m",
                "uvicorn",
                "nm_svc_agent.app:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--no-access-log",
                "--timeout-graceful-shutdown",
                "3",
            ],
            aenv,
        )

    def rss():
        children = process.copy()
        if len(children) != 2:
            return None
        result = subprocess.run(
            ["ps", "-o", "rss=", "-p", ",".join(str(p.pid) for p in children.values())],
            capture_output=True,
            check=False,
            text=True,
            timeout=5,
        )
        values = result.stdout.split()
        return sum(map(int, values)) if len(values) == 2 else None

    def sample():
        while not done.wait(1):
            if total := rss():
                samples.append((time.monotonic(), total))

    def request(method, route, code=200, **kwargs):
        response = client.request(method, route, **kwargs)
        assert response.status_code == code, (
            route,
            response.status_code,
            response.json(),
        )
        return response.json()

    def ready(after=""):
        def check():
            status = request("GET", "status")
            return (
                status
                if status["engine"] == "ready" and status["last_reconnect_at"] > after
                else None
            )

        return until(check)

    def turn(conversation, i, *, finish=True):
        payload = {
            "conversation_id": conversation,
            "delivery_id": str(uuid4()),
            "text": "soak",
        }
        headers = {"Tailscale-User-Login": f"soak-{i % 100}"}
        result = request("POST", "messages", 202, json=payload, headers=headers)
        assert result["message"]["state"] == "sent"
        if finish:
            idle(conversation)
        return payload

    def idle(conversation):
        def check():
            result = request("GET", f"conversations/{conversation}")
            return result if not result["running"] else None

        return until(check)

    with httpx2.Client(
        base_url=f"http://127.0.0.1:{port}/agent/api/", trust_env=False
    ) as client:
        thread = threading.Thread(target=sample)
        thread.start()
        try:
            start("zeta", args, zenv)
            api_start()
            state = ready()
            assert state["login_callback"] is False
            initial = rss()
            print(f"ready initial_rss_kib={initial}", flush=True)
            warm = request("POST", "conversations", 201, json={})["id"]
            day = datetime.now(UTC).date()
            for i in range(20):
                print(f"warm-up turn {i + 1}", flush=True)
                turn(warm, i)
            baseline = rss()
            began = time.monotonic()
            conversations = [
                request("POST", "conversations", 201, json={})["id"] for _ in range(100)
            ]
            maximum = 0
            zeta_restarts = api_restarts = 0
            last_api_restart = float("-inf")
            pending_unload = False
            schedule_delay = 0

            def check_resident():
                nonlocal maximum, pending_unload
                observed = resident(path)
                at = time.monotonic()
                maximum = max(maximum, observed)
                # Detached sessions get 90 s grace (zeta a60ad869a, serve-protocol.md §Multi-controller limits, lines 394–419).
                limit = 2 if at - last_api_restart < 120 else 1
                assert observed <= limit, (observed, limit, api_restarts, zeta_restarts)
                if pending_unload:
                    elapsed = at - last_api_restart
                    assert elapsed <= 150, (api_restarts, elapsed, observed)
                    if observed == 1:
                        print(
                            f"api_restart={api_restarts} resident_one_seconds={elapsed:.2f}",
                            flush=True,
                        )
                        pending_unload = False
                return observed

            def wait_for_one():
                deadline = time.monotonic() + 150
                while check_resident() != 1:
                    assert time.monotonic() < deadline, "expected one resident session"
                    done.wait(1)

            for i in range(500):
                due = began + i * 1800 / 500 + schedule_delay
                done.wait(max(0, due - time.monotonic()))
                conversation = conversations[i % len(conversations)]
                payload = turn(conversation, i, finish=i != 0 and i % 40 != 19)
                if i % 20 == 19:
                    # Check before a coincident zeta restart clears the attached session.
                    waiting = time.monotonic()
                    wait_for_one()
                    schedule_delay += time.monotonic() - waiting
                elif pending_unload:
                    check_resident()
                if i == 0 or i % 50 == 49 and i != 499:
                    before = request("GET", "status")["last_reconnect_at"]
                    stop("zeta", signal.SIGKILL if i == 0 else signal.SIGTERM)
                    until(
                        lambda: (
                            (status := request("GET", "status"))["engine"]
                            == "unavailable"
                            and status["degraded_cause"]
                        )
                    )
                    start("zeta", args, zenv)
                    ready(before)
                    recovered = idle(conversation)
                    if i == 0:
                        assert not any(
                            m["role"] == "assistant" for m in recovered["messages"]
                        )
                    zeta_restarts += 1
                if i % 20 == 19:
                    stop("api")
                    last_api_restart = time.monotonic()
                    api_start()
                    ready()
                    idle(conversation)
                    replay = request("POST", "messages", 202, json=payload)
                    assert replay["message"]["state"] == "sent"
                    assert isinstance(request("GET", "accounts")["accounts"], list)
                    api_restarts += 1
                if i % 10 == 9:
                    check_resident()
                    counts = request("GET", "status")["resident"]
                    assert counts["controllers"] == 1 and counts["sessions"] <= 1, (
                        counts
                    )
                if i % 20 == 19:
                    # Start polling after the next send, when the new controller has a session.
                    pending_unload = True
                if i % 50 == 49:
                    print(
                        f"turns={i + 1} api_restarts={api_restarts} zeta_restarts={zeta_restarts} resident_max={maximum}",
                        flush=True,
                    )
            done.wait(max(0, began + 1800 - time.monotonic()))
            assert datetime.now(UTC).date() == day, "run must not span UTC midnight"
            limits = request("GET", "status")["limits"]["daily"]
            assert limits["requests"] == 520 and limits["tokens"] > 0
            turn(conversations[0], 0)
            response = client.post(
                "messages",
                json={
                    "conversation_id": conversations[0],
                    "delivery_id": str(uuid4()),
                    "text": "blocked",
                },
            )
            assert (
                response.status_code == 429
                and response.json()["code"] == "daily_limit_reached"
            )
            assert "Retry-After" in response.headers
            assert api_restarts == 25 and zeta_restarts == 10
            wait_for_one()
            ended = time.monotonic()
            elapsed = ended - began
            final = rss()
            post_warm_peak = max(
                baseline, final, *(value for stamp, value in samples if stamp >= began)
            )
            peak = max(initial, post_warm_peak, *(value for _, value in samples))
            medians = [
                statistics.median(
                    value
                    for stamp, value in samples
                    if ended - n * 300 <= stamp < ended - (n - 1) * 300
                )
                for n in range(5, 0, -1)
            ]
            print(
                f"seconds={elapsed:.1f} baseline_kib={baseline} peak_kib={peak} post_warm_peak_kib={post_warm_peak} final_kib={final} medians_kib={medians} daily={limits}",
                flush=True,
            )
            assert peak < 1024**2 and final <= baseline + 64 * 1024
            assert statistics.linear_regression(range(5), medians).slope <= 0
        except BaseException:
            for name in ("api", "zeta"):
                print((root / (name + ".stdio")).read_text()[-16000:], file=sys.stderr)
            raise
        finally:
            done.set()
            thread.join(timeout=6)
            stop("api")
            stop("zeta")
            assert not path.exists()
            for pid in seen:
                try:
                    os.killpg(pid, 0)
                except ProcessLookupError:
                    continue
                raise AssertionError("scratch process group survived cleanup")
            with socket.socket() as conn:
                assert conn.connect_ex(("127.0.0.1", port)) != 0
        for name in ("api", "zeta"):
            assert (
                b"ConversationIntegrityError"
                not in (root / (name + ".stdio")).read_bytes()
            ), name


if __name__ == "__main__":
    zeta = Path(sys.argv[1]).resolve(strict=True)
    pin = Path("zeta.rev").read_text().strip()
    revision = subprocess.check_output(
        ["git", "-C", zeta.parents[2], "rev-parse", "HEAD"], text=True
    ).strip()
    assert revision == pin
    print(
        "zeta",
        revision,
        "neenmachine",
        subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(),
        flush=True,
    )
    with tempfile.TemporaryDirectory(prefix="nm179-", dir="/tmp") as directory:
        soak(Path(directory).resolve(), zeta)
