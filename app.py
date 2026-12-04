import os
import re
import shlex
import shutil
import signal
import subprocess
import threading
import time
from datetime import datetime
from flask import Flask, jsonify, request, send_from_directory
from flask_socketio import SocketIO

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
WORKSPACE_DIR = os.path.join(BASE_DIR, "workspace")
PUBLIC_DIR = os.path.join(BASE_DIR, "public")
VENV_DIR = os.path.join(WORKSPACE_DIR, ".venv")

os.makedirs(WORKSPACE_DIR, exist_ok=True)
os.makedirs(PUBLIC_DIR, exist_ok=True)

starter_script = os.path.join(WORKSPACE_DIR, "main.py")
if not os.path.exists(starter_script):
    with open(starter_script, "w", encoding="utf-8") as f:
        f.write(
            "import time\n"
            'print("Universal Python Runner started", flush=True)\n'
            "while True:\n"
            "    time.sleep(10)\n"
            '    print("[Heartbeat] Script alive...", flush=True)\n'
        )

app = Flask(__name__, static_folder=PUBLIC_DIR)
socketio = SocketIO(app, async_mode="threading", cors_allowed_origins="*")

bot_proc = None
bot_start_time = None
startup_file = "main.py"
startup_args = ""
auto_restart_on_crash = True
manual_stop_requested = False
crash_restarts = 0
last_exit_code = None
console_history = []

state_lock = threading.Lock()
proc_lock = threading.Lock()


def is_proc_running(proc) -> bool:
    return proc is not None and proc.poll() is None


def get_workspace_python() -> str:
    venv_py = os.path.join(VENV_DIR, "bin", "python")
    if os.path.exists(venv_py) and os.access(venv_py, os.X_OK):
        return venv_py
    return "python3"


def get_workspace_pip() -> list[str]:
    venv_pip = os.path.join(VENV_DIR, "bin", "pip")
    if os.path.exists(venv_pip) and os.access(venv_pip, os.X_OK):
        return [venv_pip]
    return [get_workspace_python(), "-m", "pip"]


def resolve_safe_path(rel_path: str = "") -> str:
    clean_rel = (rel_path or "").lstrip("/\\")
    resolved = os.path.realpath(os.path.join(WORKSPACE_DIR, clean_rel))
    root_real = os.path.realpath(WORKSPACE_DIR)
    if resolved != root_real and not resolved.startswith(root_real + os.sep):
        raise ValueError("Access denied: Path outside workspace")
    return resolved


def emit_log(text: str, kind: str = "stdout"):
    with state_lock:
        console_history.append({"text": text, "type": kind})
        if len(console_history) > 1000:
            console_history.pop(0)
    socketio.emit("console_output", {"text": text, "type": kind})


def get_status_payload():
    with proc_lock:
        running = is_proc_running(bot_proc)
        start_ms = bot_start_time if running else None
        pid = bot_proc.pid if running else None
        return {
            "running": running,
            "startupFile": startup_file,
            "startupArgs": startup_args,
            "startTime": start_ms,
            "autoRestart": auto_restart_on_crash,
            "lastExitCode": last_exit_code,
            "pid": pid,
            "venvReady": os.path.exists(os.path.join(VENV_DIR, "bin", "python")),
        }


def emit_status():
    socketio.emit("bot_status", get_status_payload())


def _kill_proc_group(proc, sig):
    try:
        os.killpg(os.getpgid(proc.pid), sig)
    except Exception:
        try:
            if sig == signal.SIGTERM:
                proc.terminate()
            else:
                proc.kill()
        except Exception:
            pass


def _reader_thread(pipe, kind: str):
    try:
        for line in iter(pipe.readline, ""):
            if not line:
                break
            emit_log(line, kind)
    finally:
        try:
            pipe.close()
        except Exception:
            pass


def _wait_thread(proc):
    global bot_proc, bot_start_time, crash_restarts, last_exit_code
    code = proc.wait()

    with proc_lock:
        last_exit_code = code
        was_current = bot_proc is proc
        if was_current:
            bot_proc = None
            bot_start_time = None
        should_restart = (
            was_current
            and auto_restart_on_crash
            and not manual_stop_requested
            and code != 0
            and crash_restarts < 6
        )
        if should_restart:
            crash_restarts += 1
            delay = min(20, 2 * crash_restarts)
        else:
            delay = 0

    emit_log(f"\n[Panel] Process exited with code {code}\n", "system")
    emit_status()

    if should_restart:
        emit_log(
            f"[Panel] Non-zero exit; restarting in {delay}s (retry {crash_restarts}/6)...\n",
            "system",
        )
        time.sleep(delay)
        with proc_lock:
            still_stopped = not is_proc_running(bot_proc) and not manual_stop_requested
        if still_stopped:
            start_bot(_reset_crash_counter=False)


def build_child_env() -> dict:
    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    venv_bin = os.path.join(VENV_DIR, "bin")
    if os.path.isdir(venv_bin):
        env["VIRTUAL_ENV"] = VENV_DIR
        env["PATH"] = f"{venv_bin}:{env.get('PATH', '')}"
    return env


def start_bot(_reset_crash_counter=True):
    global bot_proc, bot_start_time, manual_stop_requested, crash_restarts, last_exit_code
    with proc_lock:
        if is_proc_running(bot_proc):
            emit_status()
            return {"ok": True, "message": "Already running"}

        try:
            entry_path = resolve_safe_path(startup_file)
        except ValueError as exc:
            emit_log(f"[Panel Error] {exc}\n", "stderr")
            emit_status()
            return {"ok": False, "error": str(exc)}

        if not os.path.isfile(entry_path):
            msg = f'Startup file "{startup_file}" not found in workspace/'
            emit_log(f"[Panel Error] {msg}\n", "stderr")
            emit_status()
            return {"ok": False, "error": msg}

        try:
            parsed_args = shlex.split(startup_args) if startup_args.strip() else []
        except ValueError as exc:
            msg = f"Invalid arguments: {exc}"
            emit_log(f"[Panel Error] {msg}\n", "stderr")
            emit_status()
            return {"ok": False, "error": msg}

        manual_stop_requested = False
        last_exit_code = None
        if _reset_crash_counter:
            crash_restarts = 0

        py_exec = get_workspace_python()
        cmd = [py_exec, "-u", startup_file] + parsed_args
        emit_log(f"[Panel] Launching: {' '.join(shlex.quote(c) for c in cmd)}\n", "system")
        bot_start_time = int(time.time() * 1000)

        try:
            proc = subprocess.Popen(
                cmd,
                cwd=WORKSPACE_DIR,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                stdin=subprocess.PIPE,
                text=True,
                bufsize=1,
                env=build_child_env(),
                start_new_session=True,
            )
        except Exception as exc:
            bot_proc = None
            bot_start_time = None
            emit_log(f"[Panel Spawn Error] {exc}\n", "stderr")
            emit_status()
            return {"ok": False, "error": str(exc)}

        bot_proc = proc

    emit_log(f"[Panel] Child PID {proc.pid} started\n", "system")
    emit_status()
    threading.Thread(target=_reader_thread, args=(proc.stdout, "stdout"), daemon=True).start()
    threading.Thread(target=_reader_thread, args=(proc.stderr, "stderr"), daemon=True).start()
    threading.Thread(target=_wait_thread, args=(proc,), daemon=True).start()
    return {"ok": True, "pid": proc.pid}


def stop_bot(after_stop=None):
    global bot_proc, bot_start_time, manual_stop_requested
    with proc_lock:
        manual_stop_requested = True
        proc = bot_proc if is_proc_running(bot_proc) else None
        if proc is None:
            bot_proc = None
            bot_start_time = None

    if proc is None:
        emit_status()
        if after_stop:
            after_stop()
        return {"ok": True, "message": "Already stopped"}

    emit_log(f"[Panel] Stopping PID {proc.pid}...\n", "system")
    _kill_proc_group(proc, signal.SIGTERM)

    def _watcher():
        global bot_proc, bot_start_time
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            emit_log(f"[Panel] Force killing PID {proc.pid}...\n", "system")
            _kill_proc_group(proc, signal.SIGKILL)
            try:
                proc.wait(timeout=2)
            except Exception:
                pass
        for pipe in (proc.stdout, proc.stderr, proc.stdin):
            try:
                if pipe:
                    pipe.close()
            except Exception:
                pass
        with proc_lock:
            if bot_proc is proc:
                bot_proc = None
                bot_start_time = None
        emit_status()
        if after_stop:
            after_stop()

    threading.Thread(target=_watcher, daemon=True).start()
    return {"ok": True, "message": "Stopping"}


def install_workspace_deps(custom_pkgs: str | None = None):
    def _runner():
        if not os.path.exists(os.path.join(VENV_DIR, "bin", "python")):
            emit_log("[Panel] Creating isolated workspace/.venv...\n", "system")
            mk = subprocess.run(
                ["python3", "-m", "venv", VENV_DIR],
                cwd=WORKSPACE_DIR,
                capture_output=True,
                text=True,
            )
            if mk.stdout:
                emit_log(mk.stdout, "stdout")
            if mk.stderr:
                emit_log(mk.stderr, "stderr")
            if mk.returncode != 0:
                emit_log(f"[Panel] venv creation failed (exit {mk.returncode})\n", "stderr")
                emit_status()
                return

        pip_cmd = get_workspace_pip()
        req_file = os.path.join(WORKSPACE_DIR, "requirements.txt")

        if custom_pkgs and custom_pkgs.strip():
            pkgs = shlex.split(custom_pkgs.strip())
            cmd = pip_cmd + ["install"] + pkgs
        elif os.path.exists(req_file):
            cmd = pip_cmd + ["install", "-r", "requirements.txt"]
        else:
            emit_log("[Panel] No requirements.txt found in workspace/; listing installed packages:\n", "system")
            cmd = pip_cmd + ["list"]

        emit_log(f"[Panel] Running: {' '.join(shlex.quote(x) for x in cmd)}\n", "system")
        p = subprocess.Popen(
            cmd,
            cwd=WORKSPACE_DIR,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=build_child_env(),
        )
        out, err = p.communicate()
        if out:
            emit_log(out, "stdout")
        if err:
            emit_log(err, "stderr")
        emit_log(f"[Panel] pip finished (exit code {p.returncode})\n", "system")
        emit_status()

    threading.Thread(target=_runner, daemon=True).start()


def get_folder_size_bytes(directory: str) -> int:
    total = 0
    for root, _, files in os.walk(directory):
        for name in files:
            fp = os.path.join(root, name)
            try:
                if not os.path.islink(fp):
                    total += os.path.getsize(fp)
            except OSError:
                pass
    return total


def get_process_rss_mb() -> float:
    try:
        with open("/proc/self/statm", "r", encoding="utf-8") as f:
            pages = int(f.read().split()[1])
        page_size = os.sysconf("SC_PAGE_SIZE")
        return (pages * page_size) / (1024 * 1024)
    except Exception:
        return 0.0


def get_process_cpu_times_sec() -> float:
    t = os.times()
    return float(t.user + t.system + t.children_user + t.children_system)


def telemetry_loop():
    prev_cpu = get_process_cpu_times_sec()
    prev_wall = time.monotonic()
    last_scan = 0.0
    cached_storage_mb = "0.00"

    while True:
        time.sleep(5)
        now_wall = time.monotonic()
        if now_wall - last_scan >= 15.0:
            cached_storage_mb = f"{get_folder_size_bytes(WORKSPACE_DIR) / (1024 * 1024):.2f}"
            last_scan = now_wall

        curr_cpu = get_process_cpu_times_sec()
        elapsed = max(0.01, now_wall - prev_wall)
        cpu_pct = min(100.0, max(0.0, ((curr_cpu - prev_cpu) / elapsed) * 100.0))
        prev_cpu = curr_cpu
        prev_wall = now_wall

        mem_mb = f"{get_process_rss_mb():.1f}"
        with proc_lock:
            running = is_proc_running(bot_proc)
            uptime_sec = int(time.time() - (bot_start_time / 1000)) if (running and bot_start_time) else 0

        socketio.emit("stats", {
            "cpu": f"{cpu_pct:.1f}",
            "memoryMB": mem_mb,
            "storageMB": cached_storage_mb,
            "uptimeSeconds": uptime_sec,
        })
        socketio.emit("bot_status", get_status_payload())


@app.route("/")
def index():
    if os.path.exists(os.path.join(PUBLIC_DIR, "index.html")):
        return send_from_directory(PUBLIC_DIR, "index.html")
    return send_from_directory(BASE_DIR, "index.html")


@app.route("/api/status")
def api_status():
    return jsonify(get_status_payload())


@app.route("/api/console/clear", methods=["POST"])
def api_console_clear():
    with state_lock:
        console_history.clear()
    socketio.emit("console_history", [])
    return jsonify({"success": True})


@app.route("/api/files")
def api_files():
    try:
        rel_dir = request.args.get("dir", "")
        target_dir = resolve_safe_path(rel_dir)
        if not os.path.exists(target_dir):
            return jsonify({"files": []})

        entries = []
        for name in os.listdir(target_dir):
            if name == ".venv":
                continue
            full = os.path.join(target_dir, name)
            is_dir = os.path.isdir(full)
            stat = os.stat(full)
            entries.append({
                "name": name,
                "isDirectory": is_dir,
                "size": None if is_dir else stat.st_size,
                "modified": datetime.fromtimestamp(stat.st_mtime).isoformat(),
            })

        entries.sort(key=lambda x: (not x["isDirectory"], x["name"].lower()))
        return jsonify({"files": entries})
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400


@app.route("/api/file-content", methods=["GET", "POST"])
def api_file_content():
    try:
        if request.method == "GET":
            rel_path = request.args.get("path", "")
            target = resolve_safe_path(rel_path)
            with open(target, "r", encoding="utf-8", errors="replace") as f:
                return jsonify({"content": f.read()})

        data = request.get_json(force=True, silent=True) or {}
        rel_path = data.get("path", "")
        content = data.get("content", "")
        target = resolve_safe_path(rel_path)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "w", encoding="utf-8") as f:
            f.write(content)
        return jsonify({"success": True})
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400


@app.route("/api/folder", methods=["POST"])
def api_folder():
    try:
        data = request.get_json(force=True, silent=True) or {}
        target = resolve_safe_path(data.get("path", ""))
        os.makedirs(target, exist_ok=True)
        return jsonify({"success": True})
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400


@app.route("/api/upload", methods=["POST"])
def api_upload():
    try:
        rel_dir = request.args.get("dir", "")
        target_dir = resolve_safe_path(rel_dir)
        os.makedirs(target_dir, exist_ok=True)
        files = request.files.getlist("files")
        saved = 0
        for f in files:
            safe_name = os.path.basename(f.filename or "")
            if not safe_name:
                continue
            f.save(os.path.join(target_dir, safe_name))
            saved += 1
        return jsonify({"success": True, "count": saved})
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400


@app.route("/api/delete", methods=["DELETE"])
def api_delete():
    try:
        rel_path = request.args.get("path", "")
        target = resolve_safe_path(rel_path)
        if target == os.path.realpath(WORKSPACE_DIR):
            raise ValueError("Cannot delete root workspace")
        if os.path.isdir(target) and not os.path.islink(target):
            shutil.rmtree(target)
        else:
            os.remove(target)
        return jsonify({"success": True})
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400


@app.route("/api/power", methods=["POST"])
def api_power():
    global startup_file, startup_args, auto_restart_on_crash
    data = request.get_json(force=True, silent=True) or {}
    action = (data.get("action") or "").strip().lower()
    new_file = (data.get("file") or "").strip()
    new_args = data.get("args")

    with proc_lock:
        if new_file:
            startup_file = new_file
        if new_args is not None:
            startup_args = str(new_args).strip()
        if "autoRestart" in data:
            auto_restart_on_crash = bool(data["autoRestart"])

    if action == "start":
        res = start_bot(_reset_crash_counter=True)
        return jsonify({"success": res.get("ok", True), **res, **get_status_payload()})
    if action == "stop":
        res = stop_bot()
        return jsonify({"success": True, **res, **get_status_payload()})
    if action == "restart":
        res = stop_bot(after_stop=lambda: start_bot(_reset_crash_counter=True))
        return jsonify({"success": True, **res, **get_status_payload()})
    if action == "install":
        install_workspace_deps(data.get("packages"))
        return jsonify({"success": True, **get_status_payload()})

    return jsonify({"success": False, "error": "Unknown action"}), 400


@socketio.on("connect")
def on_connect():
    with state_lock:
        history_copy = list(console_history)
    socketio.emit("console_history", history_copy)
    emit_status()


@socketio.on("console_command")
def on_console_command(cmd):
    cmd = (cmd or "").strip()
    if not cmd:
        return
    emit_log(f"$ {cmd}\n", "system")

    with proc_lock:
        proc = bot_proc if is_proc_running(bot_proc) else None

    if proc is not None and proc.stdin and not proc.stdin.closed and not re.match(r"^(pip|python3?|ls|cat|pwd|rm|mkdir)\b", cmd):
        try:
            proc.stdin.write(cmd + "\n")
            proc.stdin.flush()
            return
        except Exception:
            pass

    def _run_cmd():
        p = subprocess.Popen(
            cmd,
            cwd=WORKSPACE_DIR,
            shell=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=build_child_env(),
        )
        out, err = p.communicate()
        if out:
            emit_log(out, "stdout")
        if err:
            emit_log(err, "stderr")

    threading.Thread(target=_run_cmd, daemon=True).start()


threading.Thread(target=telemetry_loop, daemon=True).start()
if os.path.exists(resolve_safe_path(startup_file)):
    start_bot(_reset_crash_counter=True)

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 3000))
    socketio.run(app, host="0.0.0.0", port=port)
