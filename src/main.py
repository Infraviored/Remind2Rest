import os
import sys
import json
import time
import socket
import logging
import signal
import platform
import subprocess
import threading
from datetime import datetime
from apscheduler.schedulers.background import BackgroundScheduler
from logging.handlers import RotatingFileHandler

from src.config import CONFIG_PATH, LOG_PATH, SOCKET_FAMILY, ADDR, VERSION, load_config
from src.library import LIBRARY
from src.conference import detector as conference
from src.ipc import create_server_socket, cleanup_socket
from src.scheduler import schedule_reminders, get_current_status, launch_reminder, pause, resume, prewarm, snooze, report_drink, report_rating, emit, start_activity, activity, trigger_fields, trigger_server

# Determine root script directory
script_dir = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))

def setup_logging():
    os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
    handler = RotatingFileHandler(
        LOG_PATH,
        maxBytes=1024 * 1024,  # 1MB per file
        backupCount=3,  # Keep 3 backup files
        encoding="utf-8",
    )
    handler.setFormatter(logging.Formatter("%(asctime)s - %(levelname)s - %(message)s"))
    logging.getLogger().setLevel(logging.INFO)
    logging.getLogger().addHandler(handler)
    # A missed 1 s tick after sleep or a busy moment is harmless; apscheduler would log each one.
    logging.getLogger("apscheduler").setLevel(logging.ERROR)

def main():
    setup_logging()
    logging.info(f"Remind2Rest daemon starting up (pid {os.getpid()}, Python {platform.python_version()}, "
                 f"{platform.system()} {platform.release()}, {sys.executable})")

    scheduler = BackgroundScheduler()
    scheduler.start()

    try:
        s = create_server_socket()
    except Exception as e:
        if os.name == "nt" and getattr(e, "winerror", None) in (10013, 10048):
            logging.info(f"Another Remind2Rest daemon already listens on {ADDR}; this one exits.")
        else:
            logging.error(f"Failed to create server socket: {e}. Exiting.")
        scheduler.shutdown()
        return

    tray = None
    try:
        config = load_config()
        if config is None:
            logging.error("Error loading configuration. Exiting.")
            s.close()
            cleanup_socket()
            return

        logging.info("Remind2Rest daemon started successfully")
        start_activity()
        schedule_reminders(scheduler, config)
        emit("daemon", state="started", version=VERSION, **trigger_fields())

        stop = threading.Event()
        # systemd stops the service with SIGTERM: leave the loop like QUIT, so the shutdown below runs
        # (log line, "daemon stopped" event, activity count saved).
        signal.signal(signal.SIGTERM, lambda *_: stop.set())
        if os.name == "nt":
            try:
                from src.tray_win import start_tray
                tray = start_tray(on_quit=stop.set)
            except Exception as e:
                logging.error(f"Tray icon not available: {e}")

        notifications_script = os.path.join(script_dir, "notifications.py")

        while not stop.is_set():
            try:
                conn, _ = s.accept()
                with conn:
                    conn.settimeout(1.0)
                    try:
                        data = conn.recv(4096)
                    except (socket.timeout, BlockingIOError):
                        continue
                    if not data:
                        continue
                    try:
                        command = data.decode()
                        # Try to parse as JSON for custom reminders
                        try:
                            cmd_obj = json.loads(command)
                            if isinstance(cmd_obj, dict) and cmd_obj.get("action") == "custom_reminder":
                                message = cmd_obj.get("message", "Reminder!")
                                flashing = bool(cmd_obj.get("flashing", False))
                                duration = int(cmd_obj.get("duration", 0))
                                cancel_key = cmd_obj.get("cancel_key", "Escape")
                                flashing_freq = int(cmd_obj.get("flashing_freq", 2))
                                initial_color = cmd_obj.get("initial_color", "black")
                                fontsize = int(cmd_obj.get("fontsize", 60))
                                cmd = [
                                    sys.executable,
                                    notifications_script,
                                    "custom",
                                    "--message", message,
                                    "--duration", str(duration),
                                    "--cancel-key", cancel_key,
                                    "--freq", str(flashing_freq),
                                    "--color", initial_color,
                                    "--fontsize", str(fontsize)
                                ]
                                if flashing:
                                    cmd.append("--flashing")
                                subprocess.Popen(cmd)
                                conn.sendall(b"OK")
                                continue
                        except Exception:
                            pass
                        
                        if command == "RELOAD":
                            config = load_config()
                            schedule_reminders(scheduler, config)
                            conn.sendall(b"OK")
                        elif command == "STATUS":
                            conn.sendall(json.dumps(get_current_status()).encode())
                        elif command.startswith("PAUSE "):
                            parts = command.split()
                            if len(parts) != 2:
                                conn.sendall(b"ERR invalid PAUSE syntax")
                            else:
                                try:
                                    minutes = int(parts[1])
                                    if minutes <= 0:
                                        conn.sendall(b"ERR PAUSE minutes must be positive")
                                    else:
                                        pause(minutes)
                                        conn.sendall(b"OK")
                                except ValueError:
                                    conn.sendall(b"ERR PAUSE minutes must be an integer")
                        elif command == "CONFERENCE":
                            conn.sendall(json.dumps(conference.state()).encode())
                        elif command.startswith("SCREENSHARE "):
                            # The GNOME extension's view of screen sharing, resent every 5 s.
                            state = command.split(maxsplit=1)[1].strip()
                            if state not in ("on", "off"):
                                conn.sendall(b"ERR SCREENSHARE takes on or off")
                            else:
                                conference.report_screenshare(state == "on")
                                conn.sendall(b"OK")
                        elif command == "QUIT":
                            logging.info("QUIT received; shutting down")
                            conn.sendall(b"OK")
                            stop.set()
                        elif command == "PREWARM":
                            prewarm()
                            conn.sendall(b"OK")
                        elif command == "RESUME":
                            resume()
                            conn.sendall(b"OK")
                        elif command.startswith("DRINK "):
                            # DRINK <kind> <ml>: the water page logged a drink; passed on to the webhook.
                            parts = command.split()
                            try:
                                if len(parts) != 3:
                                    raise ValueError("DRINK takes a kind and an amount in ml")
                                report_drink(parts[1], int(parts[2]))
                                conn.sendall(b"OK")
                            except ValueError as e:
                                conn.sendall(f"ERR {e}".encode())
                        elif command.startswith("RATING "):
                            # RATING <1-5>: the posture page saved a rating; passed on to the webhook.
                            parts = command.split()
                            try:
                                if len(parts) != 2:
                                    raise ValueError("RATING takes a number from 1 to 5")
                                report_rating(int(parts[1]))
                                conn.sendall(b"OK")
                            except ValueError as e:
                                conn.sendall(f"ERR {e}".encode())
                        elif command.startswith("SNOOZE "):
                            # SNOOZE <type>: Later on a reminder page; the reply names the minutes until
                            # it is shown again (snooze, or its next regular time when it drops out).
                            module = command.split(maxsplit=1)[1].strip()
                            if module not in LIBRARY:
                                conn.sendall(b"ERR unknown reminder module")
                            else:
                                conn.sendall(f"OK {snooze(module):.0f}".encode())
                        elif command.startswith("TRIGGER "):
                            # TRIGGER <type> [<settings json>]; the settings window sends unsaved settings.
                            parts = command.split(maxsplit=2)
                            if len(parts) < 2:
                                conn.sendall(b"ERR invalid TRIGGER syntax")
                            elif parts[1] not in LIBRARY:
                                conn.sendall(b"ERR unknown reminder module")
                            else:
                                module = parts[1]
                                settings = json.loads(parts[2]) if len(parts) == 3 else (config or {}).get(module, {})
                                result = launch_reminder(module, settings)
                                conn.sendall(f"OK {result}".encode())
                        else:
                            conn.sendall(b"ERR unknown command")
                    except Exception as e:
                        logging.error(f"Error handling connection: {e}")
                        try:
                            conn.sendall(f"ERR {e}".encode())
                        except Exception:
                            pass
            except BlockingIOError:
                pass
            except Exception as e:
                logging.error(f"Error in main loop: {str(e)}")

            time.sleep(0.1)
        logging.info("Remind2Rest daemon stopped")
        trigger_server.stop()
        scheduler.shutdown(wait=True)
        activity.tick()
        activity.save()
        task = emit("daemon", state="stopped", version=VERSION)
        if task is not None:
            task.join(timeout=3)
    finally:
        if tray:
            tray.stop()
        if scheduler.running:
            scheduler.shutdown(wait=False)
        s.close()
        cleanup_socket()

if __name__ == "__main__":
    main()
