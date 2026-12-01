import psutil
import time
import math
import ctypes
from PyQt6.QtCore import QThread, pyqtSignal
import win32pdh
import subprocess
import os
import threading
import re
import warnings

# Suppress pynvml deprecation and future warnings
warnings.filterwarnings("ignore", category=DeprecationWarning, module=r".*pynvml.*")
warnings.filterwarnings("ignore", category=FutureWarning, module=r".*pynvml.*")
try:
    import pynvml
except ImportError:
    pynvml = None


def _normalize_proc_name(name):
    return name.strip().lower() if isinstance(name, str) and name.strip() else ""


def _normalize_exe_path(path):
    if not isinstance(path, str) or not path.strip():
        return None
    return os.path.normcase(os.path.normpath(path.strip()))


def _is_valid_sensor_value(value, allow_zero=False):
    if value is None:
        return False
    try:
        num = float(value)
    except (TypeError, ValueError):
        return False
    if math.isnan(num) or math.isinf(num):
        return False
    return num >= 0.0 if allow_zero else num > 0.0


def _update_hardware_tree(hw):
    """Refresh hardware and any subhardware sensors before reading values."""
    hw.Update()
    sub_hardware = getattr(hw, "SubHardware", None)
    if sub_hardware:
        for sub in sub_hardware:
            sub.Update()


def _iter_hardware_sensors(hw):
    """Yield sensors from hardware and its direct subhardware."""
    for sensor in getattr(hw, "Sensors", None) or ():
        yield sensor
    for sub in getattr(hw, "SubHardware", None) or ():
        for sensor in getattr(sub, "Sensors", None) or ():
            yield sensor


def extract_lhm_cpu_metrics(cpu_hardware_list):
    """Read exact CPU Package / Core Average temperature and CPU Package power from LHM."""
    package_temp = None
    core_avg_temp = None
    package_power = None

    for hw in cpu_hardware_list:
        try:
            _update_hardware_tree(hw)
            for sensor in _iter_hardware_sensors(hw):
                sensor_type = str(sensor.SensorType)
                sensor_name = str(sensor.Name).strip().lower()

                if sensor_type == "Temperature":
                    if sensor_name == "cpu package" and _is_valid_sensor_value(sensor.Value):
                        package_temp = float(sensor.Value)
                    elif sensor_name == "core average" and _is_valid_sensor_value(sensor.Value):
                        core_avg_temp = float(sensor.Value)
                elif sensor_type == "Power":
                    if sensor_name == "cpu package" and _is_valid_sensor_value(sensor.Value, allow_zero=True):
                        package_power = float(sensor.Value)
        except Exception:
            continue

    cpu_temp = package_temp if package_temp is not None else core_avg_temp
    return cpu_temp, package_power


def extract_lhm_gpu_metrics(gpu_hardware_list):
    """Read exact GPU Core temperature/load and GPU power from LHM, ignoring Hot Spot & Memory Junction."""
    gpu_load = None
    gpu_temp = None
    gpu_power = None
    gpu_power_priority = 99

    power_priorities = {
        "gpu package": 0,
        "gpu power": 1,
        "gpu core": 2,
    }

    for hw in gpu_hardware_list:
        try:
            _update_hardware_tree(hw)
            for sensor in _iter_hardware_sensors(hw):
                sensor_type = str(sensor.SensorType)
                sensor_name = str(sensor.Name).strip().lower()

                if sensor_type == "Temperature":
                    if sensor_name == "gpu core" and _is_valid_sensor_value(sensor.Value):
                        if gpu_temp is None:
                            gpu_temp = float(sensor.Value)
                elif sensor_type == "Load":
                    if sensor_name == "gpu core" and _is_valid_sensor_value(sensor.Value, allow_zero=True):
                        if gpu_load is None:
                            gpu_load = float(sensor.Value)
                elif sensor_type == "Power":
                    prio = power_priorities.get(sensor_name)
                    if prio is not None and prio < gpu_power_priority and _is_valid_sensor_value(sensor.Value, allow_zero=True):
                        gpu_power = float(sensor.Value)
                        gpu_power_priority = prio
        except Exception:
            continue

    return gpu_load, gpu_temp, gpu_power

# Shared memory structure of the CoreTemp utility to read metrics without external libraries
class CoreTempSharedDataEx(ctypes.Structure):
    _fields_ = [
        ("uiLoad", ctypes.c_uint * 256),
        ("uiTjMax", ctypes.c_uint * 128),
        ("uiCoreCnt", ctypes.c_uint),
        ("uiCPUCnt", ctypes.c_uint),
        ("fTemp", ctypes.c_float * 256),
        ("fVID", ctypes.c_float),
        ("fCPUSpeed", ctypes.c_float),
        ("fFSBSpeed", ctypes.c_float),
        ("fMultiplier", ctypes.c_float),
        ("sCPUName", ctypes.c_char * 100),
        ("ucFahrenheit", ctypes.c_ubyte),
        ("ucDeltaToTjMax", ctypes.c_ubyte),
        ("ucTdpSupported", ctypes.c_ubyte),
        ("ucPowerSupported", ctypes.c_ubyte),
        ("uiStructVersion", ctypes.c_uint),
        ("uiTdp", ctypes.c_uint * 128),
        ("fPower", ctypes.c_float * 128),
        ("fMultipliers", ctypes.c_float * 256),
    ]

class SystemMonitor(QThread):
    metrics_updated = pyqtSignal(dict)
    process_terminated = pyqtSignal()
    
    def __init__(self, pid):
        super().__init__()
        self.pid = pid
        self.running = True
        self.paused = False
        self._is_stopped_manually = False
        self.target_name = None
        self.target_name_norm = ""
        self.target_exe = None
        self.target_exe_norm = None
        
        try:
            target_proc = psutil.Process(pid)
            self.target_name = target_proc.name()
            self.target_name_norm = _normalize_proc_name(self.target_name)
            try:
                self.target_exe = target_proc.exe()
                self.target_exe_norm = _normalize_exe_path(self.target_exe)
            except (psutil.AccessDenied, psutil.ZombieProcess):
                self.target_exe = None
                self.target_exe_norm = None
        except (psutil.NoSuchProcess, psutil.ZombieProcess):
            self.running = False
            return
            
        self.cpu_count = psutil.cpu_count(logical=True) or 1
        self.processes = {} # {pid: psutil.Process} persisted across polling ticks
        self._update_process_list()
        
        # Setup PDH to retrieve process-specific GPU load if hardware sensors are unavailable
        self.hq = None
        self.gpu_counters = []
        self._setup_gpu_counters()
        
        # Setup NVML (NVIDIA) as primary GPU telemetry source
        self.nvml_inited = False
        if pynvml:
            try:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    pynvml.nvmlInit()
                self.nvml_inited = True
            except Exception:
                self.nvml_inited = False

        self.ping_enabled = True
        self._last_net_recv = None
        self._last_net_sent = None
        self._last_net_time = time.monotonic()
        self.current_download_speed = 0.0
        self.current_upload_speed = 0.0
        self._reset_network_counters()

        self.current_ping = "---"
        self.ping_thread = threading.Thread(target=self._ping_loop, daemon=True)
        self.ping_thread.start()

    def _reset_network_counters(self):
        net_io = psutil.net_io_counters()
        if net_io is not None:
            self._last_net_recv = net_io.bytes_recv
            self._last_net_sent = net_io.bytes_sent
        else:
            self._last_net_recv = None
            self._last_net_sent = None
        self._last_net_time = time.monotonic()
        self.current_download_speed = 0.0
        self.current_upload_speed = 0.0

    def _update_network_speed(self):
        now = time.monotonic()
        net_io = psutil.net_io_counters()
        if net_io is None:
            self.current_download_speed = 0.0
            self.current_upload_speed = 0.0
            self._last_net_time = now
            return

        dt = now - self._last_net_time
        if dt > 0 and self._last_net_recv is not None and self._last_net_sent is not None:
            recv_diff = max(0, net_io.bytes_recv - self._last_net_recv)
            sent_diff = max(0, net_io.bytes_sent - self._last_net_sent)
            self.current_download_speed = (recv_diff / dt) / (1024 * 1024)
            self.current_upload_speed = (sent_diff / dt) / (1024 * 1024)
        else:
            self.current_download_speed = 0.0
            self.current_upload_speed = 0.0

        self._last_net_recv = net_io.bytes_recv
        self._last_net_sent = net_io.bytes_sent
        self._last_net_time = now

    def set_ping_enabled(self, enabled):
        self.ping_enabled = enabled
        if enabled:
            # Reset counters when enabled to avoid speed spikes
            self._reset_network_counters()

    def _ping_loop(self):
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        
        while self.running:
            if self.paused or not self.ping_enabled:
                time.sleep(1)
                continue
                
            try:
                result = subprocess.run(
                    ["ping", "-n", "1", "-w", "1000", "8.8.8.8"],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    startupinfo=startupinfo,
                    text=True,
                    encoding='cp866',
                    errors='ignore',
                    creationflags=subprocess.CREATE_NO_WINDOW
                )
                
                if result.returncode == 0:
                    output = result.stdout.lower()
                    if "ttl=" in output:
                        match = re.search(r'(?:время|time)[=<]\s*(\d+)\s*(?:мс|ms)', output, re.IGNORECASE)
                        if match:
                            self.current_ping = f"{match.group(1)} ms"
                        else:
                            self.current_ping = "<1 ms" if "<1" in output else "---"
                    else:
                        self.current_ping = "Err"
                else:
                    self.current_ping = "Err"
            except Exception:
                self.current_ping = "Err"
                
            time.sleep(1)

    def _update_process_list(self):
        current_pids = set()
        changed = False
        for p in psutil.process_iter(['pid', 'name', 'exe']):
            try:
                proc_name_norm = _normalize_proc_name(p.info.get('name'))
                proc_exe_norm = _normalize_exe_path(p.info.get('exe'))

                name_match = bool(self.target_name_norm and proc_name_norm == self.target_name_norm)
                exe_match = bool(self.target_exe_norm and proc_exe_norm and proc_exe_norm == self.target_exe_norm)

                # Group all child/sibling processes (e.g. chrome.exe, Discord.exe, Code.exe)
                if name_match or exe_match:
                    pid = p.info['pid']
                    current_pids.add(pid)
                    if pid not in self.processes:
                        try:
                            p.cpu_percent(interval=None) # Prime CPU baseline once per PID
                        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                            pass
                        self.processes[pid] = p
                        changed = True
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                pass
                
        # Remove terminated processes from tracking
        dead_pids = set(self.processes.keys()) - current_pids
        for pid in dead_pids:
            del self.processes[pid]
            changed = True
            
        return changed

    def _setup_gpu_counters(self):
        if self.hq:
            try:
                win32pdh.CloseQuery(self.hq)
            except Exception:
                pass
            self.hq = None
            self.gpu_counters = []
            
        if not self.processes:
            return
            
        try:
            self.hq = win32pdh.OpenQuery()
            items, instances = win32pdh.EnumObjectItems(None, None, "GPU Engine", win32pdh.PERF_DETAIL_WIZARD)
            
            pids = [str(pid) for pid in self.processes.keys()]
            matching_instances = [inst for inst in instances if any(inst.startswith(f"pid_{pid}_") for pid in pids)]
            
            for inst in matching_instances:
                if "engtype_3D" in inst or "engtype_VideoDecode" in inst or "engtype_VideoEncode" in inst:
                    c_path = win32pdh.MakeCounterPath((None, "GPU Engine", inst, None, 0, "Utilization Percentage"))
                    handle = win32pdh.AddCounter(self.hq, c_path)
                    self.gpu_counters.append(handle)
                    
            if self.gpu_counters:
                win32pdh.CollectQueryData(self.hq)
        except Exception:
            if self.hq:
                try:
                    win32pdh.CloseQuery(self.hq)
                except Exception:
                    pass
                self.hq = None
                self.gpu_counters = []

    def get_gpu_usage_pdh(self):
        if not self.hq or not self.gpu_counters:
            return None
        try:
            win32pdh.CollectQueryData(self.hq)
            total_gpu = 0.0
            valid_samples = 0
            for handle in self.gpu_counters:
                try:
                    _, val = win32pdh.GetFormattedCounterValue(handle, win32pdh.PDH_FMT_DOUBLE)
                    if _is_valid_sensor_value(val, allow_zero=True):
                        total_gpu += float(val)
                        valid_samples += 1
                except Exception:
                    pass
            return total_gpu if valid_samples > 0 else None
        except Exception:
            return None

    def _read_nvml_gpu_metrics(self):
        """Read NVIDIA GPU load, core temperature, and power (Watts) directly via NVML."""
        if not self.nvml_inited or not pynvml:
            return None, None, None

        try:
            if pynvml.nvmlDeviceGetCount() <= 0:
                return None, None, None
            handle = pynvml.nvmlDeviceGetHandleByIndex(0)
        except Exception:
            return None, None, None

        gpu_load = None
        gpu_temp = None
        gpu_power = None

        try:
            util = pynvml.nvmlDeviceGetUtilizationRates(handle)
            if _is_valid_sensor_value(util.gpu, allow_zero=True):
                gpu_load = float(util.gpu)
        except Exception:
            pass

        try:
            temp = pynvml.nvmlDeviceGetTemperature(handle, pynvml.NVML_TEMPERATURE_GPU)
            if _is_valid_sensor_value(temp):
                gpu_temp = float(temp)
        except Exception:
            pass

        try:
            mw = pynvml.nvmlDeviceGetPowerUsage(handle)
            watts = mw / 1000.0
            if _is_valid_sensor_value(watts, allow_zero=True):
                gpu_power = float(watts)
        except Exception:
            pass

        return gpu_load, gpu_temp, gpu_power

    def get_gpu_usage_nvml(self):
        load, _, _ = self._read_nvml_gpu_metrics()
        return load

    def _collect_process_metrics(self):
        """Aggregate CPU % (normalized to logical cores) and RAM (MB) across all tracked PIDs."""
        total_cpu = 0.0
        total_ram_mb = 0.0

        for pid, proc in list(self.processes.items()):
            try:
                try:
                    total_cpu += proc.cpu_percent(interval=None)
                except psutil.AccessDenied:
                    pass

                # Prefer USS (Private Working Set, matching Task Manager Memory column),
                # falling back to RSS (Working Set) when USS requires elevated privileges.
                try:
                    ram = proc.memory_full_info().uss
                except (psutil.AccessDenied, AttributeError):
                    try:
                        ram = proc.memory_info().rss
                    except psutil.AccessDenied:
                        ram = 0

                total_ram_mb += ram / (1024 * 1024)
            except (psutil.NoSuchProcess, psutil.ZombieProcess):
                self.processes.pop(pid, None)

        if self.cpu_count and self.cpu_count > 0:
            total_cpu = min(100.0, max(0.0, total_cpu / self.cpu_count))

        return total_cpu, total_ram_mb

    def run(self):
        computer = None
        try:
            import clr
            import sys
            # Add project root and bundled directories to DLL search paths
            base_dir = getattr(sys, '_MEIPASS', os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            exe_dir = os.path.dirname(sys.executable) if getattr(sys, 'frozen', False) else base_dir
            for p in (base_dir, exe_dir, os.path.dirname(os.path.abspath(__file__))):
                if p not in sys.path:
                    sys.path.append(p)
                
            clr.AddReference("LibreHardwareMonitorLib")
            from LibreHardwareMonitor.Hardware import Computer
            
            computer = Computer()
            computer.IsCpuEnabled = True
            computer.IsGpuEnabled = True
            try:
                computer.Open()
            except Exception as e:
                print(f"Warning: Failed to initialize LHM (possibly missing HidSharp.dll). Fallback to basic metrics. Error: {e}", flush=True)
                computer = None
        except Exception as e:
            print(f"Error loading LibreHardwareMonitorLib: {e}", flush=True)

        def get_lhm_hardware(hw_kind):
            matched = []
            if computer:
                try:
                    for hw in computer.Hardware:
                        if hw_kind in str(hw.HardwareType).lower():
                            matched.append(hw)
                except Exception:
                    pass
            return matched

        loop_count = 0
        try:
            while self.running and self.processes:
                # MAIN OPTIMIZATION: complete idle (0% CPU) while the overlay is hidden
                if self.paused:
                    time.sleep(0.5)
                    continue
                    
                try:
                    # Update process list every 3 seconds to catch new windows/tabs of the application
                    if loop_count > 0 and loop_count % 3 == 0:
                        if self._update_process_list():
                            self._setup_gpu_counters()
                    loop_count += 1
                    
                    total_cpu, total_ram_mb = self._collect_process_metrics()
                            
                    if not self.processes:
                        if not self._is_stopped_manually:
                            self.process_terminated.emit()
                        break
                    
                    try:
                        # CPU temperature & package power via LibreHardwareMonitor
                        lhm_cpus = get_lhm_hardware('cpu')
                        cpu_temp, cpu_power = extract_lhm_cpu_metrics(lhm_cpus)

                        # GPU telemetry: prioritize pynvml (NVIDIA), fall back to LHM ("GPU Core")
                        gpu_load, gpu_temp, gpu_power = self._read_nvml_gpu_metrics()

                        if gpu_load is None or gpu_temp is None or gpu_power is None:
                            lhm_gpus = get_lhm_hardware('gpu')
                            lhm_load, lhm_temp, lhm_power = extract_lhm_gpu_metrics(lhm_gpus)
                            if gpu_load is None:
                                gpu_load = lhm_load
                            if gpu_temp is None:
                                gpu_temp = lhm_temp
                            if gpu_power is None:
                                gpu_power = lhm_power

                        # Process-specific PDH GPU engine utilization as last resort for load only
                        if gpu_load is None:
                            gpu_load = self.get_gpu_usage_pdh()
                    except Exception:
                        gpu_load = None
                        cpu_temp = None
                        gpu_temp = None
                        cpu_power = None
                        gpu_power = None
                    
                    if self.ping_enabled:
                        self._update_network_speed()
                    else:
                        self.current_download_speed = 0.0
                        self.current_upload_speed = 0.0
                    
                    self.metrics_updated.emit({
                        'cpu': total_cpu,
                        'ram': total_ram_mb,
                        'ram_percent': psutil.virtual_memory().percent,
                        'gpu': gpu_load,
                        'cpu_temp': cpu_temp,
                        'gpu_temp': gpu_temp,
                        'cpu_power': cpu_power,
                        'gpu_power': gpu_power,
                        'gpu_sleep': False,
                        'ping': self.current_ping,
                        'download_speed': self.current_download_speed,
                        'upload_speed': self.current_upload_speed
                    })
                    
                    self.msleep(1000) # Update once per second (Qt-native safe sleep)
                    
                except Exception as e:
                    print(f"Error in monitoring loop: {e}", flush=True)
                    self.msleep(1000)
        finally:
            # Guaranteed closing of hardware session on thread exit
            if computer:
                try:
                    computer.Close()
                except Exception:
                    pass
                    
    def pause(self):
        self.paused = True

    def resume(self):
        self._reset_network_counters()
        self.paused = False

    def stop(self):
        self._is_stopped_manually = True
        self.running = False
        if self.hq:
            try:
                win32pdh.CloseQuery(self.hq)
            except: pass
        if self.nvml_inited and pynvml:
            try:
                pynvml.nvmlShutdown()
            except: pass
            self.nvml_inited = False
        self.wait()
