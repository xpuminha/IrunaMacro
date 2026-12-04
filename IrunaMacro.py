import configparser
import os
import queue
import re
import subprocess
import threading
import time
import xml.etree.ElementTree as ET

import keyboard
import mss
import win32gui


ADB_PATH = r"C:\Program Files (x86)\Nox\bin\nox_adb.exe"
TOUCH_DEVICE = "/dev/input/event6"
TAP_INTERVAL_US = 1000
TWO_SECOND_PIXELS = [
    (1, 0), (4, 0), (6, 1), (6, 4),
    (4, 7), (2, 9), (0, 11), (4, 12),
]
TWO_SECOND_COLOR = 0xFFC8C8
TWO_SECOND_TOLERANCE = 35
SKILL_BAR_RGB = (0x00, 0xA1, 0xA1)
SKILL_BAR_TOLERANCE = 25
SHELL_DONE_MARKER = "__IRUNA_DONE__"
SHELL_DONE_PATTERN = re.compile(rf"{SHELL_DONE_MARKER} (\d+)")


class IrunaMacro:
    def __init__(self):
        self.adb_serial = ""
        self.mapped_keys = {}
        self.scene_width = 0
        self.scene_height = 0
        self.screen_width = 0
        self.screen_height = 0
        self.target_hwnd = 0
        self.automation_active = False
        self.automation_phase = ""
        self.skill_bar_seen = False
        self.r_started_at = 0
        self.worker = None
        self.running = True
        self.screen = mss.MSS()
        self.adb_shell: subprocess.Popen | None = None
        self.adb_shell_serial = ""
        self.adb_shell_output: queue.Queue[str | None] = queue.Queue()
        self.adb_shell_lock = threading.Lock()

    def start(self):
        if self.automation_active:
            return

        hwnd = win32gui.GetForegroundWindow()
        title = win32gui.GetWindowText(hwnd)
        if not hwnd or "NoxPlayer1" not in title:
            self.show_status("Ative o NoxPlayer1 antes de iniciar. F10 para.")
            return

        if not self.load_nox_configuration():
            return

        self.target_hwnd = hwnd
        self.automation_active = True
        self.automation_phase = "wait-empty"
        self.skill_bar_seen = False
        self.show_status("Aguardando a barra da skill zerar. F10 para.")
        self.worker = threading.Thread(target=self.automation_loop, daemon=True)
        self.worker.start()

    def stop(self, message="Macro parado."):
        self.automation_active = False
        self.show_status(message)

    def automation_loop(self):
        while self.running and self.automation_active:
            if win32gui.GetForegroundWindow() != self.target_hwnd:
                self.stop("Janela mudou; macro parado.")
                break

            if self.automation_phase == "wait-empty":
                if not self.has_skill_bar():
                    if not self.send_nox_taps([0x51] * 6):
                        self.stop("Falha ao enviar Q ao Nox.")
                        break
                    self.automation_phase = "wait-2sec"
                    self.show_status("Q,Q x3 enviado; tocando W ate 2sec.")
                time.sleep(0.005)

            elif self.automation_phase == "wait-2sec":
                if self.has_two_second_warning():
                    self.automation_phase = "r-loop"
                    self.skill_bar_seen = self.has_skill_bar()
                    self.r_started_at = time.monotonic()
                    self.show_status("2sec: tocando R ate a barra azul terminar.")
                else:
                    if not self.send_nox_taps([0x57] * 5):
                        self.stop("Falha ao enviar W ao Nox.")
                        break
                time.sleep(0.001)

            elif self.automation_phase == "r-loop":
                if self.has_skill_bar():
                    self.skill_bar_seen = True
                elif self.skill_bar_seen:
                    self.automation_phase = "wait-empty"
                    self.show_status("Barra da skill terminou; reiniciando Q.")
                    continue

                if not self.skill_bar_seen and time.monotonic() - self.r_started_at > 5:
                    self.stop("Nao detectei a barra azul apos R; macro parado.")
                    break

                if not self.send_nox_taps([0x52] * 5):
                    self.stop("Falha ao enviar R ao Nox.")
                    break
                time.sleep(0.001)

            else:
                self.stop("Estado do combo invalido; macro parado.")
                break

    def has_two_second_warning(self):
        if not win32gui.IsWindow(self.target_hwnd):
            return False

        win_x, win_y, win_right, win_bottom = win32gui.GetWindowRect(self.target_hwnd)
        win_width = win_right - win_x
        win_height = win_bottom - win_y
        if win_width <= 0 or win_height <= 0:
            return False

        scale_x = win_width / 897
        scale_y = win_height / 523
        required_matches = 7

        origins = [
            (
                win_x + round(392 * scale_x) + round(x_offset * scale_x),
                win_y + round(103 * scale_y) + round(y_offset * scale_y),
            )
            for y_offset in (-1, 0, 1)
            for x_offset in (-1, 0, 1)
        ]
        offsets = [
            (round(pixel_x * scale_x), round(pixel_y * scale_y))
            for pixel_x, pixel_y in TWO_SECOND_PIXELS
        ]

        left = min(x for x, _ in origins) + min(dx for dx, _ in offsets)
        top = min(y for _, y in origins) + min(dy for _, dy in offsets)
        right = max(x for x, _ in origins) + max(dx for dx, _ in offsets) + 1
        bottom = max(y for _, y in origins) + max(dy for _, dy in offsets) + 1
        shot = self.screen.grab({
            "left": left,
            "top": top,
            "width": right - left,
            "height": bottom - top,
        })

        for origin_x, origin_y in origins:
            matches = 0
            for index, (dx, dy) in enumerate(offsets):
                r, g, b = shot.pixel(origin_x + dx - left, origin_y + dy - top)[:3]
                color = (r << 16) | (g << 8) | b
                if self.is_color_near(color, TWO_SECOND_COLOR, TWO_SECOND_TOLERANCE):
                    matches += 1
                if matches + len(offsets) - index < required_matches:
                    break

            if matches >= required_matches:
                return True

        return False

    def has_skill_bar(self):
        region = self.scaled_region(380, 178, 455, 190)
        if region is None:
            return False

        left, top, right, bottom = region
        shot = self.screen.grab({
            "left": left,
            "top": top,
            "width": max(1, right - left),
            "height": max(1, bottom - top),
        })

        target_r, target_g, target_b = SKILL_BAR_RGB
        raw = shot.raw
        for i in range(0, len(raw), 4):
            if (
                abs(raw[i + 2] - target_r) <= SKILL_BAR_TOLERANCE
                and abs(raw[i + 1] - target_g) <= SKILL_BAR_TOLERANCE
                and abs(raw[i] - target_b) <= SKILL_BAR_TOLERANCE
            ):
                return True
        return False

    def scaled_region(self, left, top, right, bottom):
        if not win32gui.IsWindow(self.target_hwnd):
            return None

        win_x, win_y, win_right, win_bottom = win32gui.GetWindowRect(self.target_hwnd)
        win_width = win_right - win_x
        win_height = win_bottom - win_y
        if win_width <= 0 or win_height <= 0:
            return None

        return (
            win_x + round(left * win_width / 897),
            win_y + round(top * win_height / 523),
            win_x + round(right * win_width / 897),
            win_y + round(bottom * win_height / 523),
        )

    @staticmethod
    def is_color_near(color, target, tolerance):
        channels = (
            (color >> 16) & 0xFF,
            (color >> 8) & 0xFF,
            color & 0xFF,
        )
        target_channels = (
            (target >> 16) & 0xFF,
            (target >> 8) & 0xFF,
            target & 0xFF,
        )
        return all(abs(a - b) <= tolerance for a, b in zip(channels, target_channels))

    def load_nox_configuration(self):
        local_app_data = os.environ.get("LOCALAPPDATA")
        if not local_app_data:
            self.show_status("Nao encontrei a pasta LocalAppData do Windows.")
            return False

        nox_root = os.path.join(local_app_data, "Nox")
        nox_config = os.path.join(nox_root, "clone_Nox_1_conf.ini")
        if not os.path.isfile(ADB_PATH) or not os.path.isfile(nox_config):
            self.show_status("Nao encontrei o ADB ou a configuracao do NoxPlayer1.")
            return False

        config = configparser.ConfigParser(interpolation=None)
        try:
            config.read(nox_config)
            adb_port = config.get("setting", "adb_port", fallback="").strip()
            resolution = config.get("setting", "h_resolution", fallback="").strip()
        except configparser.Error:
            adb_port = ""
            resolution = ""

        if not adb_port or not re.fullmatch(r"\d+x\d+", resolution):
            self.show_status("Configuracao de tela/ADB do NoxPlayer1 invalida.")
            return False

        screen_width, screen_height = map(int, resolution.split("x"))
        self.screen_width = screen_width
        self.screen_height = screen_height
        self.adb_serial = f"127.0.0.1:{adb_port}"

        mapping_folder = os.path.join(
            nox_root, "keyboardConfig", "com.asobimo.iruna_en", resolution
        )
        mapping_config = os.path.join(mapping_folder, "conf.ini")
        if not os.path.isfile(mapping_config):
            self.show_status("Nao encontrei o mapeamento do Iruna no NoxPlayer1.")
            return False

        mapping_ini = configparser.ConfigParser(interpolation=None)
        try:
            mapping_ini.read(mapping_config)
            mapping_id = mapping_ini.get("setting", "Nox_1currentID", fallback="").strip()
        except configparser.Error:
            mapping_id = ""

        if not mapping_id:
            self.show_status("Nao encontrei o mapeamento do Iruna no NoxPlayer1.")
            return False

        mapping_path = os.path.join(mapping_folder, mapping_id)
        if not os.path.isfile(mapping_path):
            self.show_status("Arquivo de mapeamento do Iruna nao encontrado.")
            return False

        try:
            root = ET.parse(mapping_path).getroot()
            scene = root.find("./Scene")
            if scene is None:
                raise ValueError("missing scene")

            self.scene_width = int(scene.attrib["width"])
            self.scene_height = int(scene.attrib["height"])
            self.mapped_keys = {}
            for item in root.findall("./Scene/Item"):
                key_node = item.find("./Key")
                point_node = item.find("./Key/Point")
                if key_node is None or point_node is None:
                    continue

                vk = int(key_node.attrib["value"])
                point_parts = (point_node.text or "").strip().split(",")
                if len(point_parts) == 2:
                    self.mapped_keys[vk] = (
                        int(point_parts[0]),
                        int(point_parts[1]),
                    )
        except (ET.ParseError, KeyError, TypeError, ValueError):
            self.show_status("Nao foi possivel ler o mapeamento de teclas do Iruna.")
            return False

        required_keys = {0x51, 0x57, 0x52}
        if (
            self.scene_width <= 0
            or self.scene_height <= 0
            or not required_keys.issubset(self.mapped_keys)
        ):
            self.show_status("Mapeamento invalido: Q, W e R precisam estar configuradas.")
            return False

        if not self.send_adb_shell(f"test -w {TOUCH_DEVICE}", timeout=5):
            self.show_status("O dispositivo de toque do Nox nao esta acessivel.")
            return False

        return True

    def send_nox_taps(self, virtual_keys):
        commands = []
        for vk in virtual_keys:
            point = self.mapped_keys.get(vk)
            if point is None:
                return False

            point_x, point_y = point
            x = round(point_x * self.screen_width / self.scene_width)
            y = round(point_y * self.screen_height / self.scene_height)
            tap_command = (
                f"sendevent {TOUCH_DEVICE} 3 53 {x}; "
                f"sendevent {TOUCH_DEVICE} 3 54 {y}; "
                f"sendevent {TOUCH_DEVICE} 1 325 1; "
                f"sendevent {TOUCH_DEVICE} 1 330 1; "
                f"sendevent {TOUCH_DEVICE} 0 0 0; "
                f"sendevent {TOUCH_DEVICE} 1 330 0; "
                f"sendevent {TOUCH_DEVICE} 1 325 0; "
                f"sendevent {TOUCH_DEVICE} 0 0 0"
            )
            commands.append(tap_command)

        shell_command = (f"; usleep {TAP_INTERVAL_US}; ").join(commands)
        return self.send_adb_shell(shell_command)

    def open_adb_shell(self) -> bool:
        self.close_adb_shell()
        try:
            process = subprocess.Popen(
                [ADB_PATH, "-s", self.adb_serial, "shell"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except OSError:
            return False

        output: queue.Queue[str | None] = queue.Queue()
        threading.Thread(
            target=self.read_adb_shell, args=(process, output), daemon=True
        ).start()
        self.adb_shell = process
        self.adb_shell_serial = self.adb_serial
        self.adb_shell_output = output
        return True

    @staticmethod
    def read_adb_shell(process: subprocess.Popen, output: queue.Queue[str | None]) -> None:
        if process.stdout is not None:
            for line in process.stdout:
                output.put(line.decode(errors="replace").strip())
        output.put(None)

    def close_adb_shell(self) -> None:
        if self.adb_shell is None:
            return
        try:
            self.adb_shell.kill()
        except OSError:
            pass
        self.adb_shell = None

    def send_adb_shell(self, shell_command: str, timeout: float = 10) -> bool:
        if not self.adb_serial:
            return False

        with self.adb_shell_lock:
            if (
                self.adb_shell is None
                or self.adb_shell.poll() is not None
                or self.adb_shell_serial != self.adb_serial
            ):
                if not self.open_adb_shell():
                    return False

            shell = self.adb_shell
            if shell is None or shell.stdin is None:
                return False

            line = f"{shell_command}; echo {SHELL_DONE_MARKER} $?\n"
            try:
                shell.stdin.write(line.encode())
                shell.stdin.flush()
            except (OSError, ValueError):
                self.close_adb_shell()
                return False

            deadline = time.monotonic() + timeout
            while True:
                remaining = deadline - time.monotonic()
                try:
                    output = self.adb_shell_output.get(timeout=max(0, remaining))
                except queue.Empty:
                    output = None
                if output is None:
                    self.close_adb_shell()
                    return False

                match = SHELL_DONE_PATTERN.fullmatch(output)
                if match:
                    return match.group(1) == "0"

    @staticmethod
    def show_status(message):
        print(f"[Iruna Macro] {message}", flush=True)


def main():
    macro = IrunaMacro()
    keyboard.add_hotkey("f2", macro.start)
    keyboard.add_hotkey("f10", lambda: macro.stop())
    print("[Iruna Macro] F2 inicia o combo automatico; F10 para.")
    keyboard.wait()


if __name__ == "__main__":
    main()
