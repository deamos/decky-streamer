import os
import sys
import traceback
import subprocess
import signal
import time
import json
from pathlib import Path
from urllib.parse import urlparse
from settings import SettingsManager
import decky_plugin
import logging
from logging.handlers import RotatingFileHandler

# Get environment variable
settingsDir = os.environ["DECKY_PLUGIN_SETTINGS_DIR"]

import asyncio

DEPSPATH = Path(decky_plugin.DECKY_PLUGIN_DIR) / "bin"
if not DEPSPATH.exists():
    DEPSPATH = Path(decky_plugin.DECKY_PLUGIN_DIR) / "backend/out"
GSTPLUGINSPATH = DEPSPATH / "gstreamer-1.0"

# Log file paths
LOG_DIR = Path(decky_plugin.DECKY_PLUGIN_LOG_DIR)
std_out_file_path = LOG_DIR / "decky-streamer-std-out.log"
std_err_file_path = LOG_DIR / "decky-streamer-std-err.log"

# Max log file sizes (in bytes)
MAX_LOG_SIZE = 1 * 1024 * 1024  # 1 MB for main log
MAX_STD_LOG_SIZE = 512 * 1024   # 512 KB for stdout/stderr

# Truncate stdout/stderr files if they exist and are too large
def truncate_if_large(file_path, max_size):
    try:
        if file_path.exists() and file_path.stat().st_size > max_size:
            # Keep the last portion of the file
            with open(file_path, 'rb') as f:
                f.seek(-max_size // 2, 2)  # Seek to last half of max size
                content = f.read()
            with open(file_path, 'wb') as f:
                f.write(b"... [truncated] ...\n")
                f.write(content)
    except Exception:
        pass

truncate_if_large(std_out_file_path, MAX_STD_LOG_SIZE)
truncate_if_large(std_err_file_path, MAX_STD_LOG_SIZE)

std_out_file = open(std_out_file_path, "a")  # Append mode
std_err_file = open(std_err_file_path, "a")  # Append mode

# Setup logger with size-based rotation
logger = decky_plugin.logger
log_file = LOG_DIR / "decky-streamer.log"
log_file_handler = RotatingFileHandler(
    log_file, 
    maxBytes=MAX_LOG_SIZE, 
    backupCount=2
)
log_file_handler.setFormatter(logging.Formatter("%(asctime)s - %(levelname)s - %(message)s"))
logger.handlers.clear()
logger.addHandler(log_file_handler)
logger.setLevel(logging.INFO)


def _ensure_std_log_files():
    """Ensure stdout/stderr log file handles and logger handler are open (e.g. if re-initialized after unload)."""
    global std_out_file, std_err_file, log_file_handler
    if std_out_file is None or std_out_file.closed:
        truncate_if_large(std_out_file_path, MAX_STD_LOG_SIZE)
        std_out_file = open(std_out_file_path, "a")
    if std_err_file is None or std_err_file.closed:
        truncate_if_large(std_err_file_path, MAX_STD_LOG_SIZE)
        std_err_file = open(std_err_file_path, "a")
    if not logger.handlers:
        log_file_handler = RotatingFileHandler(
            log_file,
            maxBytes=MAX_LOG_SIZE,
            backupCount=2
        )
        log_file_handler.setFormatter(logging.Formatter("%(asctime)s - %(levelname)s - %(message)s"))
        logger.addHandler(log_file_handler)


def _close_log_files():
    """Close open log file handles on plugin unload."""
    global std_out_file, std_err_file
    for handle in (std_out_file, std_err_file):
        try:
            if handle is not None and not handle.closed:
                handle.close()
        except Exception:
            pass
    try:
        logger.removeHandler(log_file_handler)
        log_file_handler.close()
    except Exception:
        pass

try:
    sys.path = [str(DEPSPATH / "psutil")] + sys.path
    import psutil
    logger.info("Successfully loaded psutil")
except Exception:
    logger.info(traceback.format_exc())


def find_gst_processes():
    pids = []
    for child in psutil.process_iter():
        try:
            cmdline = " ".join(child.cmdline())
            if "gst-launch-1.0" in cmdline and "Decky-Streaming-Sink" in cmdline:
                pids.append(child.pid)
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            pass
    return pids


def in_gamemode():
    for child in psutil.process_iter():
        try:
            if "gamescope-session" in " ".join(child.cmdline()):
                return True
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            pass
    return False


def get_pulse_env():
    env = os.environ.copy()
    env.pop("LD_LIBRARY_PATH", None)
    env.pop("LD_PRELOAD", None)

    runtime_dir = None
    decky_user = getattr(decky_plugin, "DECKY_USER", None) or os.environ.get("USER")
    if decky_user:
        try:
            import pwd
            uid = pwd.getpwnam(decky_user).pw_uid
            cand = f"/run/user/{uid}"
            if os.path.exists(cand):
                runtime_dir = cand
        except Exception:
            pass

    if not runtime_dir:
        cand = os.environ.get("XDG_RUNTIME_DIR")
        if cand and os.path.exists(cand):
            runtime_dir = cand

    if not runtime_dir and os.path.exists("/run/user"):
        try:
            uids = [d for d in os.listdir("/run/user") if d.isdigit()]
            if "1000" in uids and os.path.exists("/run/user/1000"):
                runtime_dir = "/run/user/1000"
            elif uids:
                uids.sort(key=int)
                runtime_dir = f"/run/user/{uids[0]}"
        except Exception:
            pass

    if not runtime_dir:
        runtime_dir = "/run/user/1000"

    env["XDG_RUNTIME_DIR"] = runtime_dir

    pulse_socket = os.path.join(runtime_dir, "pulse", "native")
    if os.path.exists(pulse_socket):
        env["PULSE_SERVER"] = f"unix:{pulse_socket}"
    else:
        env["PULSE_SERVER"] = f"unix:{runtime_dir}/pulse/native"

    return env


def get_cmd_output(cmd, log=True):
    if log:
        logger.debug(f"Command: {cmd}")
    env = get_pulse_env()
    result = subprocess.run(cmd, shell=True, capture_output=True, text=True, env=env)
    if result.returncode != 0:
        # If pulse failed with explicit PULSE_SERVER, try fallback without PULSE_SERVER override
        if "PULSE_SERVER" in env and ("pulse" in cmd or "pactl" in cmd):
            fallback_env = env.copy()
            fallback_env.pop("PULSE_SERVER", None)
            res2 = subprocess.run(cmd, shell=True, capture_output=True, text=True, env=fallback_env)
            if res2.returncode == 0:
                return res2.stdout.strip()
        if log:
            logger.debug(f"Command failed ({result.returncode}): {result.stderr.strip()}")
        return ""
    return result.stdout.strip()


def unload_pa_modules(search_string):
    output = get_cmd_output(f"pactl list short modules | grep '{search_string}' | awk '{{print $1}}'", log=False)
    if not output:
        return
    module_list = [m.strip() for m in output.split("\n") if m.strip()]
    for module_id in module_list:
        get_cmd_output(f"pactl unload-module {module_id}")


# Streaming platform presets
PLATFORM_URLS = {
    "twitch": "rtmp://ingest.global-contribute.live-video.net/app",
    "youtube": "rtmp://a.rtmp.youtube.com/live2",
    "kick": "rtmp://fa723fc1b171.global-contribute.live-video.net/app",
    "facebook": "rtmps://live-api-s.facebook.com:443/rtmp",
    "custom": ""
}

# Resolution presets (width, height)
RESOLUTION_PRESETS = {
    "720p": {"width": 1280, "height": 720},
    "800p": {"width": 1280, "height": 800},  # Steam Deck native
    "1080p": {"width": 1920, "height": 1080},
    "1200p": {"width": 1920, "height": 1200},  # 1920x1200 (16:10)
    "native": {"width": 0, "height": 0}  # 0 means no scaling
}


def build_rtmp_url(platform, custom_url, stream_key):
    """Build the full RTMP URL with stream key"""
    if platform == "custom":
        url = custom_url.strip() if custom_url else ""
    else:
        url = PLATFORM_URLS.get(platform, "")
    
    url = url.rstrip('/')
    stream_key = stream_key.strip() if stream_key else ""
    if stream_key:
        return f"{url}/{stream_key}"
    return url


def _sanitize_rtmp_url(url: str):
    """Return a safe diagnostic view of RTMP URL (no key/token values)."""
    if not url:
        return {"raw": "", "scheme": "", "host": "", "path_preview": "", "path_depth": 0}
    parsed = urlparse(url)
    path_parts = [p for p in parsed.path.split("/") if p]
    preview_parts = path_parts[:2]
    preview = "/".join(preview_parts)
    if len(path_parts) > 2:
        preview += "/..."
    return {
        "raw": f"{parsed.scheme}://{parsed.netloc}",
        "scheme": parsed.scheme,
        "host": parsed.netloc,
        "path_preview": preview,
        "path_depth": len(path_parts),
    }


def _tail_text(path: Path, line_count: int = 40):
    """Read a small tail chunk from a log file."""
    try:
        if not path.exists():
            return ""
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            end = f.tell()
            read_size = min(end, 32768)
            f.seek(end - read_size)
            data = f.read().decode("utf-8", errors="ignore")
        lines = data.splitlines()
        return "\n".join(lines[-line_count:])
    except Exception:
        return ""


def _is_pipewire_paused_failure(stderr_tail: str, capture_backend: str = "pipewire"):
    if not stderr_tail or capture_backend != "pipewire":
        return False
    return "failed to set pipeline to paused" in stderr_tail.lower()


def _is_pipewire_stream_error(stderr_tail: str, capture_backend: str = "pipewire"):
    if not stderr_tail:
        return False
    s = stderr_tail.lower()
    if "gstpipewiresrc" in s and ("reason error (-5)" in s or "reason not-negotiated (-4)" in s):
        return True
    if _is_pipewire_paused_failure(stderr_tail, capture_backend):
        return True
    return False


def _has_pipewire_video_source() -> bool:
    """Return False only if pw-dump succeeds and confirms no Video/Source node exists in PipeWire."""
    try:
        env = get_pulse_env()
        res = subprocess.run(
            ["pw-dump"],
            env=env,
            capture_output=True,
            text=True,
            timeout=3,
        )
        if res.returncode != 0 or not res.stdout.strip():
            return True
        return "Video/Source" in res.stdout
    except Exception:
        return True


RTMP_MISSING_MESSAGE = (
    "RTMP plugin not available (missing librtmp). "
    "On SteamOS: open Konsole and run: sudo steamos-readonly disable && sudo pacman -S rtmpdump && sudo steamos-readonly enable"
)


GST_REGISTRY_PATH = LOG_DIR / "gst-registry.bin"


def _system_gst_paths():
    """Return (sys_lib_dirs, sys_plugin_dirs) for 64-bit host GStreamer before falling back to bundled bin."""
    # On Fedora/Bazzite x86_64, /usr/lib64 (64-bit) and /usr/lib (32-bit i686) are separate directories.
    # On SteamOS/Arch x86_64, /usr/lib64 is a symlink to /usr/lib.
    if (
        os.path.isdir("/usr/lib64/gstreamer-1.0")
        and os.path.realpath("/usr/lib64") != os.path.realpath("/usr/lib")
    ):
        return ["/usr/lib64"], ["/usr/lib64/gstreamer-1.0"]

    lib_dirs = []
    plugin_dirs = []
    for lib_cand, plug_cand in (
        ("/usr/lib", "/usr/lib/gstreamer-1.0"),
        ("/usr/lib64", "/usr/lib64/gstreamer-1.0"),
        ("/usr/lib/x86_64-linux-gnu", "/usr/lib/x86_64-linux-gnu/gstreamer-1.0"),
    ):
        if os.path.isdir(plug_cand):
            real_lib = os.path.realpath(lib_cand)
            if real_lib not in [os.path.realpath(d) for d in lib_dirs]:
                lib_dirs.append(lib_cand)
            real_plug = os.path.realpath(plug_cand)
            if real_plug not in [os.path.realpath(d) for d in plugin_dirs]:
                plugin_dirs.append(plug_cand)
    if not lib_dirs:
        lib_dirs = ["/usr/lib"]
    if not plugin_dirs:
        plugin_dirs = ["/usr/lib/gstreamer-1.0"]
    return lib_dirs, plugin_dirs


def _streaming_env():
    """Build env for GStreamer subprocess: prefer 64-bit system libs/plugins, fall back to plugin's bundled bin."""
    env = os.environ.copy()
    env.pop("LD_PRELOAD", None)
    # Put host 64-bit lib/plugin paths first (/usr/lib64 on Bazzite/Fedora, /usr/lib on SteamOS/Arch)
    # so system GStreamer plugins use matching system libs, then DEPSPATH/GSTPLUGINSPATH as fallback
    # for bundled librtmp.so.1, nettle/hogweed, and libfdk-aac/faac when missing on host.
    # Do not inherit Decky's PyInstaller LD_LIBRARY_PATH (/tmp/_MEI...), which can conflict with system libraries.
    sys_lib_dirs, sys_plugin_dirs = _system_gst_paths()
    env["LD_LIBRARY_PATH"] = ":".join(sys_lib_dirs + [str(DEPSPATH)])
    env["GST_PLUGIN_PATH"] = ":".join(sys_plugin_dirs + [str(GSTPLUGINSPATH)])
    env["GST_PLUGIN_SYSTEM_PATH"] = ":".join(sys_plugin_dirs)
    env["GST_REGISTRY"] = str(GST_REGISTRY_PATH)
    return env


def _reset_gst_registry_cache():
    """Remove cached GStreamer plugin registry and in-memory inspect cache so blacklisted plugins are re-scanned."""
    _GST_INSPECT_CACHE.clear()
    try:
        if GST_REGISTRY_PATH.exists():
            GST_REGISTRY_PATH.unlink()
    except Exception as e:
        logger.debug(f"Could not remove GST_REGISTRY cache {GST_REGISTRY_PATH}: {e}")


def _check_rtmpsink_available():
    """Return True if GStreamer rtmpsink element is available (librtmp loaded)."""
    return bool(_get_rtmp_sink_element())


def _get_rtmp_sink_element():
    """Return the available RTMP sink element ('rtmpsink' preferred, 'rtmp2sink' fallback), or '' if neither is available."""
    env = _streaming_env()
    for attempt in range(2):
        result = subprocess.run(
            ["gst-inspect-1.0", "rtmpsink"],
            env=env,
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.returncode == 0:
            _GST_INSPECT_CACHE["rtmpsink"] = result.stdout
            return "rtmpsink"
        if attempt == 0:
            stderr_msg = (result.stderr or "").strip()
            if stderr_msg:
                logger.warning(f"gst-inspect-1.0 rtmpsink failed (attempt 1), resetting registry cache: {stderr_msg[:500]}")
            _reset_gst_registry_cache()

    # Fall back to rtmp2sink (from libgstrtmp2.so, which does not depend on external librtmp/nettle)
    if _gst_has_element("rtmp2sink"):
        logger.warning("rtmpsink unavailable; falling back to rtmp2sink")
        return "rtmp2sink"

    return ""


def _get_aac_encoder_element():
    """Return the first available AAC encoder element (avenc_aac, fdkaacenc, faac, voaacenc)."""
    candidates = ("avenc_aac", "fdkaacenc", "faac", "voaacenc")
    for attempt in range(2):
        for elem in candidates:
            if _gst_has_element(elem):
                return elem
        if attempt == 0:
            logger.warning("No AAC encoder found on first pass, resetting GStreamer registry cache")
            _reset_gst_registry_cache()
    logger.warning("No AAC encoder verified via gst-inspect-1.0; defaulting to fdkaacenc")
    return "fdkaacenc"


_GST_INSPECT_CACHE = {}


def _gst_inspect_output(element: str):
    """Return cached gst-inspect output for an element, or empty if unavailable."""
    if element in _GST_INSPECT_CACHE:
        return _GST_INSPECT_CACHE[element]
    env = _streaming_env()
    result = subprocess.run(
        ["gst-inspect-1.0", element],
        env=env,
        capture_output=True,
        text=True,
        timeout=5,
    )
    out = result.stdout if result.returncode == 0 else ""
    _GST_INSPECT_CACHE[element] = out
    return out


def _gst_has_element(element: str):
    return bool(_gst_inspect_output(element))


def _gst_element_has_property(element: str, prop: str):
    out = _gst_inspect_output(element)
    if not out:
        return False
    # gst-inspect uses "prop-name : Type" in the "Element Properties" section.
    needle = f"{prop} "
    for line in out.splitlines():
        if line.strip().startswith(needle) and ":" in line:
            return True
    return False


def _build_va_h264_encoder_opts(rate_mode: str, video_bitrate: int, keyint_frames: int, bframes: int, preset: str):
    """Build encoder options for gst-plugin-va's vah264enc, only setting properties exposed by the active VA driver."""
    opts = []
    if _gst_element_has_property("vah264enc", "rate-control"):
        opts.append(f"rate-control={rate_mode}")
    if _gst_element_has_property("vah264enc", "bitrate"):
        opts.append(f"bitrate={video_bitrate}")
    if rate_mode == "vbr" and _gst_element_has_property("vah264enc", "target-percentage"):
        opts.append("target-percentage=75")
    if _gst_element_has_property("vah264enc", "key-int-max"):
        opts.append(f"key-int-max={keyint_frames}")
    if bframes > 0 and _gst_element_has_property("vah264enc", "b-frames"):
        opts.append(f"b-frames={bframes}")
    preset_usage_map = {
        "ultrafast": 7,
        "superfast": 7,
        "veryfast": 4,
        "faster": 4,
        "fast": 2,
        "medium": 1,
    }
    if preset in preset_usage_map and _gst_element_has_property("vah264enc", "target-usage"):
        opts.append(f"target-usage={preset_usage_map[preset]}")
    return " ".join(opts)


def _build_pipewire_source():
    """Build pipewiresrc element string with SystemMemory capsfilter and stability properties for PipeWire 1.6+."""
    props = ["do-timestamp=true"]
    for prop, val in (
        ("always-copy", "true"),
        ("use-bufferpool", "false"),
        ("min-buffers", "8"),
        ("keepalive-time", "100"),
        ("resend-last", "true"),
    ):
        if _gst_element_has_property("pipewiresrc", prop):
            props.append(f"{prop}={val}")
    # Follow pipewiresrc immediately with video/x-raw (SystemMemory) so GStreamer 1.28 videoconvert
    # does not negotiate unmappable tiled DMA_DRM (memory:DMABuf) GPU buffers with Gamescope.
    return f"pipewiresrc {' '.join(props)} ! video/x-raw"


def _get_target_resolution(resolution):
    """Return explicit (width, height) for the stream so downstream encoders never face mid-stream resolution changes."""
    preset = RESOLUTION_PRESETS.get(resolution, RESOLUTION_PRESETS["720p"])
    if preset["width"] > 0 and preset["height"] > 0:
        return preset["width"], preset["height"]
    detected = detect_display_resolution()
    w = int(detected.get("width") or 1280)
    h = int(detected.get("height") or 800)
    return w, h


def _has_x_client_on_display(display: str) -> bool:
    """Return True if an X11 client process (other than Xwayland/Xorg) is attached to the given DISPLAY."""
    try:
        for proc in psutil.process_iter(["name"]):
            try:
                name = (proc.info.get("name") or "").lower()
                if not name or "xwayland" in name or name == "xorg":
                    continue
                p_env = proc.environ()
                if p_env.get("DISPLAY") == display:
                    return True
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                continue
    except Exception:
        pass
    return False


def get_video_scale_caps(resolution):
    """Get the video scaling caps filter based on resolution preset"""
    w, h = _get_target_resolution(resolution)
    return f"video/x-raw,format=NV12,width={w},height={h},colorimetry=bt709"


def detect_display_resolution():
    """Detect the current display resolution using xrandr"""
    # Try displays in order: :0 (works when docked), :1 (game display in handheld)
    displays_to_try = [":0", ":1"]
    
    for display in displays_to_try:
        try:
            env = os.environ.copy()
            env.pop('LD_LIBRARY_PATH', None)
            env.pop('LD_PRELOAD', None)
            env['DISPLAY'] = display
            
            # Try xrandr first
            result = subprocess.run(
                "xrandr | grep '*' | awk '{print $1}'",
                shell=True, capture_output=True, text=True, env=env
            )
            if result.returncode == 0 and result.stdout.strip():
                # Parse resolution like "1280x800"
                res = result.stdout.strip().split('\n')[0]
                if 'x' in res:
                    width, height = res.split('x')
                    return {"width": int(width), "height": int(height), "display": display}
            
            # Fallback to xdpyinfo
            result = subprocess.run(
                "xdpyinfo | grep dimensions | awk '{print $2}'",
                shell=True, capture_output=True, text=True, env=env
            )
            if result.returncode == 0 and result.stdout.strip():
                res = result.stdout.strip()
                if 'x' in res:
                    width, height = res.split('x')
                    return {"width": int(width), "height": int(height), "display": display}
        except Exception as e:
            logger.debug(f"Could not detect display resolution on {display}: {e}")
    
    # Default to Steam Deck native
    return {"width": 1280, "height": 800, "display": "default"}


class Plugin:
    _streaming_process = None
    _platform: str = "twitch"  # twitch, youtube, kick, facebook, custom

    @staticmethod
    def _friendly_error_from_stderr(stderr_content):
        """Parse GStreamer stderr and return a short user-facing message for known issues."""
        if not stderr_content:
            return ""
        s = stderr_content.lower()
        if ("rtmpsink" in s and ("no element" in s or "erroneous pipeline" in s)) or "librtmp" in s or "libgstrtmp" in s:
            return RTMP_MISSING_MESSAGE
        return ""
    _rtmpUrl: str = ""
    _customRtmpUrl: str = ""
    _streamKey: str = ""
    _videoBitrate: int = 4500  # kbps - good for 720p60
    _audioBitrate: int = 160  # kbps
    _resolution: str = "720p"  # 720p, 1080p
    _framerate: int = 60
    _keyframeInterval: int = 2  # Keyframe interval in seconds (2s per Twitch guidelines)
    _bframes: int = 0  # 0 = use encoder default, otherwise specific value (0-3)
    _micEnabled: bool = False
    _micGain: float = 13.0
    _noiseReductionPercent: int = 50
    _micSource: str = "default"
    _profiles: list = []
    _activeProfileId: str = ""
    _rateControl: str = "cbr"  # cbr | vbr
    _encoderPreset: str = "veryfast"  # ultrafast, superfast, veryfast, faster, fast, medium
    _deckySinkModuleName: str = "Decky-Streaming-Sink"
    _echoCancelledAudioName: str = "Echo-Cancelled-Audio"
    _echoCancelledMicName: str = "Echo-Cancelled-Mic"
    _optional_denoise_binary_path = None  # resolved at runtime in _resolve_denoise_path
    _legacy_denoise_binary_path = decky_plugin.DECKY_USER_HOME + "/homebrew/data/decky-streamer/librnnoise_ladspa.so"
    _bundled_denoise_binary_path = str(DEPSPATH / "librnnoise_ladspa.so")
    _watchdog_task = None
    _stream_lock = None
    _wakeup_count = 1
    _settings = None
    _stream_start_time = None
    _stream_error: bool = False
    _last_error_message: str = ""
    _stream_session_id: str = ""
    _stderr_last_mtime: float = 0.0
    _health_process = None  # psutil.Process for the gst subprocess, reused so cpu_percent() has a baseline
    _watchdog_tick: int = 0
    _user_requested_stop: bool = False
    _recovery_pending: bool = False
    _capture_backend_preference: str = "pipewire"  # pipewire | ximagesrc
    _recovery_attempts: int = 0
    _reconnect_active: bool = False
    _reconnect_started_at: float = 0.0
    _reconnect_next_attempt_at: float = 0.0
    _reconnect_attempts: int = 0
    _reconnect_grace_seconds: int = 90
    _rtmp_disconnect_streak: int = 0
    _last_rtmp_disconnect_at: float = 0.0
    _force_software_encoder: bool = False
    _effective_fps_override: int = 0
    

    async def get_wakeup_count(self):
        return self._wakeup_count

    async def set_wakeup_count(self, new_count):
        self._wakeup_count = new_count

    def _get_stream_lock(self):
        if self._stream_lock is None:
            self._stream_lock = asyncio.Lock()
        return self._stream_lock

    async def clear_rogue_gst_processes(self):
        gst_pids = find_gst_processes()
        curr_pid = self._streaming_process.pid if self._streaming_process is not None else None
        curr_pgid = None
        if curr_pid is not None:
            try:
                curr_pgid = os.getpgid(curr_pid)
            except (ProcessLookupError, OSError):
                curr_pgid = None
        for pid in gst_pids:
            if pid == curr_pid:
                continue
            if curr_pgid is not None:
                try:
                    if os.getpgid(pid) == curr_pgid:
                        continue
                except (ProcessLookupError, OSError):
                    continue
            logger.info(f"Killing rogue process {pid}")
            try:
                os.kill(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                pass

    def _clear_reconnect_state(self):
        self._reconnect_active = False
        self._reconnect_started_at = 0.0
        self._reconnect_next_attempt_at = 0.0
        self._reconnect_attempts = 0

    def _schedule_reconnect(self, reason: str, force_delay: int = None):
        now = time.time()
        if not self._reconnect_active:
            self._reconnect_active = True
            self._reconnect_started_at = now
            self._reconnect_attempts = 0

        elapsed = now - self._reconnect_started_at
        if elapsed >= self._reconnect_grace_seconds:
            self._recovery_pending = False
            Plugin._clear_reconnect_state(self)
            self._stream_error = True
            self._last_error_message = (
                f"Stream could not recover after {self._reconnect_grace_seconds}s "
                f"(last reason: {reason})"
            )
            logger.error(
                f"[stream:{self._stream_session_id}] reconnect grace exceeded ({elapsed:.1f}s), giving up"
            )
            return False

        backoff_steps = [1, 2, 4, 8, 10]
        delay = force_delay if force_delay is not None else backoff_steps[min(self._reconnect_attempts, len(backoff_steps) - 1)]
        self._reconnect_attempts += 1
        self._reconnect_next_attempt_at = now + delay
        self._recovery_pending = True
        self._stream_error = False
        self._last_error_message = ""
        logger.warning(
            f"[stream:{self._stream_session_id}] scheduling reconnect attempt={self._reconnect_attempts} in {delay}s (reason: {reason})"
        )
        return True

    async def watchdog(self):
        logger.info("Watchdog started")
        while True:
            try:
                self._watchdog_tick += 1
                in_gm = in_gamemode()
                # For watchdog decisions, only treat an active gst process as "streaming".
                is_streaming = await Plugin.is_streaming(self, verbose=False, include_reconnect=False)
                
                # Stop streaming if we leave game mode
                if not in_gm and is_streaming:
                    logger.warn("Left gamemode but streaming was still running, stopping stream")
                    await Plugin.stop_streaming(self)
                    await Plugin.clear_rogue_gst_processes(self)
                
                if self._recovery_pending and not is_streaming:
                    now = time.time()
                    if now < self._reconnect_next_attempt_at:
                        await asyncio.sleep(1)
                        continue
                    logger.warning(
                        f"[stream:{self._stream_session_id}] recovery pending, restarting with backend={self._capture_backend_preference}"
                    )
                    self._recovery_pending = False
                    recovered = await Plugin.start_streaming(self)
                    if not recovered and self._reconnect_active:
                        Plugin._schedule_reconnect(self, "Reconnect attempt failed")
                    continue
                
                # Re-attach microphone if it was lost during streaming
                if is_streaming and self._micEnabled and (self._watchdog_tick % 5 == 0):
                    if not await Plugin.is_mic_attached(self):
                        logger.warning(f"[stream:{self._stream_session_id}] mic enabled but Echo-Cancelled module lost. Attempting re-attachment...")
                        await Plugin.attach_mic(self)

                # Check for process crash/exit (is_streaming already handles this, 
                # but we also want to check stderr for connection errors)
                if self._streaming_process is not None:
                    if (
                        self._stream_start_time is not None
                        and (time.time() - self._stream_start_time) >= 30
                        and (self._reconnect_active or self._recovery_attempts > 0)
                    ):
                        self._recovery_attempts = 0
                        Plugin._clear_reconnect_state(self)

                    # Periodically capture process health and stderr tail for postmortem diagnostics.
                    if self._watchdog_tick % 5 == 0:
                        try:
                            if self._health_process is None or self._health_process.pid != self._streaming_process.pid:
                                # cpu_percent(interval=None) measures since the previous call on the same object,
                                # so a new Process reads 0.0 once; later samples reuse it and report real usage.
                                self._health_process = psutil.Process(self._streaming_process.pid)
                                self._health_process.cpu_percent(interval=None)
                            proc = self._health_process
                            cpu_pct = proc.cpu_percent(interval=None)
                            rss_mb = round(proc.memory_info().rss / (1024 * 1024), 1)
                            logger.info(
                                f"[stream:{self._stream_session_id}] health pid={proc.pid} cpu={cpu_pct:.1f}% rss={rss_mb}MB"
                            )
                        except Exception as proc_err:
                            logger.debug(f"[stream:{self._stream_session_id}] health sample failed: {proc_err}")

                    try:
                        if std_err_file_path.exists():
                            mtime = std_err_file_path.stat().st_mtime
                            if mtime > self._stderr_last_mtime:
                                self._stderr_last_mtime = mtime
                                tail = _tail_text(std_err_file_path, line_count=12)
                                if tail:
                                    logger.info(
                                        f"[stream:{self._stream_session_id}] stderr tail update:\n{tail}"
                                    )
                    except Exception as e:
                        logger.debug(f"[stream:{self._stream_session_id}] Error checking stderr tail: {e}")
                    
            except Exception as e:
                logger.exception(f"Watchdog exception! {str(e)}")

            # Restart streaming on sleep wake up to resolve issues
            try:
                with open("/sys/power/wakeup_count", "r") as f:
                    wakeup_count = int(f.read().strip())
                prev_wakeup_count = await Plugin.get_wakeup_count(self)

                if wakeup_count > prev_wakeup_count + 1:
                    if await Plugin.is_streaming(self, verbose=False, include_reconnect=False):
                        await asyncio.sleep(1)
                        logger.warn("Wakeup from sleep detected, restarting stream")
                        await Plugin.stop_streaming(self)
                        await Plugin.start_streaming(self)
                    await Plugin.set_wakeup_count(self, wakeup_count)
            except Exception as e:
                logger.debug(f"Could not read wakeup_count: {e}")

            await asyncio.sleep(2)

    async def start_streaming(self):
        """Start the RTMP streaming process"""
        async with Plugin._get_stream_lock(self):
            return await Plugin._start_streaming_locked(self)

    async def _start_streaming_locked(self):
        """Internal start_streaming implementation; caller must hold _stream_lock."""
        try:
            logger.info("Starting stream")
            _ensure_std_log_files()
            self._user_requested_stop = False
            self._recovery_pending = False
            if not self._reconnect_active:
                self._capture_backend_preference = "pipewire"
                self._recovery_attempts = 0
                self._force_software_encoder = False
                self._effective_fps_override = 0
            
            # Clear any previous error state
            self._stream_error = False
            self._last_error_message = ""

            if await Plugin.is_streaming(self, include_reconnect=False):
                logger.info("Error: Already streaming")
                return False

            # Check for valid RTMP URL based on platform
            effective_url = build_rtmp_url(self._platform, self._customRtmpUrl, self._streamKey)
            if not effective_url or not self._streamKey:
                logger.error("No RTMP URL or stream key configured")
                return False

            await Plugin.clear_rogue_gst_processes(self)

            os.environ["XDG_RUNTIME_DIR"] = "/run/user/1000"
            os.environ["XDG_SESSION_TYPE"] = "wayland"
            os.environ["HOME"] = decky_plugin.DECKY_USER_HOME
            
            # Find the correct DISPLAY for gamescope
            # Gamescope typically creates :1 for the nested X server where games run,
            # but :1 has no windows (and captures black via ximagesrc) when no X11 game is running on :1.
            display_check = get_cmd_output("ls /tmp/.X11-unix/ 2>/dev/null")
            logger.info(f"Available X displays: {display_check}")
            
            displays_to_try = []
            if "X1" in display_check and _has_x_client_on_display(":1"):
                displays_to_try.append(":1")
            if "X0" in display_check:
                displays_to_try.append(":0")
            if "X1" in display_check and ":1" not in displays_to_try:
                displays_to_try.append(":1")
            if not displays_to_try:
                displays_to_try = [":0"]  # Default fallback
            
            logger.info(f"Will try displays in order: {displays_to_try}")
            
            display_to_use = displays_to_try[0]
            os.environ["DISPLAY"] = display_to_use
            logger.info(f"Using DISPLAY={display_to_use}")

            # Build the full RTMP URL
            rtmp_full_url = build_rtmp_url(self._platform, self._customRtmpUrl, self._streamKey)
            self._stream_session_id = str(int(time.time()))
            safe_url = _sanitize_rtmp_url(rtmp_full_url)
            safe_custom = _sanitize_rtmp_url(self._customRtmpUrl)
            stream_config = {
                "platform": self._platform,
                "resolution": self._resolution,
                "fps": self._framerate,
                "video_kbps": self._videoBitrate,
                "audio_kbps": self._audioBitrate,
                "keyframe_interval": self._keyframeInterval,
                "bframes": self._bframes,
                "mic_enabled": self._micEnabled,
                "stream_key_len": len(self._streamKey or ""),
                "custom_url": safe_custom,
                "effective_url": safe_url,
            }
            logger.info(
                f"[stream:{self._stream_session_id}] start config: {json.dumps(stream_config, sort_keys=True)}"
            )

            # Fail fast if neither rtmpsink nor rtmp2sink is available
            rtmp_sink = _get_rtmp_sink_element()
            if not rtmp_sink:
                logger.error("rtmpsink not available (librtmp missing)")
                self._stream_error = True
                self._last_error_message = RTMP_MISSING_MESSAGE
                return False

            # Get locked video scaling/format caps
            scale_caps = get_video_scale_caps(self._resolution)
            
            # Video bitrate in bits/second for GStreamer
            video_bitrate_bps = self._videoBitrate * 1000

            capture_backend = self._capture_backend_preference
            if capture_backend == "pipewire" and not _has_pipewire_video_source():
                logger.warning(
                    f"[stream:{self._stream_session_id}] No PipeWire Video/Source node found; falling back to ximagesrc"
                )
                capture_backend = "ximagesrc"
                self._capture_backend_preference = "ximagesrc"
            logger.info(f"Using {capture_backend} for video capture")
            
            env = _streaming_env()
            start_command = (
                f"GST_VAAPI_ALL_DRIVERS=1 GST_PLUGIN_PATH={env['GST_PLUGIN_PATH']} gst-launch-1.0 -e -vvv"
            )
            
            # Video pipeline using pipewiresrc (from working script)
            # Using rtmpsink (with rtmp2sink fallback), simpler vaapih264enc config
            
            requested_fps = self._framerate
            effective_fps = self._effective_fps_override or requested_fps
            if effective_fps != requested_fps:
                logger.warning(
                    f"[stream:{self._stream_session_id}] Using recovery framerate {effective_fps}fps (requested {requested_fps}fps)"
                )

            # Keyframe interval in seconds (Twitch strictly requires 2.0s)
            keyframe_sec = self._keyframeInterval if self._keyframeInterval > 0 else 2
            keyint_frames = max(1, int(keyframe_sec * effective_fps))

            rate_mode = self._rateControl if self._rateControl in ["cbr", "vbr"] else "cbr"
            preset = self._encoderPreset if self._encoderPreset else "veryfast"

            preset_quality_map = {
                "ultrafast": 7,
                "superfast": 7,
                "veryfast": 4,
                "faster": 4,
                "fast": 2,
                "medium": 1
            }

            # Encoder selection: prefer vaapih264enc (SteamOS <=3.8), fall back to vah264enc
            # (gst-plugin-va on SteamOS 3.9+ / GStreamer 1.28+), then software x264enc.
            if not self._force_software_encoder and _gst_has_element("vaapih264enc"):
                encoder = "vaapih264enc"
                if rate_mode == "cbr":
                    encoder_opts = f"rate-control=cbr bitrate={self._videoBitrate} keyframe-period={keyint_frames}"
                else:
                    encoder_opts = f"rate-control=vbr bitrate={self._videoBitrate} target-percentage=75 keyframe-period={keyint_frames}"

                if self._bframes > 0:
                    encoder_opts += f" max-bframes={self._bframes}"
                if preset in preset_quality_map:
                    encoder_opts += f" quality-level={preset_quality_map[preset]}"
            elif not self._force_software_encoder and _gst_has_element("vah264enc"):
                encoder = "vah264enc"
                encoder_opts = _build_va_h264_encoder_opts(
                    rate_mode=rate_mode,
                    video_bitrate=self._videoBitrate,
                    keyint_frames=keyint_frames,
                    bframes=self._bframes,
                    preset=preset,
                )
            elif _gst_has_element("x264enc"):
                encoder = "x264enc"
                encoder_opts = (
                    f"pass={rate_mode} bitrate={self._videoBitrate} "
                    f"speed-preset={preset} tune=zerolatency "
                    f"key-int-max={keyint_frames} bframes={self._bframes}"
                )
            elif _gst_has_element("vah264enc"):
                encoder = "vah264enc"
                encoder_opts = _build_va_h264_encoder_opts(
                    rate_mode=rate_mode,
                    video_bitrate=self._videoBitrate,
                    keyint_frames=keyint_frames,
                    bframes=self._bframes,
                    preset=preset,
                )
            else:
                encoder = "vaapih264enc"
                if rate_mode == "cbr":
                    encoder_opts = f"rate-control=cbr bitrate={self._videoBitrate} keyframe-period={keyint_frames}"
                else:
                    encoder_opts = f"rate-control=vbr bitrate={self._videoBitrate} target-percentage=75 keyframe-period={keyint_frames}"
                if self._bframes > 0:
                    encoder_opts += f" max-bframes={self._bframes}"
                if preset in preset_quality_map:
                    encoder_opts += f" quality-level={preset_quality_map[preset]}"

            aac_encoder = _get_aac_encoder_element()
            logger.info(
                f"[stream:{self._stream_session_id}] encoder={encoder} options={encoder_opts} rtmp_sink={rtmp_sink} aac_encoder={aac_encoder}"
            )
            logger.info(f"Framerate: {effective_fps} fps")

            video_source = _build_pipewire_source()
            if capture_backend == "ximagesrc":
                video_source = "ximagesrc use-damage=0 show-pointer=false do-timestamp=true ! video/x-raw"

            video_pipeline = (
                f"{video_source} ! "
                f"videoconvert ! videoscale ! videorate ! {scale_caps},framerate={effective_fps}/1 ! "
                f"queue max-size-buffers=120 max-size-bytes=0 max-size-time=0 ! "
                f"{encoder} {encoder_opts} ! "
                f"h264parse config-interval=1 ! "
                f"queue max-size-buffers=120 max-size-bytes=0 max-size-time=0 ! "
                f"{'h264timestamper ! ' if _gst_has_element('h264timestamper') else ''}"
                f"flvmux name=mux streamable=true "
                f"{'enforce-increasing-timestamps=true ' if _gst_element_has_property('flvmux', 'enforce-increasing-timestamps') else ''}"
                f"{'skip-backwards-streams=true ' if _gst_element_has_property('flvmux', 'skip-backwards-streams') else ''}"
                f"! {rtmp_sink} location=\"{rtmp_full_url}\" sync=false async=false"
            )

            cmd = f"{start_command} {video_pipeline}"

            # Setup audio sink
            deckyStreamingSinkExists = bool(
                get_cmd_output(f"pactl list sinks | grep '{self._deckySinkModuleName}'", log=False)
            )

            if deckyStreamingSinkExists:
                logger.info(f"{self._deckySinkModuleName} already exists, rebuilding sink for safety")
                await Plugin.cleanup_decky_pa_sink(self)

            await Plugin.create_decky_pa_sink(self)

            # Audio pipeline - AAC encoded for RTMP
            audio_bitrate_bps = self._audioBitrate * 1000
            cmd = (
                cmd
                + f' pulsesrc device="{self._deckySinkModuleName}.monitor" do-timestamp=true ! '
                + f'queue max-size-buffers=120 max-size-bytes=0 max-size-time=0 ! '
                + f'audioconvert ! audioresample ! audiorate ! '
                + f'audio/x-raw,rate=48000,channels=2 ! '
                + f'{aac_encoder} bitrate={audio_bitrate_bps} ! '
                + f'aacparse ! '
                + f'queue max-size-buffers=120 max-size-bytes=0 max-size-time=0 ! '
                + f'mux.'
            )

            # Start the streaming process (use plugin bin for LD_LIBRARY_PATH so bundled librtmp is found)
            # start_new_session=True so we can kill the whole process group on timeout (shell + gst-launch)
            redacted_cmd = cmd.replace(rtmp_full_url, f"{safe_url['raw']}/<redacted-key>")
            logger.info(f"[stream:{self._stream_session_id}] Command: {redacted_cmd}")
            env = _streaming_env()
            logger.info(
                f"[stream:{self._stream_session_id}] env summary: LD_LIBRARY_PATH={env.get('LD_LIBRARY_PATH','')} GST_PLUGIN_PATH={env.get('GST_PLUGIN_PATH','')}"
            )
            try:
                std_out_file.seek(0)
                std_out_file.truncate()
                std_err_file.seek(0)
                std_err_file.truncate()
                self._stderr_last_mtime = std_err_file_path.stat().st_mtime if std_err_file_path.exists() else 0.0
            except Exception:
                pass
            self._streaming_process = subprocess.Popen(
                cmd, shell=True, stdout=std_out_file, stderr=std_err_file, env=env,
                start_new_session=True,
            )
            logger.info(
                f"[stream:{self._stream_session_id}] gst subprocess spawned pid={self._streaming_process.pid}"
            )
            
            # Wait a moment and check if process is still running
            await asyncio.sleep(1)
            # Process may have exited already; another task (e.g. status poll) may have set _streaming_process to None
            proc = self._streaming_process
            if proc is None:
                # Already cleared by another task (process exited quickly)
                logger.error("GStreamer process exited before startup check")
                self._stream_error = True
                try:
                    std_err_file.flush()
                    stderr_content = _tail_text(std_err_file_path, line_count=100)
                    self._last_error_message = self._friendly_error_from_stderr(stderr_content)
                    if stderr_content and not self._last_error_message:
                        logger.error(f"GStreamer stderr: {stderr_content[:2000]}")
                except Exception as read_err:
                    self._last_error_message = "Stream ended unexpectedly (see decky-streamer-std-err.log)"
                    logger.error(f"Could not read stderr: {read_err}")
                logger.error(
                    f"[stream:{self._stream_session_id}] startup failure stderr tail:\n{_tail_text(std_err_file_path)}"
                )
                self._health_process = None
                await Plugin.cleanup_decky_pa_sink(self)
                return False
            if proc.poll() is not None:
                # Process exited immediately - something went wrong
                exit_code = proc.returncode
                logger.error(f"GStreamer exited immediately with code {exit_code}")
                self._stream_error = True
                try:
                    std_err_file.flush()
                    stderr_content = _tail_text(std_err_file_path, line_count=100)
                    _parse_err = getattr(Plugin, "_friendly_error_from_stderr")
                    self._last_error_message = _parse_err(stderr_content) or f"Stream ended unexpectedly (exit code: {exit_code})"
                    if stderr_content:
                        logger.error(f"GStreamer stderr: {stderr_content[:2000]}")
                except Exception as read_err:
                    self._last_error_message = f"Stream ended unexpectedly (exit code: {exit_code})"
                    logger.error(f"Could not read stderr: {read_err}")
                logger.error(
                    f"[stream:{self._stream_session_id}] immediate exit stderr tail:\n{_tail_text(std_err_file_path)}"
                )
                self._streaming_process = None
                self._health_process = None
                await Plugin.cleanup_decky_pa_sink(self)
                return False
            
            self._stream_start_time = time.time()
            logger.info("Streaming started!")
            return True
            
        except Exception as e:
            logger.error(f"Exception in start_streaming: {str(e)}")
            logger.error(traceback.format_exc())
            await Plugin._stop_streaming_locked(self)
            return False

    @staticmethod
    async def _wait_for_process_group_exit(proc, pgid, timeout: float) -> bool:
        """Wait asynchronously for both the direct child and its process group to exit."""
        deadline = time.monotonic() + timeout
        own_pgrp = os.getpgrp()
        while time.monotonic() < deadline:
            proc_done = proc.poll() is not None
            group_alive = False
            if pgid is not None and pgid != own_pgrp:
                try:
                    os.killpg(pgid, 0)
                    group_alive = True
                except ProcessLookupError:
                    group_alive = False
                except OSError:
                    group_alive = False
            if proc_done and not group_alive:
                return True
            await asyncio.sleep(0.1)
        return proc.poll() is not None and (
            pgid is None or pgid == own_pgrp or not Plugin._is_pgid_alive(pgid)
        )

    @staticmethod
    def _is_pgid_alive(pgid: int) -> bool:
        try:
            os.killpg(pgid, 0)
            return True
        except (ProcessLookupError, OSError):
            return False

    @staticmethod
    def _signal_process_group(proc, pgid, sig):
        """Send signal to the streaming process group, falling back to direct child."""
        if pgid is not None and pgid != os.getpgrp():
            try:
                os.killpg(pgid, sig)
                return
            except (ProcessLookupError, OSError):
                pass
        try:
            proc.send_signal(sig)
        except (ProcessLookupError, OSError):
            pass

    async def stop_streaming(self):
        """Stop the streaming process"""
        async with Plugin._get_stream_lock(self):
            return await Plugin._stop_streaming_locked(self)

    async def _stop_streaming_locked(self):
        """Internal stop_streaming implementation; caller must hold _stream_lock."""
        logger.info("Stopping stream")
        self._user_requested_stop = True
        self._recovery_pending = False
        self._capture_backend_preference = "pipewire"
        self._recovery_attempts = 0
        if self._streaming_process is None and self._reconnect_active:
            logger.info("Cancelling active reconnect loop")
            Plugin._clear_reconnect_state(self)
            self._stream_start_time = None
            self._health_process = None
            self._rtmp_disconnect_streak = 0
            self._last_rtmp_disconnect_at = 0.0
            self._force_software_encoder = False
            self._effective_fps_override = 0
            await Plugin.clear_rogue_gst_processes(self)
            return
        if await Plugin.is_streaming(self) == False:
            logger.info("Error: No streaming process to stop")
            self._health_process = None
            await Plugin.clear_rogue_gst_processes(self)
            return
            
        logger.info("Sending SIGINT to streaming process group")
        proc = self._streaming_process
        self._streaming_process = None
        self._health_process = None
        self._stream_start_time = None
        self._rtmp_disconnect_streak = 0
        self._last_rtmp_disconnect_at = 0.0
        self._force_software_encoder = False
        self._effective_fps_override = 0
        try:
            pgid = os.getpgid(proc.pid)
        except (ProcessLookupError, OSError):
            pgid = None

        Plugin._signal_process_group(proc, pgid, signal.SIGINT)
        logger.info("SIGINT sent. Waiting...")
        
        exited = await Plugin._wait_for_process_group_exit(proc, pgid, timeout=10.0)
        if not exited:
            logger.warn("Could not interrupt gstreamer, terminating instead")
            Plugin._signal_process_group(proc, pgid, signal.SIGTERM)
            exited = await Plugin._wait_for_process_group_exit(proc, pgid, timeout=3.0)
        if not exited:
            logger.warn("Could not terminate gstreamer, killing process group")
            Plugin._signal_process_group(proc, pgid, signal.SIGKILL)
            await Plugin._wait_for_process_group_exit(proc, pgid, timeout=2.0)
            await Plugin.clear_rogue_gst_processes(self)
            # Allow PipeWire/VAAPI to release resources after hard kill
            await asyncio.sleep(1)
        else:
            await Plugin.clear_rogue_gst_processes(self)
        # Reap direct child if still uncollected
        try:
            proc.poll()
        except Exception:
            pass
        logger.info("Waiting finished. Streaming stopped!")
        await Plugin.cleanup_decky_pa_sink(self)
        return

    async def is_streaming(self, verbose=False, include_reconnect=True):
        """Check if currently streaming"""
        if self._streaming_process is None:
            # Keep UI in LIVE state while reconnect loop is active.
            if include_reconnect and self._reconnect_active:
                return True
            return False
        
        # Check if process is actually still running
        poll_result = self._streaming_process.poll()
        if poll_result is not None:
            # Process has exited
            exit_code = poll_result
            if exit_code != 0:
                logger.warning(
                    f"[stream:{self._stream_session_id}] Streaming process exited with code {exit_code}"
                )
                stderr_tail = _tail_text(std_err_file_path)
                logger.error(
                    f"[stream:{self._stream_session_id}] exit stderr tail:\n{stderr_tail}"
                )
                logger.info(
                    f"[stream:{self._stream_session_id}] exit stdout tail:\n{_tail_text(std_out_file_path, line_count=20)}"
                )
                if not self._user_requested_stop and exit_code == -13:
                    now = time.time()
                    if now - self._last_rtmp_disconnect_at <= 90:
                        self._rtmp_disconnect_streak += 1
                    else:
                        self._rtmp_disconnect_streak = 1
                    self._last_rtmp_disconnect_at = now

                    if self._rtmp_disconnect_streak >= 3:
                        if not self._force_software_encoder:
                            logger.warning(
                                f"[stream:{self._stream_session_id}] repeated RTMP disconnects; enabling software encoder fallback"
                            )
                        self._force_software_encoder = True
                        if self._framerate > 30:
                            self._effective_fps_override = 30

                    if not Plugin._schedule_reconnect(self, "RTMP sink disconnected (SIGPIPE)"):
                        self._last_error_message = "Stream ended after repeated RTMP disconnects"
                elif (
                    not self._user_requested_stop
                    and _is_pipewire_stream_error(stderr_tail, self._capture_backend_preference)
                    and self._recovery_attempts < 3
                ):
                    if _is_pipewire_paused_failure(stderr_tail, self._capture_backend_preference):
                        # pipewiresrc timed out (30s) transitioning NULL->PAUSED; skip retrying pipewiresrc
                        # and fall back immediately to ximagesrc so we don't exceed the 90s reconnect grace window.
                        self._recovery_attempts = 3
                        self._capture_backend_preference = "ximagesrc"
                        reason = "PipeWire failed to reach PAUSED (falling back to ximagesrc)"
                    else:
                        self._recovery_attempts += 1
                        if self._recovery_attempts == 1:
                            self._capture_backend_preference = "pipewire"
                            reason = "PipeWire pipeline error (retrying pipewire)"
                        elif self._recovery_attempts == 2:
                            self._capture_backend_preference = "pipewire"
                            self._force_software_encoder = True
                            reason = "PipeWire/VAAPI pipeline error (retrying pipewire with software encoder)"
                        else:
                            self._capture_backend_preference = "ximagesrc"
                            reason = "PipeWire capture failure (falling back to ximagesrc)"
                    if not Plugin._schedule_reconnect(self, reason, force_delay=1):
                        self._last_error_message = "Stream ended after repeated capture failures"
                else:
                    self._stream_error = True
                    self._last_error_message = f"Stream ended unexpectedly (exit code: {exit_code})"
            
            # Clean up
            self._streaming_process = None
            self._health_process = None
            self._stream_start_time = None
            await Plugin.cleanup_decky_pa_sink(self)
            return False
        
        return True

    async def get_stream_status(self):
        """Get detailed stream status including any errors"""
        is_active = await Plugin.is_streaming(self)
        return {
            "streaming": is_active,
            "error": self._stream_error,
            "error_message": self._last_error_message,
            "duration": await Plugin.get_stream_duration(self) if is_active else 0
        }

    async def clear_stream_error(self):
        """Clear stream error state"""
        self._stream_error = False
        self._last_error_message = ""

    async def get_stream_duration(self):
        """Get how long the current stream has been running"""
        if self._stream_start_time is None:
            return 0
        return int(time.time() - self._stream_start_time)

    # Audio sink management
    async def get_real_default_sink(self):
        output = get_cmd_output("pactl get-default-sink", log=False)
        if output and self._deckySinkModuleName not in output and "Echo" not in output:
            return output
        raw_output = get_cmd_output("pactl list short sinks | awk '{print $2}'", log=False)
        if raw_output:
            for s in [line.strip() for line in raw_output.splitlines() if line.strip()]:
                if self._deckySinkModuleName not in s and "Echo" not in s:
                    return s
        return output or "auto"

    async def create_decky_pa_sink(self):
        logger.debug("Creating audio pipeline")
        await Plugin.cleanup_decky_pa_sink(self)

        audio_device_output = await Plugin.get_real_default_sink(self)
        logger.info(f"Using default audio sink for stream game audio: {audio_device_output}")

        get_cmd_output(f"pactl load-module module-null-sink sink_name={self._deckySinkModuleName} rate=48000")
        source_arg = f"source={audio_device_output}.monitor" if audio_device_output and audio_device_output != "auto" else ""
        get_cmd_output(
            f"pactl load-module module-loopback {source_arg} sink={self._deckySinkModuleName} "
            f"latency_msec=30 adjust_time=0 source_dont_move=true sink_dont_move=true "
            f"sink_input_properties=\"target.object='{self._deckySinkModuleName}' node.passive=true\""
        )

        if await Plugin.is_mic_enabled(self):
            await Plugin.attach_mic(self)

    async def cleanup_decky_pa_sink(self):
        current_default = get_cmd_output("pactl get-default-sink", log=False)
        unload_pa_modules("Echo-Cancelled")
        unload_pa_modules(f"{self._deckySinkModuleName}")
        if current_default and (self._deckySinkModuleName in current_default or "Echo" in current_default):
            fallback_sink = await Plugin.get_real_default_sink(self)
            if fallback_sink and fallback_sink != "auto":
                get_cmd_output(f"pactl set-default-sink {fallback_sink}", log=False)

    # Microphone management
    async def get_default_mic(self):
        output = get_cmd_output("pactl get-default-source", log=False)
        return output if output else "auto"

    async def get_raw_source_names(self):
        raw_output = get_cmd_output("pactl list short sources | awk '{print $2}'", log=False)
        return [s.strip() for s in raw_output.split("\n") if s.strip()] if raw_output else []

    async def detect_microphones(self):
        sources = []
        raw_output = get_cmd_output("pactl list sources", log=False)
        if raw_output:
            current = None
            for line in raw_output.splitlines():
                stripped = line.strip()
                if line.startswith("Source #") or line.startswith("Source:"):
                    if current and current.get("name"):
                        sources.append(current)
                    current = {"name": "", "description": "", "is_monitor": False}
                elif current is not None:
                    if stripped.startswith("Name:"):
                        current["name"] = stripped.split("Name:", 1)[1].strip()
                    elif stripped.startswith("Description:"):
                        current["description"] = stripped.split("Description:", 1)[1].strip()
                    elif stripped.startswith("Monitor of Sink:"):
                        val = stripped.split("Monitor of Sink:", 1)[1].strip()
                        if val and val.lower() != "n/a":
                            current["is_monitor"] = True
                    elif "node.description = " in stripped and not current.get("description"):
                        current["description"] = stripped.split("node.description = ", 1)[1].strip().strip('"')
                    elif "device.description = " in stripped and not current.get("description"):
                        current["description"] = stripped.split("device.description = ", 1)[1].strip().strip('"')
            if current and current.get("name"):
                sources.append(current)

        valid_sources = []
        seen_names = set()
        for s in sources:
            name = s.get("name", "")
            if not name or name in seen_names:
                continue
            if s.get("is_monitor") or name.endswith(".monitor") or ".monitor." in name:
                continue
            if "Echo-Cancelled" in name or "Decky" in name:
                continue
            seen_names.add(name)
            desc = s.get("description") or name
            valid_sources.append({"name": name, "description": desc})

        if not valid_sources:
            raw_short = await Plugin.get_raw_source_names(self)
            for name in raw_short:
                if name.endswith(".monitor") or "Echo" in name or "Decky" in name or "monitor" in name:
                    continue
                clean_name = name
                if clean_name.startswith("alsa_input."):
                    clean_name = clean_name.replace("alsa_input.", "")
                clean_name = clean_name.replace("_", " ").replace("-", " ")
                valid_sources.append({"name": name, "description": clean_name})

        default_source = await Plugin.get_default_mic(self)
        default_label_suffix = ""
        for s in valid_sources:
            if s["name"] == default_source:
                default_label_suffix = f" ({s['description']})"
                break

        options = [
            {"data": "default", "label": f"Default Mic{default_label_suffix}"}
        ]

        for s in valid_sources:
            options.append({
                "data": s["name"],
                "label": s["description"]
            })

        logger.debug(f"Detected {len(valid_sources)} microphones: {[s['name'] for s in valid_sources]}")
        return options

    async def is_mic_enabled(self):
        return self._micEnabled

    async def is_mic_attached(self):
        is_attached = bool(
            get_cmd_output("pactl list modules | grep 'Echo-Cancelled'", log=False)
        )
        return is_attached

    async def attach_mic(self):
        logger.debug(f"Attaching Microphone {self._echoCancelledMicName}")

        default_mic = await Plugin.get_default_mic(self)
        mic_to_use = self._micSource
        if not mic_to_use or mic_to_use in ("NA", "default", "auto"):
            mic_to_use = default_mic

        if mic_to_use and mic_to_use != "auto":
            available = await Plugin.get_raw_source_names(self)
            if available and mic_to_use not in available:
                logger.warning(f"Configured mic '{mic_to_use}' not found in available sources ({available}), falling back to default mic '{default_mic}'")
                mic_to_use = default_mic

        logger.info(f"Using audio input source for mic loopback: {mic_to_use}")
        source_opt = f"source={mic_to_use}" if (mic_to_use and mic_to_use != "auto") else ""

        # Unload any existing mic modules to ensure a clean state
        unload_pa_modules("Echo-Cancelled")

        # Route microphone strictly to isolated null sink (never to default speakers)
        get_cmd_output(f"pactl load-module module-null-sink sink_name={self._echoCancelledMicName} rate=48000")
        get_cmd_output(
            f"pactl load-module module-loopback {source_opt} sink={self._echoCancelledMicName} "
            f"channels=1 source_dont_move=true sink_dont_move=true "
            f"sink_input_properties=\"target.object='{self._echoCancelledMicName}' node.passive=true\""
        )
        get_cmd_output(f"pactl set-source-volume {self._echoCancelledMicName}.monitor {self._micGain}db")
        get_cmd_output(
            f"pactl load-module module-loopback source={self._echoCancelledMicName}.monitor "
            f"sink={self._deckySinkModuleName} source_dont_move=true sink_dont_move=true "
            f"sink_input_properties=\"target.object='{self._deckySinkModuleName}' node.passive=true\""
        )

    async def detach_mic(self):
        logger.debug(f"Detaching Microphone {self._echoCancelledMicName}")
        unload_pa_modules("Echo-Cancelled")

    async def enable_microphone(self):
        logger.debug("Enable microphone")
        if await Plugin.is_streaming(self):
            if not await Plugin.is_mic_attached(self):
                await Plugin.attach_mic(self)
        self._micEnabled = True
        await Plugin.saveConfig(self)

    async def disable_microphone(self):
        logger.debug("Disable microphone")
        if await Plugin.is_streaming(self):
            if await Plugin.is_mic_attached(self):
                await Plugin.detach_mic(self)
        self._micEnabled = False
        await Plugin.saveConfig(self)

    async def get_mic_gain(self):
        return self._micGain

    async def update_mic_gain(self, new_gain: float):
        self._micGain = float(new_gain)
        if await Plugin.is_streaming(self):
            if await Plugin.is_mic_attached(self):
                get_cmd_output(f"pactl set-source-volume {self._echoCancelledMicName}.monitor {self._micGain}db")
        await Plugin.saveConfig(self)

    async def enhanced_noise_binary_exists(self):
        # Disabled: module-ladspa-sink causes PipeWire/WirePlumber to route mic audio
        # directly to default hardware speakers as a smart filter sink.
        return False

    async def get_noise_reduction_percent(self):
        return self._noiseReductionPercent

    async def update_noise_reduction_percent(self, new_percent: int):
        self._noiseReductionPercent = int(new_percent)
        await Plugin.saveConfig(self)

    async def get_mic_source(self):
        return self._micSource

    async def get_mic_sources(self):
        import json
        options = await Plugin.detect_microphones(self)
        return json.dumps(options)

    async def set_mic_source(self, new_mic_source: str):
        logger.debug(f"Setting mic source: {new_mic_source}")
        self._micSource = new_mic_source
        await Plugin.saveConfig(self)
        if await Plugin.is_streaming(self):
            if await Plugin.is_mic_enabled(self):
                await Plugin.detach_mic(self)
                await Plugin.attach_mic(self)

    # RTMP Settings
    async def get_platform(self):
        return self._platform

    async def set_platform(self, platform: str):
        logger.debug(f"Setting platform: {platform}")
        self._platform = platform
        await Plugin.saveConfig(self)

    async def get_rtmp_url(self):
        """Get the effective RTMP URL based on platform"""
        if self._platform == "custom":
            return self._customRtmpUrl
        return self._platform_urls.get(self._platform, "")

    async def set_rtmp_url(self, rtmp_url: str):
        # This is used when switching platforms to update the effective URL
        if self._platform == "custom":
            self._customRtmpUrl = rtmp_url
        await Plugin.saveConfig(self)

    async def get_custom_rtmp_url(self):
        return self._customRtmpUrl

    async def set_custom_rtmp_url(self, rtmp_url: str):
        self._customRtmpUrl = rtmp_url
        await Plugin.saveConfig(self)

    async def get_stream_key(self):
        # Return masked version for security
        if self._streamKey:
            return "*" * 8
        return ""

    async def set_stream_key(self, stream_key: str):
        if stream_key == "*" * 8:
            return
        self._streamKey = stream_key
        await Plugin.saveConfig(self)

    async def get_video_bitrate(self):
        return self._videoBitrate

    async def set_video_bitrate(self, bitrate: int):
        self._videoBitrate = int(bitrate)
        await Plugin.saveConfig(self)

    async def get_audio_bitrate(self):
        return self._audioBitrate

    async def set_audio_bitrate(self, bitrate: int):
        self._audioBitrate = int(bitrate)
        await Plugin.saveConfig(self)

    async def get_resolution(self):
        return self._resolution

    async def set_resolution(self, resolution: str):
        self._resolution = resolution
        await Plugin.saveConfig(self)

    async def get_detected_resolution(self):
        """Get the current display resolution"""
        res = detect_display_resolution()
        return f"{res['width']}x{res['height']}"

    async def get_framerate(self):
        return self._framerate

    async def set_framerate(self, framerate: int):
        self._framerate = int(framerate)
        await Plugin.saveConfig(self)

    async def get_keyframe_interval(self):
        return self._keyframeInterval

    async def set_keyframe_interval(self, interval: int):
        self._keyframeInterval = int(interval)
        await Plugin.saveConfig(self)

    async def get_bframes(self):
        return self._bframes

    async def set_bframes(self, bframes: int):
        self._bframes = int(bframes)
        await Plugin.saveConfig(self)

    async def get_rate_control(self):
        return self._rateControl

    async def set_rate_control(self, rate_control: str):
        if rate_control in ["cbr", "vbr"]:
            self._rateControl = rate_control
            await Plugin.saveConfig(self)

    async def get_encoder_preset(self):
        return self._encoderPreset

    async def set_encoder_preset(self, preset: str):
        valid_presets = ["ultrafast", "superfast", "veryfast", "faster", "fast", "medium"]
        if preset in valid_presets:
            self._encoderPreset = preset
            await Plugin.saveConfig(self)

    # Config management
    async def loadConfig(self):
        logger.debug("Loading settings")
        self._settings = SettingsManager(name="decky-streamer-settings", settings_directory=settingsDir)
        self._settings.read()

        raw_profiles = self._settings.getSetting("profiles")
        active_id = self._settings.getSetting("active_profile_id")

        if not raw_profiles or not isinstance(raw_profiles, list) or len(raw_profiles) == 0:
            logger.info("Migrating existing configuration to initial profile")
            existing_platform = self._settings.getSetting("platform", "twitch")
            profile_name = "Default"
            if existing_platform == "custom":
                profile_name = "Custom RTMP"
            elif existing_platform in ["twitch", "youtube", "kick", "facebook"]:
                profile_name = existing_platform.capitalize()

            raw_kf = self._settings.getSetting("keyframe_interval", 2)
            kf_sec = 2 if raw_kf > 10 or raw_kf <= 0 else raw_kf
            migrated_profile = {
                "id": "default",
                "name": profile_name,
                "platform": existing_platform,
                "custom_rtmp_url": self._settings.getSetting("custom_rtmp_url", ""),
                "stream_key": self._settings.getSetting("stream_key", ""),
                "video_bitrate": self._settings.getSetting("video_bitrate", 4500),
                "audio_bitrate": self._settings.getSetting("audio_bitrate", 160),
                "resolution": self._settings.getSetting("resolution", "720p"),
                "framerate": self._settings.getSetting("framerate", 60),
                "rate_control": self._settings.getSetting("rate_control", "cbr"),
                "keyframe_interval": kf_sec,
                "encoder_preset": self._settings.getSetting("encoder_preset", "veryfast"),
                "bframes": self._settings.getSetting("bframes", 0),
                "mic_enabled": self._settings.getSetting("mic_enabled", False),
                "mic_gain": self._settings.getSetting("mic_gain", 13.0),
                "noise_reduction_percent": self._settings.getSetting("noise_reduction_percent", 50),
                "mic_source": self._settings.getSetting("mic_source", "default"),
            }
            self._profiles = [migrated_profile]
            self._activeProfileId = "default"
        else:
            self._profiles = raw_profiles
            self._activeProfileId = active_id if active_id else self._profiles[0].get("id", "default")

        # Ensure active profile exists
        active_profile = next((p for p in self._profiles if p.get("id") == self._activeProfileId), None)
        if not active_profile and self._profiles:
            active_profile = self._profiles[0]
            self._activeProfileId = active_profile.get("id", "default")

        if active_profile:
            self._platform = active_profile.get("platform", "twitch")
            self._customRtmpUrl = active_profile.get("custom_rtmp_url", "")
            self._streamKey = active_profile.get("stream_key", "")
            self._videoBitrate = active_profile.get("video_bitrate", 4500)
            self._audioBitrate = active_profile.get("audio_bitrate", 160)
            self._resolution = active_profile.get("resolution", "720p")
            self._framerate = active_profile.get("framerate", 60)
            self._rateControl = active_profile.get("rate_control", "cbr")
            raw_kf = active_profile.get("keyframe_interval", 2)
            self._keyframeInterval = 2 if raw_kf > 10 or raw_kf <= 0 else raw_kf
            self._encoderPreset = active_profile.get("encoder_preset", "veryfast")
            self._bframes = active_profile.get("bframes", 0)
            self._micEnabled = active_profile.get("mic_enabled", False)
            self._micGain = active_profile.get("mic_gain", 13.0)
            self._noiseReductionPercent = active_profile.get("noise_reduction_percent", 50)
            self._micSource = active_profile.get("mic_source", "default")
        else:
            self._platform = "twitch"
            self._customRtmpUrl = ""
            self._streamKey = ""
            self._videoBitrate = 4500
            self._audioBitrate = 160
            self._resolution = "720p"
            self._framerate = 60
            self._rateControl = "cbr"
            self._keyframeInterval = 2
            self._encoderPreset = "veryfast"
            self._bframes = 0
            self._micEnabled = False
            self._micGain = 13.0
            self._noiseReductionPercent = 50
            self._micSource = "default"

        await Plugin.saveConfig(self)
        return

    async def saveConfig(self):
        # Update the active profile in self._profiles
        if self._activeProfileId and self._profiles:
            for p in self._profiles:
                if p.get("id") == self._activeProfileId:
                    p["platform"] = self._platform
                    p["custom_rtmp_url"] = self._customRtmpUrl
                    p["stream_key"] = self._streamKey
                    p["video_bitrate"] = self._videoBitrate
                    p["audio_bitrate"] = self._audioBitrate
                    p["resolution"] = self._resolution
                    p["framerate"] = self._framerate
                    p["rate_control"] = self._rateControl
                    p["keyframe_interval"] = self._keyframeInterval
                    p["encoder_preset"] = self._encoderPreset
                    p["bframes"] = self._bframes
                    p["mic_enabled"] = self._micEnabled
                    p["mic_gain"] = self._micGain
                    p["noise_reduction_percent"] = self._noiseReductionPercent
                    p["mic_source"] = self._micSource
                    break

        self._settings.setSetting("profiles", self._profiles)
        self._settings.setSetting("active_profile_id", self._activeProfileId)

        # Maintain flat settings for backwards compatibility
        self._settings.setSetting("platform", self._platform)
        self._settings.setSetting("custom_rtmp_url", self._customRtmpUrl)
        self._settings.setSetting("stream_key", self._streamKey)
        self._settings.setSetting("video_bitrate", self._videoBitrate)
        self._settings.setSetting("audio_bitrate", self._audioBitrate)
        self._settings.setSetting("resolution", self._resolution)
        self._settings.setSetting("framerate", self._framerate)
        self._settings.setSetting("rate_control", self._rateControl)
        self._settings.setSetting("keyframe_interval", self._keyframeInterval)
        self._settings.setSetting("encoder_preset", self._encoderPreset)
        self._settings.setSetting("bframes", self._bframes)
        self._settings.setSetting("mic_enabled", self._micEnabled)
        self._settings.setSetting("mic_gain", self._micGain)
        self._settings.setSetting("noise_reduction_percent", self._noiseReductionPercent)
        self._settings.setSetting("mic_source", self._micSource)
        return

    # Profile management
    async def get_profiles(self):
        """Return list of profiles with masked stream keys"""
        safe_profiles = []
        for p in self._profiles:
            safe_p = dict(p)
            has_key = bool(safe_p.get("stream_key"))
            safe_p["has_stream_key"] = has_key
            safe_p["stream_key"] = ("*" * 8) if has_key else ""
            safe_profiles.append(safe_p)
        return safe_profiles

    async def get_active_profile_id(self):
        return self._activeProfileId

    async def switch_profile(self, profile_id: str):
        if await Plugin.is_streaming(self):
            return {"success": False, "error": "Cannot switch profile while streaming"}

        target = next((p for p in self._profiles if p.get("id") == profile_id), None)
        if not target:
            return {"success": False, "error": "Profile not found"}

        self._activeProfileId = profile_id
        self._platform = target.get("platform", "twitch")
        self._customRtmpUrl = target.get("custom_rtmp_url", "")
        self._streamKey = target.get("stream_key", "")
        self._videoBitrate = target.get("video_bitrate", 4500)
        self._audioBitrate = target.get("audio_bitrate", 160)
        self._resolution = target.get("resolution", "720p")
        self._framerate = target.get("framerate", 60)
        self._rateControl = target.get("rate_control", "cbr")
        raw_kf = target.get("keyframe_interval", 2)
        self._keyframeInterval = 2 if raw_kf > 10 or raw_kf <= 0 else raw_kf
        self._encoderPreset = target.get("encoder_preset", "veryfast")
        self._bframes = target.get("bframes", 0)
        self._micEnabled = target.get("mic_enabled", False)
        self._micGain = target.get("mic_gain", 13.0)
        self._noiseReductionPercent = target.get("noise_reduction_percent", 50)
        self._micSource = target.get("mic_source", "default")

        await Plugin.saveConfig(self)

        return {
            "success": True,
            "active_profile_id": self._activeProfileId,
            "settings": {
                "platform": self._platform,
                "custom_rtmp_url": self._customRtmpUrl,
                "stream_key": ("*" * 8) if self._streamKey else "",
                "video_bitrate": self._videoBitrate,
                "audio_bitrate": self._audioBitrate,
                "resolution": self._resolution,
                "framerate": self._framerate,
                "rate_control": self._rateControl,
                "keyframe_interval": self._keyframeInterval,
                "encoder_preset": self._encoderPreset,
                "bframes": self._bframes,
                "mic_enabled": self._micEnabled,
                "mic_gain": self._micGain,
                "noise_reduction_percent": self._noiseReductionPercent,
                "mic_source": self._micSource,
            }
        }

    async def create_profile(self, name: str, copy_current: bool = True):
        if await Plugin.is_streaming(self):
            return {"success": False, "error": "Cannot create profile while streaming"}

        name = (name or "").strip() or "New Profile"
        profile_id = f"profile_{int(time.time() * 1000)}"

        new_profile = {
            "id": profile_id,
            "name": name,
            "platform": self._platform if copy_current else "twitch",
            "custom_rtmp_url": self._customRtmpUrl if copy_current else "",
            "stream_key": self._streamKey if copy_current else "",
            "video_bitrate": self._videoBitrate if copy_current else 4500,
            "audio_bitrate": self._audioBitrate if copy_current else 160,
            "resolution": self._resolution if copy_current else "720p",
            "framerate": self._framerate if copy_current else 60,
            "rate_control": self._rateControl if copy_current else "cbr",
            "keyframe_interval": self._keyframeInterval if copy_current else 2,
            "encoder_preset": self._encoderPreset if copy_current else "veryfast",
            "bframes": self._bframes if copy_current else 0,
            "mic_enabled": self._micEnabled if copy_current else False,
            "mic_gain": self._micGain if copy_current else 13.0,
            "noise_reduction_percent": self._noiseReductionPercent if copy_current else 50,
            "mic_source": self._micSource if copy_current else "default",
        }

        self._profiles.append(new_profile)
        self._activeProfileId = profile_id

        self._platform = new_profile["platform"]
        self._customRtmpUrl = new_profile["custom_rtmp_url"]
        self._streamKey = new_profile["stream_key"]
        self._videoBitrate = new_profile["video_bitrate"]
        self._audioBitrate = new_profile["audio_bitrate"]
        self._resolution = new_profile["resolution"]
        self._framerate = new_profile["framerate"]
        self._rateControl = new_profile["rate_control"]
        self._keyframeInterval = new_profile["keyframe_interval"]
        self._encoderPreset = new_profile["encoder_preset"]
        self._bframes = new_profile["bframes"]
        self._micEnabled = new_profile["mic_enabled"]
        self._micGain = new_profile["mic_gain"]
        self._noiseReductionPercent = new_profile["noise_reduction_percent"]
        self._micSource = new_profile["mic_source"]

        await Plugin.saveConfig(self)

        return {
            "success": True,
            "active_profile_id": profile_id,
            "profile": {
                "id": new_profile["id"],
                "name": new_profile["name"],
                "platform": new_profile["platform"],
                "custom_rtmp_url": new_profile["custom_rtmp_url"],
                "has_stream_key": bool(new_profile["stream_key"]),
                "stream_key": ("*" * 8) if new_profile["stream_key"] else "",
            },
            "settings": {
                "platform": self._platform,
                "custom_rtmp_url": self._customRtmpUrl,
                "stream_key": ("*" * 8) if self._streamKey else "",
                "video_bitrate": self._videoBitrate,
                "audio_bitrate": self._audioBitrate,
                "resolution": self._resolution,
                "framerate": self._framerate,
                "rate_control": self._rateControl,
                "keyframe_interval": self._keyframeInterval,
                "encoder_preset": self._encoderPreset,
                "bframes": self._bframes,
                "mic_enabled": self._micEnabled,
                "mic_gain": self._micGain,
                "noise_reduction_percent": self._noiseReductionPercent,
                "mic_source": self._micSource,
            }
        }

    async def rename_profile(self, profile_id: str, new_name: str):
        new_name = (new_name or "").strip()
        if not new_name:
            return {"success": False, "error": "Profile name cannot be empty"}

        target = next((p for p in self._profiles if p.get("id") == profile_id), None)
        if not target:
            return {"success": False, "error": "Profile not found"}

        target["name"] = new_name
        await Plugin.saveConfig(self)
        return {"success": True, "name": new_name}

    async def delete_profile(self, profile_id: str):
        if await Plugin.is_streaming(self):
            return {"success": False, "error": "Cannot delete profile while streaming"}

        if len(self._profiles) <= 1:
            return {"success": False, "error": "Cannot delete the only profile"}

        target = next((p for p in self._profiles if p.get("id") == profile_id), None)
        if not target:
            return {"success": False, "error": "Profile not found"}

        self._profiles = [p for p in self._profiles if p.get("id") != profile_id]

        if self._activeProfileId == profile_id:
            next_profile = self._profiles[0]
            self._activeProfileId = next_profile["id"]
            self._platform = next_profile.get("platform", "twitch")
            self._customRtmpUrl = next_profile.get("custom_rtmp_url", "")
            self._streamKey = next_profile.get("stream_key", "")
            self._videoBitrate = next_profile.get("video_bitrate", 4500)
            self._audioBitrate = next_profile.get("audio_bitrate", 160)
            self._resolution = next_profile.get("resolution", "720p")
            self._framerate = next_profile.get("framerate", 60)
            self._rateControl = next_profile.get("rate_control", "cbr")
            raw_kf = next_profile.get("keyframe_interval", 2)
            self._keyframeInterval = 2 if raw_kf > 10 or raw_kf <= 0 else raw_kf
            self._encoderPreset = next_profile.get("encoder_preset", "veryfast")
            self._bframes = next_profile.get("bframes", 0)
            self._micEnabled = next_profile.get("mic_enabled", False)
            self._micGain = next_profile.get("mic_gain", 13.0)
            self._noiseReductionPercent = next_profile.get("noise_reduction_percent", 50)
            self._micSource = next_profile.get("mic_source", "default")

        await Plugin.saveConfig(self)

        return {
            "success": True,
            "active_profile_id": self._activeProfileId,
            "settings": {
                "platform": self._platform,
                "custom_rtmp_url": self._customRtmpUrl,
                "stream_key": ("*" * 8) if self._streamKey else "",
                "video_bitrate": self._videoBitrate,
                "audio_bitrate": self._audioBitrate,
                "resolution": self._resolution,
                "framerate": self._framerate,
                "rate_control": self._rateControl,
                "keyframe_interval": self._keyframeInterval,
                "encoder_preset": self._encoderPreset,
                "bframes": self._bframes,
                "mic_enabled": self._micEnabled,
                "mic_gain": self._micGain,
                "noise_reduction_percent": self._noiseReductionPercent,
                "mic_source": self._micSource,
            }
        }

    async def _main(self):
        _ensure_std_log_files()
        _reset_gst_registry_cache()
        env = get_pulse_env()
        os.environ["XDG_RUNTIME_DIR"] = env.get("XDG_RUNTIME_DIR", "/run/user/1000")
        if "PULSE_SERVER" in env:
            os.environ["PULSE_SERVER"] = env["PULSE_SERVER"]
        os.environ["HOME"] = decky_plugin.DECKY_USER_HOME
        loop = asyncio.get_event_loop()
        if self._watchdog_task is None or self._watchdog_task.done():
            self._watchdog_task = loop.create_task(Plugin.watchdog(self))
        await Plugin.loadConfig(self)
        return

    async def _unload(self):
        logger.info("Unload was called")
        if self._watchdog_task is not None and not self._watchdog_task.done():
            self._watchdog_task.cancel()
            try:
                await self._watchdog_task
            except asyncio.CancelledError:
                pass
            self._watchdog_task = None
        if await Plugin.is_streaming(self):
            logger.info("Cleaning up")
            await Plugin.stop_streaming(self)
        else:
            await Plugin.clear_rogue_gst_processes(self)
        await Plugin.saveConfig(self)
        _close_log_files()
        return
