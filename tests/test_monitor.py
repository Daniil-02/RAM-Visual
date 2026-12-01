import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from core import monitor


class FakeSensor:
    def __init__(self, sensor_type, name, value):
        self.SensorType = sensor_type
        self.Name = name
        self.Value = value


class FakeHardware:
    def __init__(self, hw_type, name, sensors, sub_hardware=None):
        self.HardwareType = hw_type
        self.Name = name
        self.Sensors = sensors
        self.SubHardware = sub_hardware or []
        self.update_calls = 0

    def Update(self):
        self.update_calls += 1


class TestHardwareSensorExtraction(unittest.TestCase):
    def test_lhm_cpu_prefers_cpu_package_and_calls_update(self):
        hw = FakeHardware(
            "Cpu",
            "AMD Ryzen",
            [
                FakeSensor("Temperature", "Core #0", 78.0),
                FakeSensor("Temperature", "Core Max", 81.0),
                FakeSensor("Temperature", "Core Average", 50.0),
                FakeSensor("Temperature", "CPU Package", 54.5),
                FakeSensor("Power", "CPU Cores", 18.0),
                FakeSensor("Power", "CPU Package", 27.3),
            ],
        )
        temp, power = monitor.extract_lhm_cpu_metrics([hw])
        self.assertEqual(hw.update_calls, 1)
        self.assertEqual(temp, 54.5)
        self.assertEqual(power, 27.3)

    def test_lhm_cpu_falls_back_to_core_average_only(self):
        hw = FakeHardware(
            "Cpu",
            "Intel Core",
            [
                FakeSensor("Temperature", "Core #0", 72.0),
                FakeSensor("Temperature", "Core Average", 46.0),
                FakeSensor("Power", "CPU Cores", 15.0),
            ],
        )
        temp, power = monitor.extract_lhm_cpu_metrics([hw])
        self.assertEqual(hw.update_calls, 1)
        self.assertEqual(temp, 46.0)
        self.assertIsNone(power)

    def test_lhm_cpu_returns_none_when_unavailable(self):
        hw = FakeHardware(
            "Cpu",
            "NoAdminCPU",
            [
                FakeSensor("Temperature", "CPU Package", None),
                FakeSensor("Temperature", "Core #0", 90.0),
                FakeSensor("Power", "CPU Package", float("nan")),
            ],
        )
        temp, power = monitor.extract_lhm_cpu_metrics([hw])
        self.assertIsNone(temp)
        self.assertIsNone(power)

    def test_lhm_gpu_filters_gpu_core_and_ignores_hotspot_and_memory_junction(self):
        hw = FakeHardware(
            "GpuNvidia",
            "NVIDIA GeForce RTX 3060",
            [
                FakeSensor("Temperature", "GPU Hot Spot", 47.0),
                FakeSensor("Temperature", "GPU Memory Junction", 58.0),
                FakeSensor("Temperature", "GPU Core", 36.0),
                FakeSensor("Load", "GPU Memory Controller", 25.0),
                FakeSensor("Load", "GPU Core", 3.0),
                FakeSensor("Power", "GPU Package", 13.4),
            ],
        )
        load, temp, power = monitor.extract_lhm_gpu_metrics([hw])
        self.assertEqual(hw.update_calls, 1)
        self.assertEqual(load, 3.0)
        self.assertEqual(temp, 36.0)
        self.assertEqual(power, 13.4)

    def test_lhm_gpu_ignores_hotspot_when_core_missing(self):
        hw = FakeHardware(
            "GpuNvidia",
            "NVIDIA GeForce RTX 3060",
            [
                FakeSensor("Temperature", "GPU Hot Spot", 47.0),
                FakeSensor("Temperature", "GPU Memory Junction", 55.0),
            ],
        )
        load, temp, power = monitor.extract_lhm_gpu_metrics([hw])
        self.assertIsNone(load)
        self.assertIsNone(temp)
        self.assertIsNone(power)


class TestSystemMonitorLogic(unittest.TestCase):
    def _make_bare_monitor(self):
        mon = monitor.SystemMonitor.__new__(monitor.SystemMonitor)
        mon.target_name = "Chrome.exe"
        mon.target_name_norm = "chrome.exe"
        mon.target_exe = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
        mon.target_exe_norm = monitor._normalize_exe_path(mon.target_exe)
        mon.cpu_count = 8
        mon.processes = {}
        mon.nvml_inited = False
        mon.hq = None
        mon.gpu_counters = []
        mon._last_net_recv = 0
        mon._last_net_sent = 0
        mon._last_net_time = 100.0
        mon.current_download_speed = 0.0
        mon.current_upload_speed = 0.0
        return mon

    def test_multi_process_aggregation_and_persistent_objects(self):
        mon = self._make_bare_monitor()

        p1 = MagicMock()
        p1.info = {"pid": 101, "name": "chrome.exe", "exe": r"C:\Program Files\Google\Chrome\Application\chrome.exe"}
        p1.cpu_percent.side_effect = [0.0, 40.0]
        p1.memory_full_info.return_value = SimpleNamespace(uss=100 * 1024 * 1024)

        p2 = MagicMock()
        p2.info = {"pid": 102, "name": "CHROME.EXE", "exe": None}
        p2.cpu_percent.side_effect = [0.0, 24.0]
        p2.memory_full_info.side_effect = monitor.psutil.AccessDenied(pid=102)
        p2.memory_info.return_value = SimpleNamespace(rss=50 * 1024 * 1024)

        other = MagicMock()
        other.info = {"pid": 200, "name": "notepad.exe", "exe": None}

        with patch.object(monitor.psutil, "process_iter", return_value=[p1, p2, other]):
            changed = mon._update_process_list()
            self.assertTrue(changed)
            self.assertEqual(set(mon.processes.keys()), {101, 102})
            # Primed once on discovery
            self.assertEqual(p1.cpu_percent.call_count, 1)
            self.assertEqual(p2.cpu_percent.call_count, 1)

            # Second discovery tick keeps existing Process objects intact
            changed_again = mon._update_process_list()
            self.assertFalse(changed_again)
            self.assertIs(mon.processes[101], p1)
            self.assertIs(mon.processes[102], p2)

        total_cpu, total_ram_mb = mon._collect_process_metrics()
        # (40.0 + 24.0) / 8 logical cores = 8.0%
        self.assertAlmostEqual(total_cpu, 8.0, places=4)
        self.assertAlmostEqual(total_ram_mb, 150.0, places=4)

    def test_nvml_gpu_metrics_reading(self):
        mon = self._make_bare_monitor()
        mon.nvml_inited = True

        fake_nvml = MagicMock()
        fake_nvml.NVML_TEMPERATURE_GPU = 0
        fake_nvml.nvmlDeviceGetCount.return_value = 1
        fake_nvml.nvmlDeviceGetHandleByIndex.return_value = "handle0"
        fake_nvml.nvmlDeviceGetUtilizationRates.return_value = SimpleNamespace(gpu=3)
        fake_nvml.nvmlDeviceGetTemperature.return_value = 36
        fake_nvml.nvmlDeviceGetPowerUsage.return_value = 13200

        with patch.object(monitor, "pynvml", fake_nvml):
            load, temp, power = mon._read_nvml_gpu_metrics()

        self.assertEqual(load, 3.0)
        self.assertEqual(temp, 36.0)
        self.assertAlmostEqual(power, 13.2, places=3)

    def test_network_speed_uses_monotonic_dt(self):
        mon = self._make_bare_monitor()
        mon._last_net_recv = 1_000_000
        mon._last_net_sent = 500_000
        mon._last_net_time = 100.0

        fake_counters = SimpleNamespace(
            bytes_recv=1_000_000 + 4 * 1024 * 1024,
            bytes_sent=500_000 + 2 * 1024 * 1024,
        )
        with patch.object(monitor.time, "monotonic", return_value=102.0), \
             patch.object(monitor.psutil, "net_io_counters", return_value=fake_counters):
            mon._update_network_speed()

        self.assertAlmostEqual(mon.current_download_speed, 2.0, places=4)
        self.assertAlmostEqual(mon.current_upload_speed, 1.0, places=4)


if __name__ == "__main__":
    unittest.main()
