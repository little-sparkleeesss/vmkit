"""vmkit - 无头 VM 起停 + 串口操作 + base 镜像构建工具包。

能力:
  - 构建可独立启动的 Alpine raw 镜像(自定义包 + 烘焙文件 + ttyS0 autologin)
  - 从 base 镜像稀疏克隆起 N 个 VM,挂 QEMU socket,mcast 虚拟 L2 总线 / slirp
  - 经串口(unix socket)登录、跑命令、做断言(expect/send,无 mgmt NIC)
  - VM 组生命周期:launch / stop / pids

设计:rootless KVM(`/dev/kvm` 用户可写)、raw 盘(非 qcow2)、零 host 网络影响(无 host bridge/tap)。
非 Alpine 登录流程需自行适配 login_*;串口驱动本身 OS 无关。

用法见同目录 README.md。
"""
from __future__ import annotations
import base64, fcntl, json, math, stat, uuid
from contextlib import contextmanager, ExitStack
import errno, os, re, select, socket, subprocess, time, signal, shutil, shlex, tempfile, urllib.parse, sys, hashlib, tarfile
from datetime import datetime, timezone

# ---- .env 加载(机器/敏感配置;不覆盖已 export 的环境变量)----
def _load_env(start: str | None = None) -> None:
    """从 start(默认 CWD)向上查找 .env,把 KEY=VALUE 以 setdefault 注入 os.environ。
    无 .env 则无操作。供 VMKIT_ISO 等机器/敏感配置经 .env(.gitignore 排除)提供。"""
    d = os.path.abspath(start or os.getcwd())
    while True:
        p = os.path.join(d, ".env")
        if os.path.isfile(p):
            try:
                with open(p, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if not line or line.startswith("#") or "=" not in line:
                            continue
                        k, _, v = line.partition("=")
                        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
            except OSError:
                pass
            break
        parent = os.path.dirname(d)
        if parent == d:
            break
        d = parent


_load_env()

# ---- 默认值(可被环境变量/.env 覆盖)----
# ISO 路径必须显式提供:设 $VMKIT_ISO(.env 或 export)或 build_base(iso=...)。两者皆无则 build_base 报错。
DEFAULT_ISO = os.environ.get("VMKIT_ISO")
SLIRP_IP = "10.0.2.15"      # QEMU user-net 默认 guest IP
SLIRP_GW = "10.0.2.2"       # = host(供 guest wget host HTTP)
SLIRP_DNS = "10.0.2.3"

# apk 源:$VMKIT_APK_REPOS(逗号或空白分隔)覆盖;缺省 USTC v3.24 main+community。
# 换镜像/版本:改 .env 的 VMKIT_APK_REPOS(换版本改 URL 里的版本号即可)。常用镜像(以 v3.24 为例):
#   官方: https://dl-cdn.alpinelinux.org/alpine/v3.24/main,https://dl-cdn.alpinelinux.org/alpine/v3.24/community
#   USTC: https://mirrors.ustc.edu.cn/alpine/v3.24/main,https://mirrors.ustc.edu.cn/alpine/v3.24/community
#   阿里: https://mirrors.aliyun.com/alpine/v3.24/main,https://mirrors.aliyun.com/alpine/v3.24/community
#   清华: https://mirrors.tuna.tsinghua.edu.cn/alpine/v3.24/main,https://mirrors.tuna.tsinghua.edu.cn/alpine/v3.24/community
# 更多镜像见 https://mirrorz.org/site(各镜像可用性因网络而异,自行测试)。
DEFAULT_APK_REPOS = (
    [r for r in os.environ.get("VMKIT_APK_REPOS", "").replace(",", "\n").split() if r]
    or [
        "https://mirrors.ustc.edu.cn/alpine/v3.24/main",
        "https://mirrors.ustc.edu.cn/alpine/v3.24/community",
    ]
)


class Timeout(Exception):
    pass


# ===================== 本地镜像与运行环境检查 =====================
def load_image(name: str, images_dir: str = "images") -> dict:
    """读取本地镜像描述并解析路径. 不构建镜像, 不启动 VM."""
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", name):
        raise ValueError(f"invalid image name: {name!r}")
    directory = os.path.abspath(os.path.join(images_dir, name))
    path = os.path.join(directory, "image.json")
    with open(path, encoding="utf-8") as f:
        image = json.load(f)
    if not isinstance(image, dict):
        raise ValueError(f"{path}: expected a JSON object")
    if image.setdefault("name", name) != name:
        raise ValueError(f"{path}: name must match directory {name}")
    for key, choices in (("format", ("raw", "qcow2")), ("transport", ("serial", "ssh"))):
        if image.get(key) not in choices:
            raise ValueError(f"{path}: {key} must be {' or '.join(choices)}")
    for key, default in (("memory", 256), ("cpus", 1)):
        value = image.setdefault(key, default)
        if type(value) is not int or value <= 0:
            raise ValueError(f"{path}: {key} must be a positive integer")
    files = ["disk"]
    if image["transport"] == "ssh":
        user = image.setdefault("user", "root")
        if not isinstance(user, str) or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", user):
            raise ValueError(f"{path}: invalid SSH user")
        if "keyfile" in image:
            files.append("keyfile")
    for key in files:
        value = image.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{path}: {key} must be a non-empty path")
        image[key] = os.path.abspath(os.path.join(directory, value))
        if not os.path.isfile(image[key]) or not os.access(image[key], os.R_OK):
            raise ValueError(f"{path}: {key} is not a readable file: {image[key]}")
    return image


def _probe_kvm():
    """暂停启动一个空盘 VM, 实测覆盖盘、串口和 KVM. 不执行 guest 代码."""
    with tempfile.TemporaryDirectory(prefix="vmkit-doctor-") as directory:
        base = os.path.join(directory, "base.raw")
        disk = os.path.join(directory, "overlay.qcow2")
        sock = os.path.join(directory, "serial.sock")
        with open(base, "xb") as f:
            f.truncate(1024 * 1024)
        subprocess.run(["qemu-img", "create", "-q", "-f", "qcow2", "-F", "raw", "-b", base, disk],
                       capture_output=True, check=True, timeout=10)
        machine = QemuVM("vmkit-doctor", serial_sock=sock, mem=128,
                         disks=[{"path": disk, "format": "qcow2"}],
                         extra=["-S", "-nic", "none", "-qmp", "stdio"])
        commands = b'\n'.join([b'{"execute":"qmp_capabilities"}',
                               b'{"execute":"query-kvm","id":"kvm"}', b'{"execute":"quit"}', b''])
        with subprocess.Popen(machine._cmd(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, start_new_session=True) as proc:
            try:
                deadline = time.monotonic() + 10
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as serial:
                    serial.settimeout(1)
                    while proc.poll() is None:
                        if time.monotonic() >= deadline:
                            raise Timeout("QEMU serial socket timeout")
                        try:
                            serial.connect(sock)
                            break
                        except (FileNotFoundError, ConnectionRefusedError):
                            time.sleep(0.05)
                    else:
                        _, error = proc.communicate(timeout=1)
                        raise RuntimeError(f"QEMU exited before serial connect: {os.fsdecode(error).strip()}")
                    output, error = proc.communicate(commands, timeout=10)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
        if proc.returncode:
            raise RuntimeError(f"QEMU exited (rc={proc.returncode}): {os.fsdecode(error).strip()}")
        for line in output.splitlines():
            reply = json.loads(line)
            if isinstance(reply, dict) and reply.get("id") == "kvm":
                status = reply.get("return")
                if isinstance(status, dict) and status.get("enabled") is True:
                    return
                raise RuntimeError(f"QMP query-kvm: {reply}")
        raise RuntimeError("missing QMP query-kvm response")


def doctor(image: str | None = None, *, deep: bool = False) -> dict:
    """只检查一次性 VM 运行依赖, 不检查构建工具或连接 guest."""
    checks = []
    tools = ["qemu-system-x86_64", "qemu-img"]
    if image is not None:
        try:
            spec = load_image(image)
        except (OSError, ValueError) as error:
            checks.append(dict(name="image", ok=False, detail=str(error)))
        else:
            checks.append(dict(name="image", ok=True, detail=f"{image} ({spec['transport']})"))
            if spec["transport"] == "ssh":
                tools.append("ssh")
    for tool in tools:
        path = shutil.which(tool)
        checks.append(dict(name=tool, ok=bool(path), detail=path or "not found in PATH"))
    kvm = os.access("/dev/kvm", os.R_OK | os.W_OK)
    checks.append(dict(name="kvm", ok=kvm, detail="/dev/kvm" if kvm else "need read/write access to /dev/kvm"))
    if deep:
        if not all(item["ok"] for item in checks if item["name"] in ("qemu-system-x86_64", "qemu-img", "kvm")):
            checks.append(dict(name="deep", ok=False, detail="skipped: missing QEMU or KVM access"))
        else:
            try:
                _probe_kvm()
            except (OSError, ValueError, Timeout, RuntimeError, subprocess.SubprocessError) as error:
                checks.append(dict(name="deep", ok=False, detail=str(error)))
            else:
                checks.append(dict(name="deep", ok=True, detail="qcow2 overlay, serial socket, KVM enabled"))
    return {"ok": all(item["ok"] for item in checks), "checks": checks}


# ===================== 串口驱动 =====================
def _positive_timeout(timeout):
    if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
            or timeout <= 0 or (isinstance(timeout, float) and not math.isfinite(timeout))):
        raise ValueError("timeout must be a positive finite number")
    return timeout


def _shell_command(command, timeout):
    _positive_timeout(timeout)
    if isinstance(command, str):
        if not command:
            raise ValueError("expected a non-empty command")
        script = command
    elif isinstance(command, (list, tuple)):
        if not command or not all(isinstance(arg, str) for arg in command):
            raise ValueError("argv must be a non-empty list of strings")
        script = shlex.join(command)
    else:
        raise ValueError("command must be a shell string or argv list")
    if "\0" in script:
        raise ValueError("NUL in command")
    return script


def _prepare_serial_command(command, timeout):
    script = _shell_command(command, timeout)
    # 避免命令中的控制字符干扰 tty. 尾部哨兵防止命令替换吃掉末尾换行.
    encoded = base64.b64encode((script + ".").encode()).decode()
    token = uuid.uuid4().hex
    line = (f"v=$(printf %s {encoded} | base64 -d) && "
            f"printf '%s:begin\\n' {token} && sh -c \"${{v%.}}\" </dev/null; "
            f"printf '%s:end:%d\\n' {token} $?")
    if len(line) >= 4096:
        raise ValueError("command exceeds serial line limit")
    # 起止标记不会出现在回显中. 必须收到完整退出码和换行, 不能只取首位.
    start = token.encode() + rb":begin\r?\n"
    end = token.encode() + rb":end:(\d+)\r?\n"
    return line, start, end


class Console:
    """连一个 QEMU unix-socket 串口,提供 expect/send。"""

    def __init__(self, sock_path: str, log_path: str | None = None):
        self.sock_path = sock_path
        self.buf = bytearray()
        self.log = open(log_path, "ab") if log_path else None
        self._startup_check = None
        self._eof = False

    def connect(self, timeout: float = 30.0):
        deadline = time.monotonic() + timeout

        while True:
            if self._startup_check:
                self._startup_check()
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                s.setblocking(False)
                try:
                    s.connect(self.sock_path)
                except BlockingIOError as error:
                    # AF_UNIX EAGAIN means the queue is full, not a pending connection.
                    if error.errno not in (errno.EINPROGRESS, errno.EALREADY):
                        raise
                    while True:
                        left = deadline - time.monotonic()
                        if left <= 0:
                            raise Timeout(f"timeout connecting to {self.sock_path}")
                        if select.select([], [s], [], min(left, 0.05))[1]:
                            code = s.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                            if code:
                                raise OSError(code, os.strerror(code))
                            break
                        if self._startup_check:
                            self._startup_check()
            except BaseException as error:
                s.close()
                busy = isinstance(error, BlockingIOError) and error.errno == errno.EAGAIN
                if not busy and not isinstance(error, (FileNotFoundError, ConnectionRefusedError)):
                    raise
                left = deadline - time.monotonic()
                if left <= 0:
                    if busy:
                        raise Timeout(f"timeout connecting to {self.sock_path}") from error
                    raise
                time.sleep(min(left, 0.05))
            else:
                self.s = s
                self._eof = False
                return

    def _drain(self, timeout: float, *, first_chunk: bool = False) -> bytes:
        if self._eof:
            return b""
        end = time.monotonic() + timeout
        got = bytearray()
        while True:
            remaining = end - time.monotonic()
            if remaining <= 0:
                break
            r, _, _ = select.select([self.s], [], [], min(remaining, 0.5))
            if not r:
                if got:
                    break
                continue
            try:
                chunk = self.s.recv(8192)
            except BlockingIOError:
                continue
            if not chunk:
                self._eof = True
                break
            got += chunk
            if self.log:
                self.log.write(chunk); self.log.flush()
            if first_chunk:
                break
        if got:
            self.buf += got
        return bytes(got)

    def read_until(self, pattern, timeout: float = 30.0) -> bytes:
        """读到正则命中,返回命中前+命中段(并从 buf 移除). 超时抛 Timeout,对端断开抛 ConnectionError."""
        if isinstance(pattern, str):
            pattern = pattern.encode("latin-1")
        rx = re.compile(pattern, re.DOTALL)
        end = time.monotonic() + timeout
        while True:
            if self._startup_check:
                self._startup_check()
            m = rx.search(self.buf)
            if m:
                matched = bytes(self.buf[: m.end()])
                del self.buf[: m.end()]
                return matched
            if self._eof:
                raise ConnectionError("serial connection closed while waiting for output")
            remaining = end - time.monotonic()
            if remaining <= 0:
                raise Timeout(f"timeout waiting for {pattern!r}; tail={bytes(self.buf[-300:])!r}")
            self._drain(min(0.5, remaining))

    def expect(self, pattern, timeout: float = 30.0) -> bytes:
        return self.read_until(pattern, timeout)

    def send(self, data) -> None:
        if isinstance(data, str):
            data = data.encode("latin-1")
        self.s.sendall(data)

    def run(self, command, timeout: float = 30, check: bool = False):
        """字符串按 shell 执行, 参数列表按 argv 执行. 返回 CompletedProcess."""
        prepared = _prepare_serial_command(command, timeout)
        return self._run_prepared(prepared, command, timeout, check)

    def _run_prepared(self, prepared, command, timeout: float, check: bool):
        line, start, end = prepared
        self.sendline(line)
        try:
            raw = self.read_until(end, timeout=timeout)
        except Timeout:
            self.buf.clear()
            raise
        begin = re.search(start, raw)
        finish = re.search(end, raw)
        if not begin:
            raise RuntimeError("serial command framing failed; guest requires base64 -d")
        text = raw[begin.end():finish.start()].replace(b"\r\n", b"\n").decode("utf-8", "replace")
        result = subprocess.CompletedProcess(command, int(finish.group(1)), text)
        if check:
            result.check_returncode()
        return result

    def sendline(self, line: str = "") -> None:
        self.send(line + "\n")

    def close(self):
        try: self.s.close()
        except Exception: pass
        if self.log: self.log.close()


# ===================== QEMU 启停 =====================
def create_overlay(base: str, overlay: str, backing_format: str = "qcow2",
                   size: str | None = None) -> str:
    """基于 base 创建 qcow2 写时复制覆盖盘（供一次性 VM 使用）。"""
    cmd = ["qemu-img", "create", "-q", "-f", "qcow2", "-b", base,
           "-F", backing_format, overlay]
    if size:
        cmd.append(size)
    subprocess.run(cmd, check=True)
    return overlay


def port_free(host: str, port: int) -> bool:
    """端口是否可绑定（未被其他 VM hostfwd/进程占用）。"""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind((host, port))
        return True
    except OSError:
        return False


def assert_port_free(host: str, port: int) -> None:
    if not port_free(host, port):
        raise RuntimeError(f"端口 {host}:{port} 已被占用，可能有 VM 在跑")


def make_seed_iso(out_iso: str, *, user_data: str, meta_data: str,
                  volume_label: str = "cidata") -> str:
    """把 cloud-init NoCloud 的 user-data/meta-data 内容打包成 seed ISO（mkisofs/genisoimage）。

    内容由调用方拼好传入（字符串），vmkit 负责落盘 + 生成 ISO；返回 out_iso。
    供 build_fedora_cloud 与外部 shell 编排（seed-iso CLI）共用。
    """
    mkiso = next((x for x in ("mkisofs", "genisoimage") if shutil.which(x)), None)
    if not mkiso:
        raise RuntimeError("需要 host 装 mkisofs 或 genisoimage 生成 cloud-init seed ISO")
    d = tempfile.mkdtemp(prefix="vmkit-seed-")
    try:
        with open(os.path.join(d, "user-data"), "w") as f:
            f.write(user_data)
        with open(os.path.join(d, "meta-data"), "w") as f:
            f.write(meta_data)
        if subprocess.run([mkiso, "-quiet", "-o", out_iso,
                           "-V", volume_label, "-R", "-J", d]).returncode:
            raise RuntimeError(f"{mkiso} 生成 seed ISO 失败")
    finally:
        shutil.rmtree(d, ignore_errors=True)
    return out_iso


def _qemu_value(value):
    """Escape one value in QEMU comma-separated options, never a whole argv item."""
    return str(value).replace(',', ',,')


_MAC_RE = re.compile(r"(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}")


def _valid_mac(mac):
    return isinstance(mac, str) and _MAC_RE.fullmatch(mac) is not None


def _validate_disks(disks, label='disk'):
    if disks is None:
        return []
    try:
        entries = list(disks)
    except TypeError:
        raise ValueError(f'{label} must be a list of disk dictionaries') from None
    for i, disk in enumerate(entries):
        if (not isinstance(disk, dict) or not disk.get('path') or not disk.get('format')
                or disk.keys() - {'path', 'format', 'if', 'index', 'extra'}):
            raise ValueError(f'{label}[{i}]: disk requires path and format; optional: if, index, extra')
    return entries


def _validate_nic(nic):
    if (not isinstance(nic, dict) or not isinstance(nic.get('netdev'), str)
            or not nic['netdev'] or nic.keys() - {'netdev', 'mac', 'hostfwd'}):
        raise ValueError('NIC requires netdev; optional: mac, hostfwd')
    if 'mac' in nic and not _valid_mac(nic['mac']):
        raise ValueError(f"invalid MAC address: {nic['mac']!r}")
    _netdev_id(nic['netdev'])


class QemuVM:
    """启动/停止一个 QEMU VM(KVM;盘格式可配;串口走 unix socket 或 file)。

      - disks: [{"path", "format", "if"?, "index"?, "extra"?}].
      - machine: 如 "q35";None 则不传。
      - serial: 完整 -serial 参数(如 "file:/x.log"), 与 serial_sock 互斥.
      - nics[].hostfwd: 追加进 user netdev(如 "hostfwd=tcp:127.0.0.1:2222-:22")。
      - daemonize/pidfile: 加 -daemonize -pidfile;is_alive/kill 走 pidfile。
      - kvm/cpu/no_reboot/boot/display: 可配,缺省=现状。
    """

    def __init__(self, name: str, *, serial_sock: str | None = None, disks=None,
                 cdrom: str | None = None, nics=None, mem: int = 256, smp: int = 1,
                 fw_cfg=None, extra=None, log_path: str | None = None,
                 qemu: str = "qemu-system-x86_64",
                 machine: str | None = None, serial: str | None = None,
                 daemonize: bool = False, pidfile: str | None = None,
                 kvm: bool = True, cpu: str = "host", no_reboot: bool = True,
                 boot: str | None = None, display: str = "none"):
        self.name = name
        if serial_sock is not None and serial is not None:
            raise ValueError('choose serial_sock or serial, not both')
        self.serial_sock = serial_sock
        self.disks = _validate_disks(disks)
        self.cdrom = cdrom
        if nics is None:
            self.nics = []
        else:
            try:
                self.nics = list(nics)          # [{netdev, mac?, hostfwd?}]
            except TypeError:
                raise ValueError('nics must be a list of NIC dictionaries') from None
        for nic in self.nics:
            _validate_nic(nic)
        self.mem = mem
        self.smp = smp
        self.fw_cfg = fw_cfg or []      # [(name, val, "string"|"file")] -- QEMU 通用能力,按需注入
        self.extra = extra or []
        self.log_path = log_path
        self.qemu = qemu
        self.machine = machine
        self.serial = serial
        self.daemonize = daemonize
        self.pidfile = pidfile
        self.kvm = kvm
        self.cpu = cpu
        self.no_reboot = no_reboot
        self.boot = boot
        self.display = display
        self.proc = None
        self.logf = None

    @classmethod
    def from_spec(cls, name: str, spec: dict):
        """从 spec dict 构造(供 CLI `qemu start <name> <spec.json>` 等用)。"""
        return cls(name, **spec)

    @staticmethod
    def _drive_arg(i: int, d: dict) -> str:
        path, fmt = d['path'], d['format']
        iface = d.get('if', 'virtio')
        index = d.get("index", i)
        s = f"file={_qemu_value(path)},if={iface},format={fmt},index={index}"
        extra = d.get("extra")
        if extra:
            s += f",{extra}"
        return s

    def _cmd(self) -> list[str]:
        c = [self.qemu]
        if self.kvm:
            c += ["-enable-kvm"]
        c += ["-cpu", self.cpu, "-m", str(self.mem), "-smp", str(self.smp),
              "-display", self.display]
        if self.no_reboot:
            c += ["-no-reboot"]
        c += ["-name", self.name]
        if self.serial is None and self.serial_sock:
            c += ['-chardev', f'socket,id=vmkit_uart,path={_qemu_value(self.serial_sock)},server=on,wait=off',
                  '-serial', 'chardev:vmkit_uart']
        else:
            c += ['-serial', self.serial or 'none']
        c += ['-monitor', 'none']
        if self.machine:
            c += ["-machine", self.machine]
        for i, d in enumerate(self.disks):
            c += ["-drive", self._drive_arg(i, d)]
        if self.cdrom:
            c += ["-cdrom", self.cdrom]
        boot = self.boot or ("d" if self.cdrom else None)
        if boot:
            c += ["-boot", boot]
        for nic in self.nics:
            netdev = nic["netdev"]
            hf = nic.get("hostfwd")
            if hf:
                netdev = f"{netdev},{hf}"
            c += ["-netdev", netdev]
            dev = f"virtio-net-pci,netdev={_netdev_id(netdev)}"
            if nic.get("mac"):
                dev += f",mac={nic['mac']}"
            c += ["-device", dev]
        for name, val, kind in self.fw_cfg:
            if kind == "string":
                c += ["-fw_cfg", f"name={name},string={val}"]
            else:
                c += ["-fw_cfg", f"name={name},file={_qemu_value(val)}"]
        if self.daemonize:
            c += ["-daemonize"]
        if self.pidfile:
            c += ["-pidfile", self.pidfile]
        c += self.extra
        return c

    def _read_pid(self) -> int | None:
        if not self.pidfile:
            return None
        try:
            with open(self.pidfile) as f:
                return int(f.read().strip())
        except (OSError, ValueError):
            return None

    def start(self, *, clean_serial: bool = True, pass_fds=()):
        if self.serial_sock and clean_serial:
            try: os.unlink(self.serial_sock)
            except FileNotFoundError: pass
        if self.pidfile:
            try: os.unlink(self.pidfile)
            except FileNotFoundError: pass
        self.logf = open(self.log_path, "ab") if self.log_path else None
        self.proc = subprocess.Popen(self._cmd(),
                                     stdout=self.logf or subprocess.DEVNULL,
                                     stderr=subprocess.STDOUT if self.logf else subprocess.DEVNULL,
                                     pass_fds=pass_fds, start_new_session=True)
        if self.daemonize and self.pidfile:
            # -daemonize 会二次 fork,pidfile 稍后才出现;等它(或 launcher 提前退出=失败)
            for _ in range(50):
                if self._read_pid() is not None:
                    break
                if self.proc.poll() is not None:
                    break
                time.sleep(0.1)
        return self.proc

    def is_alive(self) -> bool:
        pid = self._read_pid()
        if self.daemonize and pid is not None:
            try:
                os.kill(pid, 0)
                return True
            except (ProcessLookupError, PermissionError):
                return False
        return self.proc is not None and self.proc.poll() is None

    def kill(self):
        pid = self._read_pid()
        if self.daemonize and pid is not None:
            try: os.killpg(os.getpgid(pid), signal.SIGTERM)
            except (ProcessLookupError, PermissionError): pass
            try: os.kill(pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError): pass
        elif self.proc and self.proc.poll() is None:
            try: os.killpg(os.getpgid(self.proc.pid), signal.SIGTERM)
            except ProcessLookupError: pass
        for _ in range(20):            # 等退出(最多 5s)
            if not self.is_alive():
                break
            time.sleep(0.25)
        if self.is_alive():
            pid2 = self._read_pid() or (self.proc.pid if self.proc else None)
            if pid2:
                try: os.kill(pid2, signal.SIGKILL)
                except (ProcessLookupError, PermissionError): pass
        try: self.logf.close()
        except Exception: pass
        if self.serial_sock:
            try: os.unlink(self.serial_sock)
            except FileNotFoundError: pass
        # 停止后清掉 pidfile，避免后续 status 读到陈旧 PID（被复用时会误报 running）
        if self.pidfile:
            try: os.unlink(self.pidfile)
            except FileNotFoundError: pass

    def wait_exit(self, timeout: float = 300.0) -> bool:
        """等 VM 退出（最多 timeout 秒）；已退出返回 True。"""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not self.is_alive():
                return True
            time.sleep(2)
        return False

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.kill()
        return False


def _netdev_id(netdev_spec: str) -> str:
    for part in netdev_spec.split(","):
        if part.startswith("id="):
            return part[3:]
    raise ValueError(f"netdev spec 缺 id=: {netdev_spec}")


# ===================== 串口 shell 辅助 =====================
def login_alpine(con: Console, boot_timeout: float = 120.0, *, wake: bool = True):
    """从串口登录 root shell 并设唯一提示符 SHELL>。
    兼容:base 镜像(ttyS0 autologin,直接出 :~#)、live ISO(出 login:)。"""
    # Fresh boots must not interrupt the SYSLINUX countdown with a newline.
    if wake:
        con.send("\n")
    m = con.read_until(rb"(:~# |login: |SHELL> )", timeout=boot_timeout)
    if m.rstrip().endswith(b"login:"):
        con.sendline("root")
        try:
            con.read_until(rb"# ", timeout=10)
        except Timeout:
            con.read_until(rb"Password: ", timeout=3)
            con.sendline("")
            con.read_until(rb"# ", timeout=10)
    con.sendline("set +o emacs 2>/dev/null; set +o vi 2>/dev/null; export PS1='SHELL> '")
    con.read_until(rb"SHELL> ", timeout=5)


# ===================== 一次性串口 VM =====================
def _local_path(local):
    try:
        path = os.fspath(local)
    except TypeError:
        raise ValueError('expected a local path') from None
    if not isinstance(path, str) or not path or '\0' in path:
        raise ValueError('expected a non-empty local path')
    if path != '/':
        path = path.rstrip('/') or '/'
    return path


def _check_local_source(local):
    path = _local_path(local)
    if not os.path.lexists(path):
        raise ValueError(f'local source not found: {path}')
    return path


def _open_directory_nofollow(path):
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open('/' if os.path.isabs(path) else '.', flags)
    try:
        for part in path.split('/'):
            if part in ('', '.'):
                continue
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def _check_local_target(local):
    path = _local_path(local)
    if os.path.basename(path) in ('', '.', '..'):
        raise ValueError('expected a local file or directory path')
    parent = os.path.dirname(path) or '.'
    os.close(_open_directory_nofollow(parent))
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        pass
    else:
        if stat.S_ISLNK(st.st_mode):
            raise ValueError(f'refusing to overwrite symlink: {path}')
    return path


def _check_transfer(remote, timeout):
    _positive_timeout(timeout)
    if (not isinstance(remote, str) or not remote.startswith('/') or remote.endswith('/')
            or '\0' in remote or remote.rsplit('/', 1)[-1] in ('', '.', '..')):
        raise ValueError('expected an absolute guest path')


def _map_archive_member(name, base):
    """Strip the archive's top-level name and map it to the local target basename."""
    if not isinstance(name, str) or '\0' in name or name.startswith('/'):
        raise ValueError(f'unsafe archive member path: {name!r}')
    raw = name.split('/')
    if any(part == '..' for part in raw):
        raise ValueError(f'unsafe archive member path: {name!r}')
    parts = [part for part in raw if part not in ('', '.')]
    if not parts:
        raise ValueError(f'unsafe archive member path: {name!r}')
    mapped = '/'.join((base, *parts[1:]))
    if (os.path.normpath(mapped) != mapped or os.path.isabs(mapped)
            or mapped in ('.', '..') or mapped.startswith('../')):
        raise ValueError(f'unsafe archive member path: {name!r}')
    return mapped


def _validate_archive_member(member, base):
    if not (member.isreg() or member.isdir() or member.issym() or member.islnk()):
        raise ValueError(f'unsupported archive member type: {member.name!r}')
    mapped = _map_archive_member(member.name, base)
    if member.islnk():
        member.linkname = _map_archive_member(member.linkname, base)
        if not (member.linkname == base or member.linkname.startswith(base + '/')):
            raise ValueError(f'unsafe archive hardlink target: {member.linkname!r}')
    elif member.issym():
        target = member.linkname
        if not isinstance(target, str) or not target or '\0' in target or target.startswith('/'):
            raise ValueError(f'unsafe archive symlink target: {target!r}')
        link_dir = mapped.rsplit('/', 1)[0] if '/' in mapped else ''
        resolved = os.path.normpath(os.path.join(link_dir or '.', target))
        if os.path.isabs(resolved) or resolved in ('.', '..') or resolved.startswith('../'):
            raise ValueError(f'unsafe archive symlink target: {target!r}')
        if '/' in mapped and not (resolved == base or resolved.startswith(base + '/')):
            raise ValueError(f'unsafe archive symlink target: {target!r}')
    member.name = mapped


def _tar_extract(tar, member, parent, set_attrs):
    try:
        tar.extract(member, path=parent, set_attrs=set_attrs, filter='tar')
    except TypeError as error:
        if 'filter' not in str(error):
            raise
        tar.extract(member, path=parent, set_attrs=set_attrs)


def _merge_directory(source, destination):
    with os.scandir(source) as entries:
        for entry in entries:
            src = entry.path
            dst = os.path.join(destination, entry.name)
            src_is_dir = entry.is_dir(follow_symlinks=False)
            try:
                st = os.lstat(dst)
            except FileNotFoundError:
                os.replace(src, dst)
                continue
            if stat.S_ISLNK(st.st_mode):
                os.unlink(dst)
                os.replace(src, dst)
            elif stat.S_ISDIR(st.st_mode):
                if not src_is_dir:
                    raise IsADirectoryError(dst)
                _merge_directory(src, dst)
            else:
                if src_is_dir:
                    raise NotADirectoryError(dst)
                os.replace(src, dst)


def _commit_extracted(source, destination):
    try:
        st = os.lstat(destination)
    except FileNotFoundError:
        os.replace(source, destination)
        return
    if stat.S_ISLNK(st.st_mode):
        raise ValueError(f'refusing to overwrite symlink: {destination}')
    if stat.S_ISDIR(st.st_mode):
        if not stat.S_ISDIR(os.lstat(source).st_mode):
            raise IsADirectoryError(destination)
        _merge_directory(source, destination)
    else:
        if stat.S_ISDIR(os.lstat(source).st_mode):
            raise NotADirectoryError(destination)
        os.replace(source, destination)


def _remove_tree(path):
    for root, dirs, _ in os.walk(path):
        if not os.path.islink(root):
            try:
                os.chmod(root, 0o700)
            except OSError:
                pass
        for name in dirs:
            child = os.path.join(root, name)
            if not os.path.islink(child):
                try:
                    os.chmod(child, 0o700)
                except OSError:
                    pass
    shutil.rmtree(path, ignore_errors=True)


# ===================== 主机侧锁与等待反馈 =====================
_PROGRESS_DELAY = 0.5
_PROGRESS_INTERVAL = 1.0
_TRANSFER_TIMEOUT = 900
_QGA_PROBE_TIMEOUT = 1.5
_QGA_BUSY_HINT = ('qemu-guest-agent is not available or not running; install and enable '
                  'qemu-guest-agent in the guest for concurrent transfers and commands')


class _LockBusy(RuntimeError):
    pass


class _QgaUnavailable(RuntimeError):
    pass


def _stderr_isatty():
    try:
        return bool(sys.stderr.isatty())
    except (AttributeError, OSError, ValueError):
        return False


class _ProgressNotice:
    """Waiting notices go to stderr only and never interfere with stdout."""

    def __init__(self):
        mode = os.environ.get('VMKIT_PROGRESS', 'auto').strip().lower()
        if mode not in ('auto', 'always', 'never'):
            mode = 'auto'
        tty = _stderr_isatty()
        self.dynamic = tty and mode != 'never'
        self.enabled = mode == 'always' or (mode == 'auto' and tty)
        self.start = time.monotonic()
        self._shown = False
        self._last = 0.0
        self._disabled = False

    def _write(self, text):
        if self._disabled:
            return
        try:
            sys.stderr.write(text)
            sys.stderr.flush()
        except (BrokenPipeError, OSError, ValueError, AttributeError):
            self._disabled = True

    def waiting(self, text):
        if not self.enabled or self._disabled:
            return
        now = time.monotonic()
        elapsed = now - self.start
        if elapsed < _PROGRESS_DELAY:
            return
        line = f'{text}, {int(elapsed)}s...'
        if self.dynamic:
            self._write('\r' + line)
            self._shown = True
        else:
            if self._shown and now - self._last < _PROGRESS_INTERVAL:
                return
            self._write(line + '\n')
            self._shown = True
            self._last = now

    def close(self):
        if self.dynamic and self._shown and not self._disabled:
            self._write('\r\x1b[K')
        self._shown = False


def _format_lock_holder(holder):
    if not isinstance(holder, dict):
        return ''
    parts = []
    pid = holder.get('pid')
    if type(pid) is int and pid > 0:
        parts.append(f'pid {pid}')
    op = holder.get('op')
    if isinstance(op, str) and op:
        parts.append(op)
    return f" ({', '.join(parts)})" if parts else ''


def _open_lock_file(path, *, dir_fd=None):
    flags = os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW
    if dir_fd is None:
        fd = os.open(path, flags, 0o600)
    else:
        fd = os.open(path, flags, 0o600, dir_fd=dir_fd)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            raise RuntimeError(f'unsafe lock file: {path}')
    except BaseException:
        os.close(fd)
        raise
    return fd


def _write_lock_holder(fd, op, instance=None):
    data = {'pid': os.getpid(), 'op': op, 'time': time.time()}
    if instance is not None:
        data['instance'] = instance
    raw = json.dumps(data, separators=(',', ':')).encode()
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        os.ftruncate(fd, 0)
        view = memoryview(raw)
        while view:
            count = os.write(fd, view)
            view = view[count:]
    except OSError:
        pass


def _read_lock_holder(fd):
    try:
        raw = os.pread(fd, 4096, 0)
        data = json.loads(raw.decode('utf-8', 'replace'))
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _clear_lock_holder(fd):
    try:
        os.ftruncate(fd, 0)
    except OSError:
        pass


@contextmanager
def _flock_held(fd, *, instance, op, blocking, timeout=None, deadline=None, check=None,
                reason_fn, hint=''):
    if deadline is None and timeout is not None:
        deadline = time.monotonic() + timeout
    notice = _ProgressNotice()
    acquired = False
    try:
        while True:
            if check is not None:
                check()
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except BlockingIOError:
                pass
            holder = _read_lock_holder(fd)
            reason = reason_fn(holder)
            if not blocking:
                message = reason + (f'; {hint}' if hint else '')
                raise _LockBusy(message)
            now = time.monotonic()
            if deadline is not None and now >= deadline:
                message = f'waiting for {instance}: {reason} timed out'
                if hint:
                    message += f'; {hint}'
                raise Timeout(message)
            notice.waiting(f'waiting for {instance}: {reason}')
            delay = 0.05
            if deadline is not None:
                delay = min(delay, max(0.001, deadline - now))
            time.sleep(delay)
        _write_lock_holder(fd, op, instance)
        notice.close()
        yield
    finally:
        notice.close()
        if acquired:
            _clear_lock_holder(fd)
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)


@contextmanager
def _serial_lock(sock, *, instance, op, blocking, timeout=None, deadline=None, check=None,
                 hint=''):
    fd = _open_lock_file(sock + '.lock')
    with _flock_held(fd, instance=instance, op=op, blocking=blocking, timeout=timeout,
                     deadline=deadline, check=check, hint=hint,
                     reason_fn=lambda h: 'serial console busy' + _format_lock_holder(h)):
        yield


@contextmanager
def _qga_lock_fd(fd, *, instance, op, blocking, timeout=None, deadline=None, check=None):
    with _flock_held(fd, instance=instance, op=op, blocking=blocking, timeout=timeout,
                     deadline=deadline, check=check,
                     reason_fn=lambda h: 'another transfer in progress' + _format_lock_holder(h)):
        yield


# ===================== QEMU Guest Agent 最小客户端 =====================
class _QgaError(RuntimeError):
    pass


class _QgaCommandError(_QgaError):
    pass


class _QgaClient:
    """Stdlib-only subset of the QGA JSON protocol (single client socket)."""

    def __init__(self, path):
        self.path = path
        self.sock = None
        self.buf = bytearray()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    def close(self):
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None

    def _remaining(self, deadline):
        left = deadline - time.monotonic()
        if left <= 0:
            raise Timeout('qemu-guest-agent timeout')
        return left

    def _send(self, data, deadline):
        if self.sock is None:
            raise _QgaError('qemu-guest-agent not connected')
        self.sock.settimeout(self._remaining(deadline))
        try:
            self.sock.sendall(data)
        except socket.timeout as error:
            raise Timeout('qemu-guest-agent timeout') from error
        except OSError as error:
            raise _QgaError(f'qemu-guest-agent disconnected: {error}') from error

    def _read_line(self, deadline):
        while True:
            newline = self.buf.find(b'\n')
            if newline >= 0:
                line = bytes(self.buf[:newline])
                del self.buf[:newline + 1]
                return line
            if len(self.buf) > 1024 * 1024:
                raise _QgaError('oversized qemu-guest-agent response')
            if self.sock is None:
                raise _QgaError('qemu-guest-agent not connected')
            self.sock.settimeout(self._remaining(deadline))
            try:
                chunk = self.sock.recv(65536)
            except socket.timeout as error:
                raise Timeout('qemu-guest-agent timeout') from error
            except OSError as error:
                raise _QgaError(f'qemu-guest-agent disconnected: {error}') from error
            if not chunk:
                raise _QgaError('qemu-guest-agent disconnected')
            self.buf += chunk

    def connect(self, timeout):
        deadline = time.monotonic() + timeout
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.settimeout(self._remaining(deadline))
            sock.connect(self.path)
        except socket.timeout as error:
            sock.close()
            raise Timeout('qemu-guest-agent timeout') from error
        except OSError:
            sock.close()
            raise
        self.sock = sock

    def handshake(self, timeout):
        deadline = time.monotonic() + timeout
        sync_id = int.from_bytes(os.urandom(8), 'big') & ((1 << 63) - 1)
        msg = json.dumps({'execute': 'guest-sync-delimited',
                          'arguments': {'id': sync_id}}, separators=(',', ':')).encode() + b'\n'
        self._send(b'\xff' + msg, deadline)
        saw_sentinel = False
        while True:
            raw = self._read_line(deadline)
            if b'\xff' in raw:
                raw = raw.rsplit(b'\xff', 1)[1]
                saw_sentinel = True
            if not saw_sentinel:
                continue
            if not raw.strip():
                continue
            try:
                obj = json.loads(raw.decode('utf-8'))
            except (ValueError, UnicodeDecodeError):
                saw_sentinel = False
                continue
            if isinstance(obj, dict) and obj.get('return') == sync_id and 'error' not in obj:
                return sync_id
            saw_sentinel = False

    def call(self, command, arguments=None, timeout=5.0):
        deadline = time.monotonic() + timeout
        request = {'execute': command}
        if arguments is not None:
            request['arguments'] = arguments
        data = json.dumps(request, separators=(',', ':')).encode() + b'\n'
        self._send(data, deadline)
        while True:
            raw = self._read_line(deadline)
            if not raw.strip():
                continue
            try:
                obj = json.loads(raw.decode('utf-8'))
            except (ValueError, UnicodeDecodeError) as error:
                raise _QgaError(f'invalid qemu-guest-agent response: {error}') from error
            if not isinstance(obj, dict):
                raise _QgaError('invalid qemu-guest-agent response')
            if 'event' in obj:
                continue
            if 'error' in obj:
                err = obj.get('error')
                if isinstance(err, dict):
                    desc = err.get('desc') or err.get('class') or 'error'
                else:
                    desc = str(err)
                raise _QgaCommandError(desc)
            if 'return' in obj:
                return obj['return']

    def probe(self, timeout=None):
        timeout = _QGA_PROBE_TIMEOUT if timeout is None else timeout
        deadline = time.monotonic() + timeout
        self.connect(self._remaining(deadline))
        self.handshake(self._remaining(deadline))
        self.call('guest-ping', timeout=self._remaining(deadline))
        info = self.call('guest-info', timeout=self._remaining(deadline))
        if not isinstance(info, dict):
            return False
        commands = info.get('supported_commands')
        if not isinstance(commands, list):
            return False
        enabled = set()
        for item in commands:
            if isinstance(item, dict) and item.get('enabled') is True and isinstance(item.get('name'), str):
                enabled.add(item['name'])
        return {'guest-exec', 'guest-exec-status'} <= enabled

    def exec_start(self, script, timeout):
        result = self.call('guest-exec', {'path': '/bin/sh', 'arg': ['-c', script],
                                          'capture-output': True}, timeout=timeout)
        if not isinstance(result, dict):
            raise _QgaError('invalid guest-exec response')
        pid = result.get('pid')
        if type(pid) is not int or pid <= 0:
            raise _QgaError('guest-exec did not return a pid')
        return pid

    def exec_status(self, pid, timeout):
        status = self.call('guest-exec-status', {'pid': pid}, timeout=timeout)
        if not isinstance(status, dict):
            raise _QgaError('invalid guest-exec-status response')
        return status


def _qga_probe(path, timeout=_QGA_PROBE_TIMEOUT):
    if not path:
        return False
    try:
        with _QgaClient(path) as client:
            return client.probe(timeout=timeout)
    except (Timeout, OSError, ValueError, _QgaError):
        return False


def _qga_output(status, limit=512):
    for key in ('err-data', 'out-data'):
        value = status.get(key) if isinstance(status, dict) else None
        if not isinstance(value, str) or not value:
            continue
        try:
            raw = base64.b64decode(value, validate=False)
        except (ValueError, TypeError):
            continue
        text = raw.decode('utf-8', 'replace').strip()
        if text:
            return text[-limit:]
    return ''


def _qga_transfer_error(status):
    exitcode = status.get('exitcode')
    sig = status.get('signal')
    if sig is not None or exitcode == 137:
        return Timeout('guest transfer watchdog expired')
    if exitcode == 42:
        return RuntimeError('missing vmkit.transfer port; check CONFIG_VIRTIO_CONSOLE and virtio_console')
    detail = _qga_output(status)
    message = f'guest file transfer failed (rc={exitcode}); check path, permissions and tar'
    if detail:
        message += f'; output: {detail!r}'
    return RuntimeError(message)


class _TransferSession:
    def __init__(self, con, token, upload, remaining):
        self.con = con
        self.data = None
        self.upload = upload
        self.remaining = remaining
        self.marker = re.compile(token.encode() + rb':(?:ready|end:(\d+))\r?\n')
        self.ready = False
        self.end_rc = None
        self.write_done = False
        self.data_eof = False

    def _error(self, rc):
        if rc == 42:
            return RuntimeError('missing vmkit.transfer port; check CONFIG_VIRTIO_CONSOLE and virtio_console')
        if rc == 137:
            return Timeout('guest transfer watchdog expired')
        return RuntimeError(f'guest file transfer failed (rc={rc}); check path, permissions and tar')

    def _handle_marker(self, match):
        if match.group(1) is None:
            if self.ready or self.end_rc is not None:
                raise RuntimeError('invalid transfer header')
            self.ready = True
            return
        rc = int(match.group(1))
        if self.end_rc is not None:
            raise RuntimeError('invalid transfer header')
        self.end_rc = rc
        if rc != 0:
            raise self._error(rc)
        if not self.ready:
            raise RuntimeError('invalid transfer header')
        if self.upload and not self.write_done:
            raise RuntimeError('guest file transfer failed: upload ended before data stream finished')

    def _process_markers(self):
        while True:
            match = self.marker.search(bytes(self.con.buf))
            if not match:
                break
            del self.con.buf[:match.end()]
            self._handle_marker(match)
        if len(self.con.buf) > 65536:
            raise RuntimeError('excessive transfer control output')

    def _drain_control(self):
        if not self.con._drain(0.1, first_chunk=True):
            raise RuntimeError('control serial disconnected')
        self._process_markers()

    def wait_ready(self):
        while not self.ready:
            self._process_markers()
            if self.ready:
                return
            timeout = min(self.remaining(), 0.25)
            readable, _, _ = select.select([self.con.s], [], [], timeout)
            if self.con.s in readable:
                self._drain_control()

    def write_all(self, data):
        view = memoryview(data)
        while view:
            self._process_markers()
            if self.end_rc is not None:
                raise RuntimeError('guest file transfer failed: upload ended before data stream finished')
            timeout = min(self.remaining(), 0.25)
            readable, writable, _ = select.select([self.con.s], [self.data], [], timeout)
            if self.con.s in readable:
                self._drain_control()
            if view and self.data in writable:
                try:
                    count = self.data.send(view[:65536])
                except BlockingIOError:
                    continue
                except OSError as error:
                    raise RuntimeError('transfer port disconnected') from error
                if not count:
                    raise RuntimeError('transfer port disconnected')
                view = view[count:]

    def finish_upload(self):
        try:
            self.data.shutdown(socket.SHUT_WR)
        except OSError as error:
            raise RuntimeError('transfer port disconnected') from error
        self.write_done = True
        self._process_markers()

    def wait_end(self):
        while self.end_rc is None:
            self._process_markers()
            if self.end_rc is not None:
                break
            if self.con._eof:
                raise RuntimeError('control serial disconnected')
            timeout = min(self.remaining(), 0.25)
            readable, _, _ = select.select([self.con.s], [], [], timeout)
            if self.con.s in readable:
                self._drain_control()
        if self.end_rc != 0:
            raise self._error(self.end_rc)
        if not self.ready:
            raise RuntimeError('invalid transfer header')

    def read_data(self, size):
        if size <= 0 or self.data_eof:
            return b''
        while True:
            self._process_markers()
            timeout = min(self.remaining(), 0.25)
            readable, _, _ = select.select([self.con.s, self.data], [], [], timeout)
            if self.con.s in readable:
                self._drain_control()
            if self.data in readable:
                try:
                    chunk = self.data.recv(min(size, 65536))
                except BlockingIOError:
                    continue
                except OSError as error:
                    raise RuntimeError('transfer port disconnected') from error
                if not chunk:
                    self.data_eof = True
                    return b''
                return chunk


class _TransferWriter:
    def __init__(self, session):
        self.session = session

    def write(self, data):
        self.session.write_all(data)
        return len(data)


class _TransferReader:
    def __init__(self, session):
        self.session = session

    def read(self, size=-1):
        if size is None or size < 0:
            chunks = []
            while chunk := self.session.read_data(65536):
                chunks.append(chunk)
            return b''.join(chunks)
        if size == 0:
            return b''
        return self.session.read_data(size)


class _AgentTransferSession:
    def __init__(self, qga, pid, data, token, upload, remaining, deadline):
        self.qga = qga
        self.pid = pid
        self.data = data
        self.upload = upload
        self.remaining = remaining
        self.deadline = deadline
        self.marker = re.compile(token.encode() + rb':ready\r?\n')
        self.buf = bytearray()
        self.ready = False
        self.status = None
        self.data_eof = False
        self.write_done = False
        self.last_poll = 0.0

    def _exit_error(self, status):
        exitcode = status.get('exitcode')
        if status.get('signal') is not None or exitcode == 137:
            return Timeout('guest transfer watchdog expired')
        if exitcode == 42:
            return RuntimeError('missing vmkit.transfer port; check CONFIG_VIRTIO_CONSOLE and virtio_console')
        if exitcode == 0:
            return None
        return _qga_transfer_error(status)

    def _poll_status_safe(self):
        if self.status is not None:
            return self.status
        try:
            status = self.qga.exec_status(self.pid, self.remaining())
        except _QgaCommandError as error:
            raise RuntimeError(f'qemu-guest-agent command failed: {error}') from error
        except (_QgaError, OSError) as error:
            raise RuntimeError(f'qemu-guest-agent disconnected: {error}') from error
        if status.get('exited'):
            self.status = status
        return status

    def _pump_data(self, timeout):
        if timeout < 0:
            timeout = 0
        try:
            readable, _, _ = select.select([self.data], [], [], timeout)
        except (OSError, ValueError) as error:
            raise RuntimeError('transfer port disconnected') from error
        if self.data not in readable:
            return False
        try:
            chunk = self.data.recv(65536)
        except BlockingIOError:
            return False
        except OSError as error:
            raise RuntimeError('transfer port disconnected') from error
        if not chunk:
            self.data_eof = True
        else:
            self.buf += chunk
        return True

    def wait_ready(self):
        while True:
            match = self.marker.search(bytes(self.buf))
            if match:
                del self.buf[:match.end()]
                self.ready = True
                return
            if len(self.buf) > 65536:
                raise RuntimeError('excessive transfer control output')
            now = time.monotonic()
            if now - self.last_poll >= 0.05:
                status = self._poll_status_safe()
                self.last_poll = now
                if status.get('exited'):
                    error = self._exit_error(status)
                    if error is not None:
                        raise error
                    # The guest can exit right after writing ready (and tar data).
                    # Drain already-forwarded bytes before concluding it is missing.
                    while True:
                        match = self.marker.search(bytes(self.buf))
                        if match:
                            del self.buf[:match.end()]
                            self.ready = True
                            return
                        if self.data_eof or not self._pump_data(min(self.remaining(), 0.05)):
                            raise RuntimeError('guest file transfer failed: missing ready marker')
            if self.data_eof:
                status = self._poll_status_safe()
                if status.get('exited'):
                    error = self._exit_error(status)
                    if error is not None:
                        raise error
                    raise RuntimeError('guest file transfer failed: missing ready marker')
                raise RuntimeError('transfer port disconnected')
            self._pump_data(min(self.remaining(), 0.05))

    def write_all(self, data):
        view = memoryview(data)
        while view:
            now = time.monotonic()
            if now - self.last_poll >= 0.1:
                status = self._poll_status_safe()
                self.last_poll = now
                if status.get('exited'):
                    error = self._exit_error(status)
                    if error is not None:
                        raise error
                    raise RuntimeError('guest file transfer failed: upload ended before data stream finished')
            timeout = min(self.remaining(), 0.05)
            try:
                _, writable, _ = select.select([], [self.data], [], timeout)
            except (OSError, ValueError) as error:
                raise RuntimeError('transfer port disconnected') from error
            if self.data not in writable:
                continue
            try:
                count = self.data.send(view[:65536])
            except BlockingIOError:
                continue
            except OSError as error:
                try:
                    status = self._poll_status_safe()
                except Timeout:
                    raise
                except RuntimeError:
                    status = None
                if status and status.get('exited'):
                    mapped = self._exit_error(status)
                    if mapped is not None:
                        raise mapped
                raise RuntimeError('transfer port disconnected') from error
            if not count:
                raise RuntimeError('transfer port disconnected')
            view = view[count:]

    def finish_upload(self):
        try:
            self.data.shutdown(socket.SHUT_WR)
        except OSError as error:
            raise RuntimeError('transfer port disconnected') from error
        self.write_done = True

    def wait_end(self):
        while True:
            status = self._poll_status_safe()
            if status.get('exited'):
                error = self._exit_error(status)
                if error is not None:
                    raise error
                if not self.ready:
                    raise RuntimeError('invalid transfer header')
                if self.upload and not self.write_done:
                    raise RuntimeError('guest file transfer failed: upload ended before data stream finished')
                return
            left = self.remaining()
            time.sleep(min(0.05, left))

    def read_data(self, size):
        if size <= 0:
            return b''
        while True:
            if self.buf:
                chunk = bytes(self.buf[:size])
                del self.buf[:size]
                return chunk
            if self.data_eof:
                if self.status is None:
                    status = self._poll_status_safe()
                    if status.get('exited'):
                        error = self._exit_error(status)
                        if error is not None:
                            raise error
                return b''
            if self.status is not None:
                if not self._pump_data(min(self.remaining(), 0.05)):
                    return b''
                continue
            now = time.monotonic()
            if now - self.last_poll >= 0.1:
                status = self._poll_status_safe()
                self.last_poll = now
                if status.get('exited'):
                    error = self._exit_error(status)
                    if error is not None:
                        raise error
                    continue
            self._pump_data(min(self.remaining(), 0.1))


def _build_agent_script(remote, token, upload, remaining_secs):
    script = (
        f'set -e; path={shlex.quote(remote)}; tag={token}; '
        'for dev in /sys/class/virtio-ports/*; do '
        'if [ "$(cat "$dev/name" 2>/dev/null)" = vmkit.transfer ]; then '
        'port=/dev/${dev##*/}; break; fi; done; '
        'test -c "${port:-}" || exit 42; '
        'exec 3<>"$port"; '
    )
    if upload:
        script += (
            'dir=${path%/*}; [ -n "$dir" ] || dir=/; '
            'mkdir -p "$dir"; '
            'printf "%s:ready\\n" "$tag" >&3; '
            'tar -xf - -C "$dir" <&3'
        )
    else:
        script += (
            'dir=${path%/*}; [ -n "$dir" ] || dir=/; name=${path##*/}; '
            'printf "%s:ready\\n" "$tag" >&3; '
            'exec tar cf - -C "$dir" "$name" >&3'
        )
    encoded = base64.b64encode(script.encode()).decode()
    return (f'v=$(printf %s {encoded} | base64 -d) && '
            f'timeout -s KILL {math.ceil(remaining_secs)} sh -c "$v"')


def _stream_upload(session, local, remote):
    writer = _TransferWriter(session)
    tar = tarfile.open(fileobj=writer, mode='w|', format=tarfile.GNU_FORMAT)
    try:
        tar.add(local, arcname=remote.rsplit('/', 1)[-1])
        tar.close()
    except BaseException:
        try:
            tar.close()
        except BaseException:
            pass
        raise
    session.finish_upload()
    session.wait_end()


def _stream_download(session, local):
    parent, base = os.path.split(local)
    parent = parent or '.'
    tar = None
    work = tempfile.mkdtemp(prefix='.vmkit-', dir=parent)
    try:
        tar = tarfile.open(fileobj=_TransferReader(session), mode='r|')
        directories = []
        for member in tar:
            _validate_archive_member(member, base)
            is_dir = member.isdir()
            _tar_extract(tar, member, work, not is_dir)
            if is_dir:
                directories.append(member)
        session.wait_end()
        source = os.path.join(work, base)
        if not os.path.lexists(source):
            raise RuntimeError('guest tar stream did not contain the requested path')
        _commit_extracted(source, os.path.join(parent, base))
        for member in sorted(directories, key=lambda m: m.name.count('/'), reverse=True):
            target = os.path.join(parent, member.name)
            if os.path.isdir(target) and not os.path.islink(target):
                _tar_extract(tar, member, parent, True)
    except (tarfile.TarError, EOFError) as error:
        raise RuntimeError(f'invalid guest tar stream: {error}') from error
    finally:
        if tar is not None:
            try:
                tar.close()
            except Exception:
                pass
        _remove_tree(work)


_QGA_AUTO = object()


class Guest:
    """由 vm() 提供的临时 guest. 串口将 stdout 和 stderr 合并为文本."""

    def __init__(self, machine, console, log_dir, *, instance=None, instance_info=None,
                 qga_socket=_QGA_AUTO, qga_dir=None, instance_name=None):
        self.machine = machine
        self.console = console
        self.log_dir = log_dir
        self._instance = instance
        self._instance_info = instance_info
        self._qga_setting = qga_socket
        self._qga_dir = qga_dir
        self._instance_name = instance_name
        self._lock_op = 'cp' if machine is None else 'transfer'
        self._agent_supported = None
        self.failed = False
        self.upload_failed = False
        self.collect_failed = False

    def get(self, remote: str, local, timeout: float = 900):
        """把 guest 路径(文件/目录/符号链接)作为 tar 流取回到本地精确路径, 覆盖已有目标."""
        try:
            _check_transfer(remote, timeout)
            local = _check_local_target(local)
            self._transfer(remote, local, False, timeout)
        except BaseException:
            self.failed = self.collect_failed = True
            raise

    def put(self, local, remote: str, timeout: float = 900):
        """把本地路径(文件/目录/符号链接)作为 tar 流上传到 guest 精确路径, 覆盖/合并已有目标."""
        try:
            _check_transfer(remote, timeout)
            local = _check_local_source(local)
            self._transfer(remote, local, True, timeout)
        except BaseException:
            self.failed = self.upload_failed = True
            raise

    def _transfer_agent(self, qga_path, path, local, remote, upload, token, remaining, deadline):
        client = _QgaClient(qga_path)
        data = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            try:
                client.connect(min(5.0, remaining()))
                client.handshake(min(5.0, remaining()))
            except Timeout as error:
                try:
                    remaining()
                except Timeout:
                    raise
                raise _QgaUnavailable(f'qemu-guest-agent timeout: {error}') from error
            except (OSError, _QgaError) as error:
                raise _QgaUnavailable(f'qemu-guest-agent unavailable: {error}') from error
            try:
                data.settimeout(min(5.0, remaining()))
                data.connect(path)
            except socket.timeout as error:
                try:
                    remaining()
                except Timeout:
                    raise
                raise RuntimeError('transfer port disconnected') from error
            except OSError as error:
                raise RuntimeError('transfer port disconnected') from error
            data.setblocking(False)
            script = _build_agent_script(remote, token, upload, remaining())
            try:
                pid = client.exec_start(script, timeout=remaining())
            except _QgaCommandError as error:
                raise _QgaUnavailable(f'guest-exec unavailable: {error}') from error
            except (OSError, _QgaError) as error:
                raise _QgaUnavailable(f'qemu-guest-agent unavailable: {error}') from error
            except Timeout as error:
                try:
                    remaining()
                except Timeout:
                    raise
                raise _QgaUnavailable(f'qemu-guest-agent timeout: {error}') from error
            session = _AgentTransferSession(client, pid, data, token, upload, remaining, deadline)
            session.wait_ready()
            if upload:
                _stream_upload(session, local, remote)
            else:
                _stream_download(session, local)
        finally:
            client.close()
            try:
                data.close()
            except OSError:
                pass

    def _transfer(self, remote, local, upload, timeout):
        if upload:
            local = _check_local_source(local)
        else:
            local = _check_local_target(local)
        deadline = time.monotonic() + timeout
        token = uuid.uuid4().hex
        con = self.console
        instance = None
        info = None
        if self.machine is None:
            if self._instance is not None:
                instance = self._instance
                info = self._instance_info if self._instance_info is not None else instance.read()
            else:
                if con is None:
                    raise RuntimeError('serial console unavailable')
                instance = _Instance(os.path.basename(con.sock_path)[:-5], self.log_dir)
                info = instance.read()
            path = instance._transfer_socket(info)
            if not path:
                raise RuntimeError('no Virtio Serial port; recreate the instance with up')
            if info['socket'] != VMGroup._identity(instance.sock, stat.S_IFSOCK):
                raise RuntimeError('instance socket ownership changed')
            qga_path = None if self._qga_setting is _QGA_AUTO else self._qga_setting
            qga_dir = self._qga_dir or info.get('logs') or self.log_dir
        else:
            path = os.path.join(self.log_dir, 'transfer.sock')
            if self._qga_setting is _QGA_AUTO:
                qga_path = os.path.join(self.log_dir, 'qga.sock')
            else:
                qga_path = self._qga_setting
            qga_dir = self._qga_dir or self.log_dir

        def remaining():
            _check_startup(self.machine, 'transfer')
            left = deadline - time.monotonic()
            if left <= 0:
                raise Timeout('Virtio Serial transfer timed out')
            return left

        name = self._instance_name
        if not name:
            machine_name = getattr(self.machine, 'name', None) if self.machine is not None else None
            if isinstance(machine_name, str) and machine_name:
                name = machine_name
            else:
                name = os.path.basename(os.path.normpath(self.log_dir)) or 'vm'

        agent_error = None
        if qga_path and self._agent_supported is not False:
            lock_fd = None
            try:
                if self.machine is None and instance is not None and info is not None:
                    with instance._log_directory(info) as logs_fd:
                        lock_fd = _open_lock_file('qga.lock', dir_fd=logs_fd)
                else:
                    lock_fd = _open_lock_file(os.path.join(qga_dir, 'qga.lock'))
            except (FileNotFoundError, NotADirectoryError):
                self._agent_supported = False
                qga_path = None
            if lock_fd is not None:
                with _qga_lock_fd(lock_fd, instance=name, op=self._lock_op, blocking=True,
                                  deadline=deadline,
                                  check=lambda: _check_startup(self.machine, 'transfer')):
                    if self._agent_supported is None:
                        probe_timeout = min(_QGA_PROBE_TIMEOUT, remaining())
                        self._agent_supported = _qga_probe(qga_path, probe_timeout)
                    if self._agent_supported:
                        try:
                            self._transfer_agent(qga_path, path, local, remote, upload,
                                                 token, remaining, deadline)
                            return
                        except _QgaUnavailable as error:
                            agent_error = error
                            self._agent_supported = False

        if con is None:
            detail = f': {agent_error}' if agent_error else ''
            raise _QgaUnavailable(f'qemu-guest-agent is unavailable{detail}')

        # The guest opens the data port inside the watchdog, not in its parent.
        # Only short control messages go over ttyS0, never file data.
        script = (
            f'set -e; path={shlex.quote(remote)}; tag={token}; '
            'for dev in /sys/class/virtio-ports/*; do '
            'if [ "$(cat "$dev/name" 2>/dev/null)" = vmkit.transfer ]; then '
            'port=/dev/${dev##*/}; break; fi; done; '
            'test -c "${port:-}" || exit 42; '
        )
        if upload:
            script += (
                'dir=${path%/*}; [ -n "$dir" ] || dir=/; '
                'mkdir -p "$dir"; exec 3<"$port"; '
                'printf "%s:ready\\n" "$tag"; '
                'tar -xf - -C "$dir" <&3'
            )
        else:
            script += (
                'dir=${path%/*}; [ -n "$dir" ] || dir=/; name=${path##*/}; '
                'printf "%s:ready\\n" "$tag"; '
                'exec tar cf - -C "$dir" "$name" >"$port"'
            )
        encoded = base64.b64encode(script.encode()).decode()
        line = (f'v=$(printf %s {encoded} | base64 -d) && timeout -s KILL {math.ceil(remaining())} sh -c "$v"; '
                f"printf '\\n%s:end:%d\\n' {token} $?")
        if len(line) >= 4096:
            raise ValueError('guest path exceeds serial line limit')
        session = _TransferSession(con, token, upload, remaining)

        @contextmanager
        def transfer_session():
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as data:
                data.settimeout(min(5, remaining()))
                data.connect(path)
                data.setblocking(False)
                session.data = data
                con.sendline(line)
                try:
                    yield session
                except BaseException:
                    # A blocked guest writer may not notice a closed host socket.
                    if session.end_rc is None:
                        try:
                            con.send(b'\x03')
                        except OSError:
                            pass
                    raise

        with transfer_session():
            session.wait_ready()
            if upload:
                _stream_upload(session, local, remote)
            else:
                _stream_download(session, local)

    def run(self, command, timeout: float = 30, check: bool = False):
        """字符串按 shell 执行, 参数列表按 argv 执行. 返回 CompletedProcess."""
        if self.console is None:
            raise RuntimeError('serial console unavailable')
        con = self.console
        prepared = _prepare_serial_command(command, timeout)
        previous = con._startup_check
        con._startup_check = lambda: _check_startup(self.machine, 'command')
        try:
            result = con._run_prepared(prepared, command, timeout, check)
            self.failed |= result.returncode != 0
            return result
        except BaseException:
            self.failed = True
            raise
        finally:
            con._startup_check = previous


def _stop_foreground(machine):
    proc = machine.proc
    try:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
    finally:
        if machine.logf:
            machine.logf.close()


def _transfer_args(directory):
    transfer = _qemu_value(os.path.join(directory, 'transfer.sock'))
    qga = _qemu_value(os.path.join(directory, 'qga.sock'))
    return ['-device', 'virtio-serial-pci',
            '-chardev', f'socket,id=transfer,path={transfer},server=on,wait=off',
            '-device', 'virtserialport,chardev=transfer,name=vmkit.transfer',
            '-chardev', f'socket,id=qga,path={qga},server=on,wait=off',
            '-device', 'virtserialport,chardev=qga,name=org.qemu.guest_agent.0']


def _kernel_args(kernel, initrd, append):
    if kernel is None:
        if initrd is not None or append is not None:
            raise ValueError('--initrd and --append require --kernel')
        return []
    if not isinstance(append, str) or not append.strip() or '\0' in append:
        raise ValueError('--kernel requires explicit --append (include console=ttyS0)')
    args = []
    for flag, path in (('-kernel', kernel), ('-initrd', initrd)):
        if path is None:
            continue
        path = os.path.abspath(path)
        if not os.path.isfile(path) or not os.access(path, os.R_OK) or os.path.getsize(path) == 0:
            raise ValueError(f'-{flag}: expected a readable non-empty file: {path}')
        args.extend([flag, path])
    return args + ['-append', append]


def _mount_spec(value):
    import argparse
    parts = value.split(':')
    if len(parts) != 3 or not parts[0] or not parts[1] or parts[2] != 'ro':
        raise argparse.ArgumentTypeError('expected HOST:/guest:ro; writable shares are not supported')
    return parts[0], parts[1]


def _virtiofs_sources(mounts):
    if os.geteuid() == 0 or os.getuid() == 0:
        raise PermissionError('VirtioFS requires a non-root user')
    sources = []
    for host, target in mounts:
        host = os.fspath(host)
        if not host or '..' in host.split('/') or os.path.realpath(host) != os.path.abspath(host):
            raise ValueError('VirtioFS source must not contain symlinks or ..')
        host = os.path.abspath(host)
        if host == '/' or not os.path.isdir(host):
            raise ValueError('VirtioFS source must be an explicit non-root directory')
        if (not isinstance(target, str) or not target.startswith('/') or '\0' in target
                or any(p in ('', '.', '..') for p in target[1:].split('/'))):
            raise ValueError('VirtioFS target must be an absolute, non-root guest path')
        if any(os.path.commonpath((target, other)) in (target, other) for _, other in sources):
            raise ValueError('overlapping VirtioFS guest paths')
        sources.append((host, target))
    return sources


def _check_share(helper):
    rc = helper.proc.poll()
    if rc is not None:
        raise RuntimeError(f'virtiofsd exited (rc={rc}); check namespace support and flags; see {helper.log_path}')


def _start_shares(machine, directory, mounts, stack):
    sources = _virtiofs_sources(mounts)
    work = os.path.realpath(directory, strict=True)
    if any(os.path.commonpath((host, work)) == host for host, _ in sources):
        raise ValueError('VirtioFS source includes VM work directory; choose a different TMPDIR or --dir')
    binary = shutil.which('virtiofsd') or shutil.which('/usr/libexec/virtiofsd')
    if not binary:
        raise FileNotFoundError('virtiofsd missing from PATH and /usr/libexec/virtiofsd')
    machine.extra += ['-object', f'memory-backend-memfd,id=mem,size={machine.mem}M,share=on',
                      '-numa', 'node,memdev=mem']
    machine._shares = []
    for i, (host, target) in enumerate(sources):
        if machine._run_signals:
            machine._run_signals.check()
        tag = f'fs{i}'
        sock = os.path.join(directory, tag + '.sock')
        log = os.path.join(directory, tag + '.log')
        helper = QemuVM('virtiofsd-' + tag, log_path=log)
        args = [binary, '--readonly', '--cache', 'never', '--shared-dir', host, '--socket-path', sock,
                '--sandbox', 'namespace', '--uid-map', f':0:{os.getuid()}:1:',
                '--gid-map', f':0:{os.getgid()}:1:']
        with open(log, 'xb') as output:
            helper.proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=output,
                                           stderr=subprocess.STDOUT, start_new_session=True)
        stack.callback(_stop_foreground, helper)
        machine._shares.append((helper, tag, target))
        deadline = time.monotonic() + 10
        while not os.path.exists(sock):
            if machine._run_signals:
                machine._run_signals.check()
            _check_share(helper)
            if time.monotonic() >= deadline:
                raise Timeout(f'virtiofsd socket timeout; see {log}')
            time.sleep(0.05)
        _check_share(helper)
        machine.extra += ['-chardev', f'socket,id={tag},path={_qemu_value(sock)}',
                          '-device', f'vhost-user-fs-pci,chardev={tag},tag={tag}']


def _mount_shares(guest, targets, timeout=30):
    for index, target in enumerate(targets):
        tag = f'fs{index}'
        script = (f'set -e; dst={shlex.quote(target)}; mkdir -p "$dst"; '
                  'test "$(readlink -f "$dst")" = "$dst"; '
                  'entries=$(ls -A "$dst" && printf .); test "$entries" = .; '
                  f'mount -t virtiofs -o ro {tag} "$dst"')
        if guest.run(script, timeout=timeout).returncode:
            raise RuntimeError(f'VirtioFS mount failed at {target!r}; check guest virtiofs support and empty target; see {tag}.log')


@contextmanager
def vm(image: str, *, kernel=None, initrd=None, append: str | None = None, mounts=(), _report=None, _signals=None,
       _node=None):
    """使用只读 base 及临时覆盖盘, 不启用默认网卡. 异常或命令失败时保留日志."""
    spec = load_image(image)
    if spec["transport"] != "serial":
        raise ValueError("run currently requires a serial image; SSH is not supported")
    boot_args = _kernel_args(kernel, initrd, append)
    directory = tempfile.mkdtemp(prefix="vmkit-run-")
    disk = os.path.join(directory, "disk.qcow2")
    sock = os.path.join(directory, "serial.sock")
    nics = _node._nics if _node else []
    machine = QemuVM(_node.name if _node else image, serial_sock=sock, nics=nics,
                     disks=[{"path": disk, "format": "qcow2"}], mem=spec["memory"], smp=spec["cpus"],
                     extra=boot_args if nics else ["-nic", "none", *boot_args],
                     log_path=os.path.join(directory, "qemu.log"))
    machine._run_signals = _signals
    phase = "overlay"
    success = False
    machine.extra += _transfer_args(directory)
    shares = ExitStack()
    try:
        if mounts:
            phase = 'mount'
            _start_shares(machine, directory, mounts, shares)
            phase = 'overlay'
        create_overlay(spec["disk"], disk, backing_format=spec["format"])
        if _signals:
            _signals.check()
        phase = "start"
        if _node:
            machine._lab = _node._lab
            machine.start(pass_fds=tuple(s.fileno() for s in _node._ports))
            for port in _node._ports:
                port.close()
        else:
            machine.start()
        phase = "login"
        con = Console(sock, log_path=os.path.join(directory, "serial.log"))
        try:
            _build_login(machine, con)
            guest = Guest(machine, con, directory)
            if mounts:
                phase = 'mount'
                _mount_shares(guest, [target for _, _, target in machine._shares])
            phase = "command"
            yield guest
            if not guest.failed:
                _check_startup(machine, 'completion')
            success = not guest.failed
        finally:
            con.close()
    except BaseException:
        success = False
        raise
    finally:
        try:
            with shares:
                _stop_foreground(machine)
            if success:
                shutil.rmtree(directory)
            else:
                share_sockets = [os.path.join(directory, tag + '.sock') for _, tag, _ in getattr(machine, '_shares', ())]
                for path in (disk, sock, os.path.join(directory, 'transfer.sock'),
                             os.path.join(directory, 'qga.sock'), *share_sockets):
                    try:
                        os.unlink(path)
                    except FileNotFoundError:
                        pass
        except Exception as exc:
            phase = "cleanup"
            raise RuntimeError(f"cleanup: {exc}; inspect {directory}") from exc
        finally:
            if phase == "command" and guest.collect_failed:
                phase = "collect"
            elif phase == "command" and guest.upload_failed:
                phase = "upload"
            if _report is not None:
                _report["cleanup"] = "failed" if phase == "cleanup" else "completed"
                if phase != "command":
                    _report["phase"] = phase
                names = ['qemu', 'serial'] + [tag for _, tag, _ in getattr(machine, '_shares', ())]
                _report["logs"] = {name: path for name in names
                                   if os.path.isfile(path := os.path.join(directory, name + ".log"))}
            elif not success or phase == "cleanup":
                print(f"vmkit: {phase} failed; logs: {directory}", file=sys.stderr)


class _LabNode:
    def __init__(self, owner, name, image, networks, mounts):
        self._lab, self.name, self.image = owner, name, image
        self.networks = networks
        self.mounts = tuple(mounts)
        self._ports, self._nics = [], []
        self._guest = None

    @property
    def macs(self):
        return tuple(nic['mac'] for nic in self._nics)

    def _active(self):
        if not self._guest or not self._lab._running:
            raise RuntimeError('lab is not running')
        self._lab._check()
        return self._guest

    def run(self, *args, **kwargs):
        return self._active().run(*args, **kwargs)

    def put(self, *args, **kwargs):
        return self._active().put(*args, **kwargs)

    def get(self, *args, **kwargs):
        return self._active().get(*args, **kwargs)


class _Lab:
    def __init__(self, stack):
        self._stack = stack
        self._nodes = {}
        self._hub = None
        self._started = self._running = False

    def add(self, name, *, image, networks=(), mounts=()):
        if self._started:
            raise RuntimeError('lab topology is frozen')
        if not _valid_instance(name) or name in self._nodes:
            raise ValueError('invalid or duplicate lab node name')
        if not isinstance(networks, (list, tuple)) or not all(isinstance(n, str) and n for n in networks):
            raise ValueError('networks must be an ordered list of LAN names')
        node = _LabNode(self, name, image, tuple(networks), mounts)
        self._nodes[name] = node
        return node

    def _check_all(self):
        self._check()
        for node in self._nodes.values():
            if node._guest is not None:
                _check_startup(node._guest.machine, 'lab completion')

    def _check(self):
        if self._hub is not None:
            _check_startup(self._hub, 'lab network')

    @contextmanager
    def _network(self):
        args = ['qemu-system-x86_64', '-machine', 'none', '-nodefaults', '-display', 'none',
                '-monitor', 'none', '-serial', 'none']
        lans, ports = {}, []
        prefix = b'\x02' + os.urandom(3)
        for node in self._nodes.values():
            for lan in node.networks:
                i = len(ports)
                hub, guest = socket.socketpair()
                self._stack.callback(hub.close)
                self._stack.callback(guest.close)
                ports.append(hub)
                node._ports.append(guest)
                mac = (prefix + i.to_bytes(2, 'big')).hex(':')
                node._nics.append(dict(netdev=f'socket,id=n{i},fd={guest.fileno()}', mac=mac))
                hubid = lans.setdefault(lan, len(lans))
                args.extend(['-netdev', f'socket,id=n{i},fd={hub.fileno()}',
                             '-netdev', f'hubport,id=h{i},hubid={hubid},netdev=n{i}'])
        if not ports:
            yield
            return
        with tempfile.NamedTemporaryFile(prefix='vmkit-hub-', suffix='.log', delete=False) as log:
            hub = self._hub = QemuVM('lab-hub', log_path=log.name)
            try:
                hub.proc = subprocess.Popen(args, pass_fds=tuple(p.fileno() for p in ports),
                                            stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                            start_new_session=True)
                for port in ports:
                    port.close()
                self._check()
                yield
            finally:
                try:
                    _stop_foreground(hub)
                finally:
                    if sys.exc_info()[0] is not None:
                        print(f'vmkit: lab hub log: {log.name}', file=sys.stderr)
        os.unlink(log.name)

    def start(self):
        if self._started or not self._nodes:
            raise RuntimeError('lab requires nodes and can only start once')
        self._started = True
        try:
            self._stack.enter_context(self._network())
            for node in self._nodes.values():
                node._guest = self._stack.enter_context(vm(node.image, _node=node, mounts=node.mounts))
            self._check_all()
            self._running = True
        except BaseException:
            self._stack.__exit__(*sys.exc_info())
            raise


@contextmanager
def lab():
    """隔离的临时二层网络和串口 VM, 显式 start 后可操作节点."""
    with ExitStack() as stack:
        group = _Lab(stack)
        try:
            yield group
            if group._running:
                group._check_all()
        finally:
            group._running = False
            group._started = True


# ===================== SSH 编排 =====================
class SshConsole:
    """SSH 编排(经 QEMU hostfwd 进 guest 的 sshd),与串口 Console 并存。

    供 Fedora 等非 Alpine 发行版使用(如 zfs-compat 的 SSH+hostfwd 编排)。
    依赖 host 上的 ssh/scp。串口路径仍由 Console/login_alpine 负责。
    """

    def __init__(self, host: str, *, port: int = 22, user: str = "root",
                 keyfile: str | None = None, timeout: float = 20.0,
                 strict_host_checking: bool = True):
        """strict_host_checking: 默认 True(校验 host key)。
        仅对本地一次性测试 VM(如 build_fedora_cloud 的 localhost)显式传 False。"""
        self.host = host
        self.port = port
        self.user = user
        self.keyfile = keyfile
        self.timeout = _positive_timeout(timeout)
        self.strict_host_checking = strict_host_checking
        self.opts = ["-o", "ConnectTimeout=10"]
        if strict_host_checking:
            self.opts += ["-o", "StrictHostKeyChecking=yes",
                          "-o", f"UserKnownHostsFile={os.path.expanduser('~/.ssh/known_hosts')}"]
        else:
            self.opts += ["-o", "StrictHostKeyChecking=no",
                          "-o", "UserKnownHostsFile=/dev/null"]
        if keyfile:
            self.opts += ["-i", keyfile]
        self.dest = f"{user}@{host}"

    def _ssh(self, cmd: str) -> list[str]:
        # OpenSSH 语法: ssh [options] destination [command]
        # 命令必须放在 destination 之后，否则第一个位置参数会被当成主机名
        return ["ssh"] + self.opts + ["-p", str(self.port), self.dest, cmd]

    def connect(self, timeout: float | None = None):
        """等 SSH 可连(带退避);超时抛 Timeout。"""
        t = _positive_timeout(self.timeout if timeout is None else timeout)
        deadline = time.monotonic() + t
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise Timeout(f"ssh connect timeout to {self.dest}:{self.port}")
            try:
                if self.run("true", timeout=min(5, remaining)).returncode == 0:
                    return
            except Timeout:
                pass
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise Timeout(f"ssh connect timeout to {self.dest}:{self.port}")
            time.sleep(min(1, remaining))

    def wait_drop(self, timeout: float = 120.0) -> None:
        """等 SSH 掉线（poll 直到连不上）；超时抛 Timeout。"""
        t = _positive_timeout(timeout)
        deadline = time.monotonic() + t
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise Timeout(f"ssh did not drop within {timeout}s: {self.dest}:{self.port}")
            try:
                if self.run("true", timeout=min(3, remaining)).returncode != 0:
                    return
            except Timeout:
                if deadline - time.monotonic() > 0:
                    return
                raise Timeout(f"ssh did not drop within {timeout}s: {self.dest}:{self.port}")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise Timeout(f"ssh did not drop within {timeout}s: {self.dest}:{self.port}")
            time.sleep(min(2, remaining))

    def reboot_and_wait(self, *, verify: str | None = None,
                        drop_timeout: float = 120.0,
                        reconnect_timeout: float = 600.0,
                        verify_timeout: float = 30.0) -> None:
        """触发远端重启：等 SSH 掉线 → 等回连 → 可选执行校验命令。

        verify 命令非零退出时抛出 subprocess.CalledProcessError，保留 returncode/stdout/stderr。
        """
        drop_timeout = _positive_timeout(drop_timeout)
        reconnect_timeout = _positive_timeout(reconnect_timeout)
        verify_timeout = _positive_timeout(verify_timeout)
        try:
            self.run("sudo reboot", timeout=10)
        except Timeout:
            pass
        try:
            self.wait_drop(timeout=drop_timeout)
        except Timeout:
            pass  # 掉线窗口没等到也继续回连（VM 可能已重启完）
        self.connect(timeout=reconnect_timeout)
        if verify is not None:
            self.run(verify, timeout=verify_timeout, check=True)

    def run(self, command, timeout: float | None = None, check: bool = False):
        timeout = self.timeout if timeout is None else timeout
        script = _shell_command(command, timeout)
        try:
            result = subprocess.run(self._ssh(script), capture_output=True,
                                    encoding='utf-8', errors='replace', timeout=timeout)
        except subprocess.TimeoutExpired:
            raise Timeout(f"ssh cmd timeout: {command!r}")
        result.args = command
        if check:
            result.check_returncode()
        return result

    def scp_send(self, local: str, remote: str):
        subprocess.run(["scp"] + self.opts + ["-P", str(self.port), local,
                                              f"{self.dest}:{remote}"], check=True)

    def scp_recv(self, remote: str, local: str):
        subprocess.run(["scp"] + self.opts + ["-P", str(self.port),
                                              f"{self.dest}:{remote}", local], check=True)


# ===================== base 镜像构建(可插拔) =====================
# 发行版构建器注册表:register_builder(distro, fn);build_base(distro=...) 分发。
# 缺省 "alpine" = 旧 build_base 行为(向后兼容)。
BUILDERS: dict[str, "Callable[..., None]"] = {}


def register_builder(distro: str, fn) -> None:
    BUILDERS[distro] = fn


def build_base(*, distro: str = "alpine", **kw):
    """分发到注册的发行版构建器。缺省 alpine(向后兼容)。

    注册新发行版:def my_builder(*, out_xxx, ...): ...; vmkit.register_builder("myos", my_builder)
    """
    if distro not in BUILDERS:
        raise ValueError(f"未注册的发行版构建器: {distro!r}; 已注册: {sorted(BUILDERS)}")
    return BUILDERS[distro](**kw)


def _check_startup(vm, phase):
    if vm is None:  # Attached serial sessions have no local Popen handle.
        return
    for helper, _, _ in vars(vm).get('_shares', ()):
        _check_share(helper)
    if getattr(vm, '_lab', None):
        vm._lab._check()
    if getattr(vm, '_run_signals', None):
        vm._run_signals.check()
    rc = vm.proc.poll()
    if rc is not None:
        raise RuntimeError(f"{vm.name}: {phase}: QEMU exited early (rc={rc}); see {vm.log_path}")


def _build_login(vm, con):
    phase = "serial connect"
    con._startup_check = lambda: _check_startup(vm, phase)
    try:
        con.connect(30)
        phase = "guest login"
        login_alpine(con, 150, wake=False)
    except (Timeout, OSError) as error:
        _check_startup(vm, phase)
        if phase == "serial connect" and isinstance(error, (FileNotFoundError, ConnectionRefusedError)):
            raise Timeout(f"{vm.name}: {phase}: timeout after 30s; see {vm.log_path}; {error}") from error
        if isinstance(error, Timeout):
            raise Timeout(f"{vm.name}: {phase}: guest readiness timeout; see {vm.log_path}; {error}") from error
        raise
    finally:
        con._startup_check = None


def _print_block(text):
    print(text, end="" if text.endswith("\n") else "\n", flush=True)


def build_alpine(*, out_raw: str, packages, bake_files=None, iso: str = DEFAULT_ISO,
                 apk_repos: list | None = None, mem: int = 1536, smp: int = 2,
                 size_gb: int = 2, http_port: int = 8080):
    """构建可独立启动的 Alpine raw 镜像(含 ttyS0 autologin,供 VMGroup 起 VM)。

    packages:apk 包名列表(如 ["frr","dnsmasq",...])。
    bake_files:[(host_path, guest_path), ...] -- 额外文件烘焙进镜像(lbu 不备份的非 /etc 文件,
                如二进制);经 host HTTP 投递 + setup-disk 后 post-copy 到 guest_path。

    机制:live ISO -> 静态 slirp -> apk update -> setup-disk -m sys -> apk add --root /mnt <packages>
    (lbu overlay 不带 world 额外包,故包改在 setup-disk 后用 --root 装)-> 烘焙 ttyS0 autologin +
    tun 模块 + bake_files -> poweroff。
    """
    if not iso:
        raise ValueError("未指定 Alpine ISO:设置 $VMKIT_ISO 环境变量,或传 iso= 参数")
    apk_repos = apk_repos or DEFAULT_APK_REPOS
    bake_files = bake_files or []
    packages = list(packages)
    if "qemu-guest-agent" not in packages:
        packages.append("qemu-guest-agent")
    # shell-安全:插进串口 shell 命令的用户输入(repos/pkgs/路径)一律 quote
    repos_args = " ".join(shlex.quote(r) for r in apk_repos)   # 供 printf '%s\n' <args>
    pkgs_args = " ".join(shlex.quote(p) for p in packages)
    # staging dir:host HTTP 投递 bake_files
    staging = tempfile.mkdtemp(prefix="vmkit-build-")
    try:
        staged = []  # [(basename, guest_path)]
        used_names = set()
        for host_path, guest_path in bake_files:
            name = os.path.basename(host_path)
            used_names.add(name)
            shutil.copy(host_path, os.path.join(staging, name))
            staged.append((name, guest_path))

        def staged_name(base):
            stem, dot, ext = base.rpartition('.')
            if not dot:
                stem, ext = base, ''
            name, i = base, 1
            while name in used_names:
                name = f"{stem}-{i}.{ext}" if ext else f"{base}-{i}"
                i += 1
            used_names.add(name)
            return name

        # 仓库列表和安装后脚本可能随配置变长, 经 HTTP 投递, 不嵌入串口命令行.
        repos_name = staged_name("apk-repositories")
        with open(os.path.join(staging, repos_name), "w", encoding="utf-8") as f:
            f.write("".join(r + "\n" for r in apk_repos))

        post_name = staged_name("post-install.sh")
        post_lines = [
            "#!/bin/sh",
            "set -e",
            "for p in /dev/vda3 /dev/vda2 /dev/vda1; do",
            '  [ -b "$p" ] || continue',
            '  mount "$p" /mnt 2>/dev/null || continue',
            "  if [ -f /mnt/etc/inittab ]; then",
            f"    printf '%s\\n' {repos_args} > /mnt/etc/apk/repositories",
            "    cp /etc/resolv.conf /mnt/etc/resolv.conf",
            "    mkdir -p /mnt/etc/apk/keys",
            "    cp /etc/apk/keys/* /mnt/etc/apk/keys/ 2>/dev/null || true",
            f"    apk add --root /mnt --no-cache {pkgs_args} >/tmp/vmkit-apk-add.log 2>&1 "
            "|| { tail -4 /tmp/vmkit-apk-add.log; exit 1; }",
            "    tail -4 /tmp/vmkit-apk-add.log",
            "    if [ -e /mnt/etc/init.d/qemu-guest-agent ]; then",
            "      chroot /mnt /sbin/rc-update add qemu-guest-agent default",
            "    else",
            "      echo 'qemu-guest-agent service unavailable' >&2; exit 1",
            "    fi",
            "    for m in tun virtio_console; do",
            '      grep -qx "$m" /mnt/etc/modules 2>/dev/null || echo "$m" >> /mnt/etc/modules',
            "    done",
            *[line for b, g in staged for line in (
                f"    cp /tmp/{shlex.quote(b)} /mnt{shlex.quote(g)}",
                f"    chmod +x /mnt{shlex.quote(g)}",
            )],
            "    cp /etc/autologin.sh /mnt/etc/autologin.sh 2>/dev/null || true",
            "    chmod +x /mnt/etc/autologin.sh 2>/dev/null || true",
            "    echo VERIFY:",
            "    ls /mnt/usr/local/bin 2>/dev/null | head || true",
            "    umount /mnt",
            "    exit 0",
            "  fi",
            "  umount /mnt 2>/dev/null || true",
            "done",
            "echo 'root filesystem not found' >&2",
            "exit 1",
        ]
        with open(os.path.join(staging, post_name), "w", encoding="utf-8") as f:
            f.write("\n".join(post_lines) + "\n")

        httpd = subprocess.Popen(["python3", "-m", "http.server", str(http_port), "--bind", "127.0.0.1"],
                                 cwd=staging, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(1)
        if httpd.poll() is not None:
            raise RuntimeError(f"http.server 启动失败(端口 {http_port} 被占用?);httpd 已退出")
        # 建稀疏盘
        d = os.path.dirname(out_raw)
        if d:
            os.makedirs(d, exist_ok=True)
        if os.path.exists(out_raw):
            os.unlink(out_raw)
        with open(out_raw, "wb") as f:
            f.truncate(size_gb * 1024 ** 3)

        sock = "/tmp/vmkit-build.sock"
        vm = QemuVM("vmkit-build", serial_sock=sock, cdrom=iso, disks=[dict(path=out_raw, format="raw")],
                    nics=[{"netdev": "user,id=n0"}], mem=mem, smp=smp,
                    log_path=out_raw + ".qemu.log")
        print(f">> building {out_raw} (iso={iso}, {len(packages)} pkgs, {len(bake_files)} bake_files)", flush=True)
        vm.start()
        try:
            con = Console(sock, log_path=out_raw + ".console.log")
            _build_login(vm, con)
            print("== build shell ok ==", flush=True)

            def step(name, cmd, to=60, check=False):
                result = con.run(cmd, timeout=to)
                _print_block(f">>> {name} [rc={result.returncode}]\n{result.stdout}")
                if check and result.returncode != 0:
                    raise RuntimeError(f"{name} failed (rc={result.returncode})")

            step("static slirp",
                 f"ip link set eth0 up; ip addr add {SLIRP_IP}/24 dev eth0; "
                 f"ip route add default via {SLIRP_GW}; "
                 f"printf 'nameserver {SLIRP_DNS}\\n' > /etc/resolv.conf; ip addr show eth0 | grep 'inet '", 15)
            repo_url = urllib.parse.quote(repos_name, safe="")
            step("apk repos + update",
                 f"wget -q --timeout=60 -O /etc/apk/repositories "
                 f"http://{SLIRP_GW}:{http_port}/{repo_url} && apk update 2>&1 | tail -2", 120, check=True)
            # 投递 bake_files 到 live(后续 post-copy 到目标盘)
            for base, _gpath in staged:
                bpath = shlex.quote(base)                    # 本地路径
                burl = urllib.parse.quote(base, safe="")     # URL path
                step(f"wget {base}",
                     f"wget -q --timeout=60 -O /tmp/{bpath} http://{SLIRP_GW}:{http_port}/{burl} && "
                     f"chmod +x /tmp/{bpath}; ls -l /tmp/{bpath}", 90)
            # ttyS0 autologin:busybox getty 无 -a,用 -n -l <autologin 脚本>(exec login -f root)
            step("inittab autologin",
                 "printf '#!/bin/sh\\nexec /bin/login -f root\\n' > /etc/autologin.sh && chmod +x /etc/autologin.sh; "
                 "sed -i 's|getty -L 0 ttyS0|getty -n -l /etc/autologin.sh -L 0 ttyS0|' /etc/inittab; "
                 "grep ttyS0 /etc/inittab", 10)
            step("tun/virtio_console module",
                 "printf 'tun\\nvirtio_console\\n' >> /etc/modules; "
                 "modprobe tun 2>&1; modprobe virtio_console 2>&1; ls -l /dev/net/tun 2>&1", 15)
            step("interfaces loopback",
                 "printf 'auto lo\\niface lo inet loopback\\n' > /etc/network/interfaces; cat /etc/network/interfaces", 10)
            step("rc-update",
                 "rc-update add networking boot 2>&1; rc-update add sshd default 2>&1; "
                 "rc-update show default | grep -E 'sshd'", 15)
            step("setup-disk -m sys",
                 "export ERASE_DISKS=/dev/vda SWAP_SIZE=128 BOOTLOADER=syslinux; setup-disk -m sys /dev/vda 2>&1 | tail -20", 600)
            # setup-disk 后:下载安装后脚本, 再 apk add --root /mnt + post-copy bake_files + autologin
            post_url = urllib.parse.quote(post_name, safe="")
            post_path = "/tmp/" + post_name
            step("download post-install script",
                 f"wget -q --timeout=60 -O {shlex.quote(post_path)} "
                 f"http://{SLIRP_GW}:{http_port}/{post_url}", 90, check=True)
            step("post-install apk add --root + copy bake_files",
                 f"sh {shlex.quote(post_path)}", 400, check=True)
            step("poweroff", "poweroff", 10)
            time.sleep(4)
        finally:
            vm.kill()
            httpd.terminate()
            try: httpd.wait(timeout=5)
            except Exception: pass
        print(f">> built {out_raw} ({os.path.getsize(out_raw) // 1024 // 1024} MiB virtual)", flush=True)
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def build_fedora_cloud(*, out_qcow2: str, release: int, arch: str = "x86_64",
                       host_port: int = 2222, ssh_user: str = "zfsbuild",
                       ssh_keyfile: str | None = None, provision_script: str | None = None,
                       mem: int = 4096, smp: int = 4,
                       extra_disks: list | None = None,
                       seed_iso: str | None = None,
                       checksum_verify: bool = True,
                       resize_gb: int | None = None,
                       skip_download: bool = False):
    """下载 Fedora Cloud Base qcow2 + cloud-init 注入 ssh key + 跑 provision 后关机。

    参考实现(演示 build_base 可插拔,注册名 "fedora-cloud"):适合用 cloud-init 的发行版,
    产出可复用 qcow2。通用起 VM/SSH/provision 部分复用 provision_cloud_vm。
    需要 host 的 mkisofs/genisoimage。
    """
    extra_disks = _validate_disks(extra_disks, 'extra_disks')
    import urllib.request
    image_dir = (f"https://download.fedoraproject.org/pub/fedora/linux/releases/"
                 f"{release}/Cloud/{arch}/images/")
    d = os.path.dirname(out_qcow2)
    if d:
        os.makedirs(d, exist_ok=True)
    tmp = tempfile.mkdtemp(prefix="vmkit-fedora-")
    try:
        # 1) 目录里找最新 Generic qcow2
        listing = urllib.request.urlopen(image_dir, timeout=60).read().decode()
        names = sorted(set(re.findall(r'Fedora-Cloud-Base-Generic-[^"]*\.qcow2', listing)))
        if not names:
            raise ValueError(f"目录里找不到 Generic qcow2: {image_dir}")
        name = names[-1]
        if skip_download and os.path.exists(out_qcow2):
            print(f">> 使用已有镜像 {out_qcow2}（skip_download）", flush=True)
        else:
            print(f">> 下载 {image_dir}{name} ...", flush=True)
            img = os.path.join(tmp, name)
            urllib.request.urlretrieve(image_dir + name, img)
            if checksum_verify:
                cs_names = sorted(set(re.findall(
                    r'Fedora-Cloud-[^"\s]*(?:CHECKSUM|CHKSUM)', listing)))
                if cs_names:
                    cs_text = urllib.request.urlopen(
                        image_dir + cs_names[-1], timeout=60).read().decode()
                    expected = ""
                    for line in cs_text.splitlines():
                        if line.startswith("SHA256 (") and name in line:
                            expected = line.rsplit("=", 1)[-1].strip()
                            break
                    if expected:
                        h = hashlib.sha256()
                        with open(img, "rb") as f:
                            for chunk in iter(lambda: f.read(1 << 20), b""):
                                h.update(chunk)
                        if h.hexdigest() != expected:
                            raise RuntimeError(f"镜像 sha256 校验失败: {name}")
                        print(">> sha256 校验通过", flush=True)
                    else:
                        print(f">> 警告: CHECKSUM 里找不到 {name}，跳过校验", flush=True)
            if resize_gb:
                subprocess.run(["qemu-img", "resize", img, f"{resize_gb}G"], check=True)
            shutil.move(img, out_qcow2)

        # 2) ssh 密钥(缺省自动生成)
        key = ssh_keyfile
        if key is None:
            key = os.path.join(tmp, "id")
            subprocess.run(["ssh-keygen", "-t", "ed25519", "-N", "", "-f", key, "-q"], check=True)
        with open(key + ".pub") as f:
            pub = f.read().strip()

        # 3) cloud-init NoCloud seed（可传入现成 seed ISO）
        iso = seed_iso
        if iso is None:
            user_data = ("#cloud-config\n"
                         f"users:\n  - name: {ssh_user}\n    groups: wheel\n"
                         f"    sudo: \"ALL=(ALL) NOPASSWD: ALL\"\n"
                         f"    ssh_authorized_keys:\n      - {pub}\n"
                         "ssh_pwauth: false\ndisable_root: true\n")
            meta_data = "instance-id: vmkit-fedora\nlocal-hostname: vmkit-fedora\n"
            iso = os.path.join(tmp, "seed.iso")
            make_seed_iso(iso, user_data=user_data, meta_data=meta_data)

        # 4) 起 VM(hostfwd 进 SSH),跑 provision,关机
        out, rc = provision_cloud_vm(
            out_qcow2=out_qcow2, host_port=host_port, ssh_user=ssh_user,
            ssh_keyfile=key, provision_script=provision_script, seed_iso=iso,
            extra_disks=extra_disks, mem=mem, smp=smp, boot="c",
            poweroff_after=True)
        if out:
            _print_block(out)
        if rc != 0:
            raise RuntimeError(f"provision 失败 rc={rc}")
        print(f">> built {out_qcow2}", flush=True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# 注册内建构建器
register_builder("alpine", build_alpine)


def provision_cloud_vm(*, out_qcow2: str, host_port: int, ssh_user: str,
                       ssh_keyfile: str | None = None,
                       provision_script: str | None = None,
                       seed_iso: str | None = None,
                       extra_disks: list | None = None,
                       mem: int = 4096, smp: int = 4,
                       boot: str | None = None,
                       provision_timeout: float = 1800.0,
                       ssh_timeout: float = 600.0,
                       poweroff_after: bool = True,
                       serial: str | None = None,
                       log_path: str | None = None,
                       strict_host_checking: bool = False) -> tuple[str, int]:
    """起一台 cloud 镜像 VM（可带 NoCloud seed ISO / 附加盘），SSH 跑可选 provision 脚本。

    返回 (脚本输出, 退出码)。脚本自身关机（poweroff_after=False）时 SSH 断开属正常
    （rc=255）；poweroff_after=True 时跑完由本函数执行 sudo poweroff。VM 退出或
    超时后统一清理（QemuVM.kill）。
    """
    extra_disks = _validate_disks(extra_disks, 'extra_disks')
    assert_port_free("127.0.0.1", host_port)
    disks = [{"path": out_qcow2, "format": "qcow2"}, *extra_disks]
    vm = QemuVM("vmkit-provision",
                disks=disks,
                cdrom=seed_iso,
                nics=[{"netdev": "user,id=n0",
                       "hostfwd": f"hostfwd=tcp:127.0.0.1:{host_port}-:22"}],
                mem=mem, smp=smp, machine="q35",
                # NoCloud seed 只是数据源，必须从磁盘引导；无 cdrom 时保持缺省
                boot=boot or ("c" if seed_iso else None),
                serial=serial or "none",
                log_path=log_path or (out_qcow2 + ".qemu.log"))
    vm.start()
    try:
        con = SshConsole("127.0.0.1", port=host_port, user=ssh_user,
                         keyfile=ssh_keyfile, timeout=30,
                         strict_host_checking=strict_host_checking)
        con.connect(timeout=ssh_timeout)
        out, rc = "", 0
        if provision_script:
            con.scp_send(provision_script, "/tmp/provision.sh")
            try:
                result = con.run("sudo bash /tmp/provision.sh", timeout=provision_timeout)
                out, rc = result.stdout, result.returncode
            except Timeout:
                raise Timeout(f"provision script timeout: {provision_script!r}")
        if poweroff_after:
            try:
                con.run("sudo poweroff", timeout=10)
            except Timeout:
                pass
        return out, rc
    finally:
        # 给 guest 一点时间干净退出（脚本 poweroff 时）；超时再强杀
        try:
            if not vm.wait_exit(timeout=30):
                vm.kill()
        except Exception:
            vm.kill()


register_builder("fedora-cloud", build_fedora_cloud)


# ===================== VM 组生命周期 =====================
@contextmanager
def _verified_pid(pid, token, name):
    # 先固定进程身份,再验证本次启动的 UUID. 不向裸 PID 或进程组发信号.
    if type(pid) is not int or not 1 < pid <= 2147483647:
        raise ValueError(f"invalid PID: {pid!r}")
    try:
        fd = os.pidfd_open(pid)
    except ProcessLookupError:
        yield None
        return
    try:
        if select.select([fd], [], [], 0)[0]:
            yield None
            return
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                args = os.fsdecode(f.read()).split("\0")
        except FileNotFoundError:
            args = []
        if select.select([fd], [], [], 0)[0]:
            yield None
            return
        pairs = list(zip(args, args[1:]))
        if (not args or os.path.basename(args[0]) != "qemu-system-x86_64"
                or ("-uuid", token) not in pairs or ("-name", name) not in pairs):
            raise RuntimeError(f"cannot verify ownership of PID {pid}")
        yield fd
    finally:
        os.close(fd)


def _stop_group_pid(pid, token, name):
    with _verified_pid(pid, token, name) as fd:
        if fd is None:
            return
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                signal.pidfd_send_signal(fd, sig)
            except ProcessLookupError:
                return
            if select.select([fd], [], [], 5)[0]:
                return
        raise Timeout(f"PID {pid} did not exit")


@contextmanager
def _directory_lock(directory, *, flags=0):
    fd = os.open(directory, os.O_DIRECTORY | os.O_RDONLY | flags)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def _save_state(path, data):
    with tempfile.NamedTemporaryFile(dir=os.path.dirname(path), mode="w", delete=False) as f:
        try:
            json.dump(data, f)
            f.close()
            os.replace(f.name, path)
        finally:
            if os.path.exists(f.name):
                os.unlink(f.name)


@contextmanager
def _registered_file(path, register):
    # Record the inode before publishing the final name. link never replaces a file.
    with tempfile.NamedTemporaryFile(dir=os.path.dirname(path), mode='w', delete=False) as f:
        try:
            st = os.fstat(f.fileno())
            register([st.st_dev, st.st_ino])
            os.link(f.name, path)
        finally:
            os.unlink(f.name)
        yield f


# No exec until the parent has atomically recorded this very PID. If the
# manager dies first, the pipe closes without a token and the launcher exits.
_EXEC_GATE = """import os, sys
fd = int(sys.argv[1])
if os.read(fd, 1) != b'1':
    sys.exit(1)
os.close(fd)
os.execvp(sys.argv[2], sys.argv[2:])
"""


def _start_registered(machine, record, save, *, transfer=None, qga=None, timeout=5):
    """Only for persistent foreground VMs. Publish owned sockets before exec."""
    with ExitStack() as stack:
        listeners = []
        endpoints = [('socket' if transfer else 'sock', machine.serial_sock, 'vmkit_uart')]
        if transfer:
            endpoints.append(('transfer', transfer, 'transfer'))
        if qga:
            endpoints.append(('qga', qga, 'qga'))
        for key, path, tag in endpoints:
            listener = stack.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
            listeners.append(listener)
            # Short sibling name keeps the AF_UNIX path within its original budget.
            tmp = os.path.join(os.path.dirname(path), uuid.uuid4().hex[:8])
            listener.bind(tmp)
            try:
                record[key] = VMGroup._identity(tmp, stat.S_IFSOCK)
                save()
                os.link(tmp, path)
            finally:
                os.unlink(tmp)
            machine.extra += ['-chardev', f'socket,id={tag},fd={listener.fileno()},server=on,wait=off']
        machine.serial = 'chardev:vmkit_uart'
        if transfer or qga:
            machine.extra += ['-device', 'virtio-serial-pci']
        if transfer:
            machine.extra += ['-device', 'virtserialport,chardev=transfer,name=vmkit.transfer']
        if qga:
            machine.extra += ['-device', 'virtserialport,chardev=qga,name=org.qemu.guest_agent.0']
        machine.logf = open(machine.log_path, 'ab')
        r, w = os.pipe()
        try:
            machine.proc = subprocess.Popen(
                [sys.executable, '-I', '-S', '-c', _EXEC_GATE, str(r), *machine._cmd()],
                pass_fds=(r, *(s.fileno() for s in listeners)), start_new_session=True,
                stdout=machine.logf, stderr=subprocess.STDOUT)
            record.update(pid=machine.proc.pid, phase='starting')
            save()
            os.write(w, b'1')
        finally:
            os.close(w)
            os.close(r)
        deadline = time.monotonic() + timeout
        while not all(s.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN) for s in listeners):
            _check_startup(machine, 'serial socket')
            if time.monotonic() >= deadline:
                raise Timeout(f'{machine.name}: serial socket: timeout after {timeout}s; see {machine.log_path}')
            time.sleep(0.05)
        _check_startup(machine, 'serial socket')


class VMGroup:
    """从 base 镜像稀疏克隆起一组 VM,挂虚拟总线,串口编排。"""

    def __init__(self, base_raw: str, disks_dir: str, logs_dir: str):
        self.base_raw = os.path.abspath(base_raw)
        self.disks_dir = os.path.abspath(disks_dir)
        self.logs_dir = os.path.abspath(logs_dir)
        os.makedirs(disks_dir, exist_ok=True)
        os.makedirs(logs_dir, exist_ok=True)
        self.vms: dict[str, QemuVM] = {}
        self._pidfile = os.path.join(self.logs_dir, "vms.pid")
        self._state = os.path.join(self.logs_dir, "vms.json")
        self._members = None
        self._pid_identity = None

    def _lock(self):
        return _directory_lock(self.logs_dir)

    def _paths(self, name):
        if not re.fullmatch(r"[^/\s,\0]+", name) or name in (".", ".."):
            raise ValueError(f"invalid VM name: {name!r}")
        return (os.path.join(self.disks_dir, name + ".raw"),
                os.path.join(self.logs_dir, name + ".sock"))

    @staticmethod
    def _identity(path, kind):
        st = os.lstat(path)
        if stat.S_IFMT(st.st_mode) != kind:
            raise RuntimeError(f"unexpected file type: {path}")
        return [st.st_dev, st.st_ino]

    def _save(self):
        data = {"base": self.base_raw, "disks": self.disks_dir, "logs": self.logs_dir,
                "pidfile": self._pid_identity, "members": self._members}
        _save_state(self._state, data)

    def _validate_vms(self, vms):
        if not isinstance(vms, dict):
            raise ValueError('vms must be a mapping of VM names to configs')
        macs = set()
        for name, cfg in vms.items():
            self._paths(name)
            if not isinstance(cfg, dict):
                raise ValueError(f'{name}: config must be a dict')
            nics = cfg.get('nics')
            if not isinstance(nics, list):
                raise ValueError(f'{name}: nics must be a list')
            for i, nic in enumerate(nics):
                _validate_nic(nic)
                if 'mac' not in nic:
                    raise ValueError(f'{name}: nics[{i}] requires an explicit mac')
                mac = nic['mac'].lower()
                if mac in macs:
                    raise ValueError(f'{name}: duplicate MAC address: {nic["mac"]}')
                macs.add(mac)

    def launch(self, vms: dict):
        """vms: {name: {'mem','smp','nics':[{netdev,mac}]}}."""
        with self._lock():
            self._validate_vms(vms)
            if not os.path.isfile(self.base_raw):
                raise FileNotFoundError(self.base_raw)
            for path in (self._state, self._pidfile):
                if os.path.lexists(path):
                    raise FileExistsError(path)
            for name in vms:
                disk, sock = self._paths(name)
                log = os.path.join(self.logs_dir, name + ".qemu.log")
                if os.path.lexists(disk):
                    raise FileExistsError(disk)
                if os.path.lexists(sock):
                    raise FileExistsError(sock)
                if os.path.lexists(log):
                    self._identity(log, stat.S_IFREG)
                    if os.lstat(log).st_nlink != 1:
                        raise FileExistsError(log)
            self._members = {}
            self._pid_identity = None
            self._save()
            try:
                def register_pidfile(identity):
                    self._pid_identity = identity
                    self._save()

                with _registered_file(self._pidfile, register_pidfile) as pids:
                    for name, cfg in vms.items():
                        disk, sock = self._paths(name)
                        log = os.path.join(self.logs_dir, name + ".qemu.log")
                        if os.path.lexists(disk):
                            raise FileExistsError(disk)
                        if os.path.lexists(sock):
                            raise FileExistsError(sock)
                        if os.path.lexists(log):
                            self._identity(log, stat.S_IFREG)
                            if os.lstat(log).st_nlink != 1:
                                raise FileExistsError(log)
                        nics = cfg["nics"]
                        token = str(uuid.uuid4())
                        vm = QemuVM(name, serial_sock=sock, disks=[dict(path=disk, format="raw")], nics=nics,
                                    mem=cfg.get("mem", 256), smp=cfg.get("smp", 1),
                                    log_path=log, extra=["-uuid", token] + ([] if nics else ["-nic", "none"]))
                        def register_disk(identity):
                            self._members[name] = dict(disk=identity, uuid=token, pid=None,
                                                       sock=None, phase='creating')
                            self._save()

                        with _registered_file(disk, register_disk):
                            pass
                        rec = self._members[name]
                        subprocess.run(["cp", "--sparse=always", self.base_raw, disk], check=True)
                        self.vms[name] = vm
                        _start_registered(vm, rec, self._save)
                        rec['phase'] = 'running'
                        self._save()
                        print(name, vm.proc.pid, file=pids, flush=True)
                        print(f"  {name:12s} pid={vm.proc.pid} mem={vm.mem} nics={len(nics)}", flush=True)
                for vm in self.vms.values():
                    _check_startup(vm, 'group completion')
                print(f">> {len(self.vms)} VMs launched. socks: {self.logs_dir}/<name>.sock", flush=True)
            except BaseException as error:
                try:
                    self._cleanup()
                except Exception as rollback:
                    raise RuntimeError(f"launch failed: {error}; rollback failed: {rollback}") from error
                raise

    def _cleanup(self):
        errors = []
        for name, rec in reversed(list(self._members.items())):
            vm = self.vms.get(name)
            try:
                disk, sock = self._paths(name)
                if vm and vm.proc:
                    rec["pid"] = vm.proc.pid
                    if vm.proc.poll() is None:
                        vm.proc.terminate()
                        try:
                            vm.proc.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            vm.proc.kill()
                            vm.proc.wait(timeout=5)
                elif rec["pid"] is not None:
                    _stop_group_pid(rec["pid"], rec["uuid"], name)
                elif rec.get('phase') not in ('creating', 'cleanup_pending'):
                    raise RuntimeError('cannot verify interrupted launch without a PID')
                rec.update(pid=None, phase='cleanup_pending')
                for path, key, kind in ((sock, "sock", stat.S_IFSOCK), (disk, "disk", stat.S_IFREG)):
                    try:
                        if self._identity(path, kind) != rec[key]:
                            raise RuntimeError(f"ownership changed: {path}")
                        os.unlink(path)
                    except FileNotFoundError:
                        pass
                del self._members[name]
                self.vms.pop(name, None)
            except Exception as error:
                errors.append(f"{name}: {error}")
            finally:
                if vm and vm.logf:
                    vm.logf.close()
        self._save()
        if errors:
            raise RuntimeError("; ".join(errors))
        try:
            if self._identity(self._pidfile, stat.S_IFREG) != self._pid_identity:
                raise RuntimeError(f"ownership changed: {self._pidfile}")
            os.unlink(self._pidfile)
        except FileNotFoundError:
            pass
        os.unlink(self._state)

    def stop(self):
        with self._lock():
            if not os.path.lexists(self._state):
                if self._members or os.path.lexists(self._pidfile):
                    raise RuntimeError(f"missing group ownership metadata: {self._state}")
                return
            self._identity(self._state, stat.S_IFREG)
            with open(self._state) as f:
                data = json.load(f)
            if (data["base"] != self.base_raw or data["disks"] != self.disks_dir
                    or data["logs"] != self.logs_dir
                    or self._members is not None and self._members != data["members"]):
                raise RuntimeError(f"group ownership mismatch: {self._state}")
            self._pid_identity = data["pidfile"]
            self._members = data["members"]
            names = list(self._members)
            self._cleanup()
            print(f">> stopped {names}; disks/socks cleaned", flush=True)


# ===================== CLI =====================
# ===================== 日志过滤 =====================
VALID_LOG_LEVELS = ("brief", "normal", "verbose")
_ANSI = re.compile(rb"\x1b\[[0-9;]*m")
_INVM_PREFIX = b"[in-vm "

_C_CYAN = b"\033[36m"
_C_RESET = b"\033[0m"
_C_GREEN = b"\033[32m"
_C_YELLOW = b"\033[33m"
_C_RED = b"\033[31m"

_RESULT_COLORS = (
    (b"[PASS]", _C_GREEN),
    (b"[FAIL]", _C_RED),
    (b"[KILLED]", _C_RED),
    (b"[SKIP]", _C_YELLOW),
)


def _logfilter_utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _logfilter_prefix(use_color: bool) -> bytes:
    ts = _logfilter_utc_now().encode()
    if use_color:
        return b"[" + _C_CYAN + b"in-vm" + _C_RESET + b" " + ts + b"] "
    return b"[in-vm " + ts + b"] "


def render_log_line(level: str, line: bytes, use_color: bool) -> bytes | None:
    """按等级过滤单行日志（不含换行）；None 表示丢弃。"""
    plain = _ANSI.sub(b"", line)
    if level == "brief":
        return None
    if level == "normal" and not plain.startswith(_INVM_PREFIX):
        return None
    if plain.startswith(_INVM_PREFIX) or not line.strip():
        return line
    return _logfilter_prefix(use_color) + line


def colorize_results(line: bytes, use_color: bool) -> bytes:
    """给测试结果标记 [PASS]/[FAIL]/[SKIP]/[KILLED] 上色（仅终端显示）。"""
    if not use_color:
        return line
    for token, color in _RESULT_COLORS:
        line = line.replace(token, color + token + _C_RESET)
    return line


def logfilter(level: str = "normal", src=None, out=None) -> int:
    """终端日志分级过滤器：从 src（二进制）读入，按等级过滤后写到 out（二进制）。

    等级语义：
      verbose  全部转发；非 [in-vm ...] 标记行自动补 [in-vm <UTC时间戳>] 前缀
      normal   只转发 [in-vm ...] 阶段标记
      brief    全部丢弃
    \\r 进度条（curl 等）用 \\r 重绘同一行，这里按二进制合并：TTY 下原地刷新，
    非 TTY 只输出最后一次重绘并正常加前缀。恒退出 0，避免管道半开撞 SIGPIPE。
    """
    if level not in VALID_LOG_LEVELS:
        sys.stderr.write(f"logfilter: 未知等级: {level}（可选 {', '.join(VALID_LOG_LEVELS)}）\n")
        level = "normal"
    src = src or sys.stdin.buffer
    out = out or sys.stdout.buffer
    use_color = bool(getattr(out, "isatty", lambda: False)())

    def emit_normal(line: bytes) -> None:
        rendered = render_log_line(level, line, use_color)
        if rendered is not None:
            rendered = colorize_results(rendered, use_color)
            out.write(rendered)
            out.write(b"\n")
            out.flush()

    def emit_progress(content: bytes) -> None:
        if level != "verbose":
            return
        if use_color:
            out.write(b"\r")
            out.write(content)
            out.write(b"\n")
        else:
            rendered = render_log_line(level, content, use_color)
            if rendered is not None:
                rendered = colorize_results(rendered, use_color)
                out.write(rendered)
                out.write(b"\n")
        out.flush()

    try:
        line = bytearray()
        progress: bytes | None = None
        saw_cr = False
        buf = b""

        def flush_line() -> None:
            nonlocal line, progress, saw_cr
            final = bytes(line) if line else None
            line.clear()
            if saw_cr:
                if final is not None:
                    progress = final
                emit_progress(progress if progress is not None else b"")
            else:
                emit_normal(final if final is not None else b"")
            progress = None
            saw_cr = False

        for chunk in src:
            buf += chunk
            pos = 0
            while True:
                cr = buf.find(b"\r", pos)
                nl = buf.find(b"\n", pos)
                if cr == -1 and nl == -1:
                    break
                if cr != -1 and (nl == -1 or cr < nl):
                    line.extend(buf[pos:cr])
                    pos = cr + 1
                    if line:
                        progress = bytes(line)
                        line.clear()
                        saw_cr = True
                        if use_color and level == "verbose":
                            out.write(b"\r")
                            out.write(progress)
                            out.flush()
                else:
                    line.extend(buf[pos:nl])
                    pos = nl + 1
                    flush_line()
            buf = buf[pos:]
        if line or saw_cr:
            flush_line()
    except BrokenPipeError:
        _silence_broken_pipe(out)
        for _ in src:
            pass
    return 0


# ===================== CLI =====================
def _silence_broken_pipe(stream):
    # Prevent a second flush failure at interpreter shutdown (exit 120).
    try:
        with open(os.devnull, 'wb') as sink:
            os.dup2(sink.fileno(), stream.fileno())
    except (OSError, ValueError, AttributeError):
        pass


def _diagnostic(message):
    try:
        print(message, file=sys.stderr, flush=True)
    except BrokenPipeError:
        _silence_broken_pipe(sys.stderr)
    except (OSError, ValueError):  # Full filesystem or closed stream.
        pass


class _RunCancelled(BaseException):
    pass


class _RunSignals:
    # Do not raise inside Popen or cleanup: wait for a safe cancellation point.
    def __init__(self):
        self.signum = None
        self.committed = False

    def commit(self):
        self.check()
        self.committed = True

    def request(self, signum, frame):
        self.signum = self.signum or signum

    def check(self):
        if not self.committed and self.signum is not None:
            raise _RunCancelled(self.signum)

    def __enter__(self):
        self.previous = {s: signal.signal(s, self.request) for s in (signal.SIGINT, signal.SIGTERM)}
        return self

    def __exit__(self, *exc):
        for s, handler in self.previous.items():
            signal.signal(s, handler)
        if exc[0] is None and not self.committed:
            self.check()


def _run_cli(image, argv, timeout, copies=(), collects=(), as_json=False, *, kernel=None, initrd=None,
             append=None, mounts=()):
    report = dict(ok=False, phase="image", returncode=None, stdout="", error=None,
                  cleanup="not_needed", logs={}, collected=[])
    try:
        report['phase'] = 'upload'
        for local, remote in copies:
            _check_local_source(local)
            _check_transfer(remote, 900)
        for remote, local in collects:
            _check_transfer(remote, 900)
            _check_local_target(local)
        report['phase'] = 'image'
        with _RunSignals() as signals, vm(image, kernel=kernel, initrd=initrd, append=append,
                                         _report=report if as_json else None, _signals=signals,
                                         mounts=mounts) as guest:
            signals.check()
            report["phase"] = "upload"
            for local, remote in copies:
                guest.put(local, remote)
                signals.check()
            report["phase"] = "command"
            result = guest.run(argv, timeout=timeout)
            report.update(returncode=result.returncode, stdout=result.stdout)
            if not as_json:
                sys.stdout.write(result.stdout)
            report["phase"] = "collect"
            for remote, local in collects:
                guest.get(remote, local)
                report["collected"].append(local)
            signals.commit()
        rc = result.returncode
        report.update(ok=rc == 0, phase="completed")
    except _RunCancelled as error:
        signum = error.args[0]
        rc = 128 + signum
        message = f"cancelled by {signal.Signals(signum).name}"
        report["error"] = dict(code="cancelled", message=message)
        if not as_json:
            print(f"run {image}: {message}", file=sys.stderr)
    except (Timeout, OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        timed_out = isinstance(error, Timeout)
        rc = 124 if timed_out else 125
        kind = "timeout" if timed_out else "infrastructure"
        report["error"] = dict(code=kind, message=str(error))
        if not as_json:
            print(f"run {image}: {kind}: {error}", file=sys.stderr)
    if as_json:
        print(json.dumps(report))
    return rc


def _valid_instance(name):
    return re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]*', name) is not None


@contextmanager
def _instance_file(path, directory=None):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(fd, 'rb') as f:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            raise ValueError('expected a private regular file')
        yield f


def _instances(directory):
    for filename in sorted(os.listdir(directory)) if os.path.exists(directory) else []:
        if filename.endswith('.vmkit.json'):
            name = filename.removesuffix('.vmkit.json')
            if _valid_instance(name):
                yield _Instance(name, directory)


def _gc_instances(directory, apply, as_json):
    rows = []
    for instance in _instances(directory):
        cleaning = False
        try:
            info = instance.read()
            reason = instance.gc_skip_reason(info)
            if not reason and apply:
                with _directory_lock(directory, flags=os.O_NOFOLLOW):
                    current = instance.read()
                    if current != info:
                        reason = 'state changed'
                    else:
                        reason = instance.gc_skip_reason(current)
                        if not reason:
                            cleaning = True
                            instance._cleanup(current)
            action = 'skipped' if reason else ('removed' if apply else 'would_remove')
        except (OSError, ValueError, RuntimeError, RecursionError):
            action, reason = ('failed', 'cleanup failed') if cleaning else ('skipped', 'unverified or busy')
        rows.append(dict(name=instance.name, action=action, reason=reason))
    if as_json:
        print(json.dumps(rows))
    else:
        for row in rows:
            print(row['name'], row['action'], row['reason'] or '', sep='\t')
    return 125 if any(row['action'] == 'failed' for row in rows) else 0


def _show_instances(directory, as_json):
    rows = []
    for instance in _instances(directory):
        try:
            rows.append(instance.status())
        except (OSError, ValueError, RuntimeError, RecursionError) as error:
            rows.append(dict(name=instance.name, image=None, pid=None, status='unknown', error=str(error)))
    if as_json:
        print(json.dumps(rows))
    else:
        print('NAME\tIMAGE\tPID\tSTATUS')
        for row in rows:
            print(row['name'], row['image'] or '-', row['pid'] or '-', row['status'], sep='\t')
    return 0


def _check_instance_directory(directory):
    if os.path.realpath(directory) != os.path.abspath(directory):
        raise ValueError('instance directory cannot contain a symlink')


class _Instance:
    def __init__(self, name, directory):
        self.name = name
        self.directory = os.path.abspath(directory)
        prefix = os.path.join(self.directory, name)
        self.state = prefix + '.vmkit.json'
        self.disk = prefix + '.qcow2'
        self.sock = prefix + '.sock'

    def gc_skip_reason(self, info):
        # pid=None 也可能处于创建或回滚中. 只回收已完成启动且确认退出的实例.
        if info.get('ready') is not True or info.get('starting') is not False or info['pid'] is None:
            return 'incomplete startup or shutdown'
        if self.status(info)['status'] != 'stopped':
            return 'running'
        for key in ('disk', 'socket', 'logs_id'):
            identity = info.get(key)
            if (not isinstance(identity, list) or len(identity) != 2
                    or not all(type(n) is int and n >= 0 for n in identity)):
                return 'invalid identity'
        if info.get('qga') is not None:
            identity = info.get('qga')
            if (not isinstance(identity, list) or len(identity) != 2
                    or not all(type(n) is int and n >= 0 for n in identity)):
                return 'invalid identity'
        with self._log_directory(info):
            pass
        self._transfer_socket(info)
        self._qga_socket(info)
        self._share_files(info)
        # 在删除任一文件前先验证全部剩余资源. QEMU 退出时可能已删除串口.
        for path, key, kind in ((self.disk, 'disk', stat.S_IFREG), (self.sock, 'socket', stat.S_IFSOCK)):
            try:
                if VMGroup._identity(path, kind) != info[key] or os.lstat(path).st_nlink != 1:
                    return 'ownership conflict'
            except FileNotFoundError:
                pass
        return None

    def _transfer_socket(self, info):
        if info.get('transfer') is None:
            return None
        with self._log_directory(info):
            path = os.path.join(info['logs'], 'transfer.sock')
            try:
                if VMGroup._identity(path, stat.S_IFSOCK) != info['transfer']:
                    raise RuntimeError('transfer socket ownership changed')
            except FileNotFoundError:
                return None
            return path

    def _qga_socket(self, info):
        if info.get('qga') is None:
            return None
        identity = info['qga']
        if (not isinstance(identity, list) or len(identity) != 2
                or not all(type(n) is int and n >= 0 for n in identity)):
            raise ValueError('invalid qga identity')
        with self._log_directory(info):
            path = os.path.join(info['logs'], 'qga.sock')
            try:
                if VMGroup._identity(path, stat.S_IFSOCK) != identity:
                    raise RuntimeError('qga socket ownership changed')
            except FileNotFoundError:
                return None
            return path

    def _share_files(self, info):
        if not isinstance(info.get('share_files', {}), dict):
            raise ValueError('invalid share metadata')
        if not info.get('share_files'):
            return []
        paths = []
        with self._log_directory(info):
            for filename, identity in info['share_files'].items():
                if not re.fullmatch(r'fs[0-9]+\.sock(?:\.pid)?', filename):
                    raise ValueError('invalid share filename')
                path = os.path.join(info['logs'], filename)
                kind = stat.S_IFREG if filename.endswith('.pid') else stat.S_IFSOCK
                try:
                    if VMGroup._identity(path, kind) != identity:
                        raise RuntimeError('share socket ownership changed')
                except FileNotFoundError:
                    continue
                paths.append(path)
        return paths

    def _cleanup(self, info):
        # Only cleanup tolerates a missing log directory. A replaced directory
        # or an invalid identity must still fail closed.
        try:
            paths = self._share_files(info)
            transfer = self._transfer_socket(info)
            qga = self._qga_socket(info)
        except FileNotFoundError:
            paths, transfer, qga = [], None, None
        if transfer:
            paths.append(transfer)
        if qga:
            paths.append(qga)
        for path in paths:
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass
        for path, key, kind in ((self.sock, 'socket', stat.S_IFSOCK), (self.disk, 'disk', stat.S_IFREG)):
            try:
                if VMGroup._identity(path, kind) != info[key]:
                    raise RuntimeError(f'ownership changed: {path}')
                os.unlink(path)
            except FileNotFoundError:
                pass
        os.unlink(self.state)

    def up(self, image, signals=None, mounts=()):
        _check_instance_directory(self.directory)
        spec = load_image(image)
        if spec['transport'] != 'serial':
            raise ValueError('up requires a serial image')
        os.makedirs(self.directory, mode=0o700, exist_ok=True)
        with _directory_lock(self.directory, flags=os.O_NOFOLLOW):
            for path in (self.state, self.disk, self.sock):
                if os.path.lexists(path):
                    raise FileExistsError(path)
            logs = tempfile.mkdtemp(dir=self.directory, prefix=self.name + '-')
            info = dict(name=self.name, directory=self.directory, image=image, logs=logs,
                        logs_id=VMGroup._identity(logs, stat.S_IFDIR),
                        uuid=str(uuid.uuid4()), pid=None, socket=None, disk=None, ready=False, rebootable=True,
                        phase='creating', starting=False)
            machine = QemuVM(self.name, serial_sock=self.sock, mem=spec['memory'], smp=spec['cpus'],
                             disks=[{'path': self.disk, 'format': 'qcow2'}], no_reboot=False,
                             extra=['-nic', 'none', '-uuid', info['uuid']],
                             log_path=os.path.join(logs, 'qemu.log'))
            machine._run_signals = signals
            shares = ExitStack()
            _save_state(self.state, info)
            try:
                if mounts:
                    _start_shares(machine, logs, mounts, shares)
                    info['mounts'] = [target for _, _, target in machine._shares]
                    info['share_files'] = {}
                    for _, tag, _ in machine._shares:
                        for suffix, kind in (('.sock', stat.S_IFSOCK), ('.sock.pid', stat.S_IFREG)):
                            path = os.path.join(logs, tag + suffix)
                            if os.path.lexists(path):
                                info['share_files'][tag + suffix] = VMGroup._identity(path, kind)
                def save():
                    _save_state(self.state, info)

                def register_disk(identity):
                    info['disk'] = identity
                    save()

                with _registered_file(self.disk, register_disk):
                    pass
                create_overlay(spec['disk'], self.disk, backing_format=spec['format'])
                if signals:
                    signals.check()
                info['starting'] = True
                _start_registered(machine, info, save, transfer=os.path.join(logs, 'transfer.sock'),
                                  qga=os.path.join(logs, 'qga.sock'), timeout=30)
                with _serial_lock(self.sock, instance=self.name, op='up', blocking=False,
                                  hint=_QGA_BUSY_HINT):
                    con = Console(self.sock, log_path=os.path.join(logs, 'serial.log'))
                    try:
                        _build_login(machine, con)
                        if mounts:
                            _mount_shares(Guest(machine, con, logs), info['mounts'])
                        _check_startup(machine, 'login')
                    finally:
                        con.close()
                if info['socket'] != VMGroup._identity(self.sock, stat.S_IFSOCK):
                    raise RuntimeError(f'ownership changed: {self.sock}')
                if info['transfer'] != VMGroup._identity(os.path.join(logs, 'transfer.sock'), stat.S_IFSOCK):
                    raise RuntimeError('transfer socket ownership changed')
                if info.get('qga') != VMGroup._identity(os.path.join(logs, 'qga.sock'), stat.S_IFSOCK):
                    raise RuntimeError('qga socket ownership changed')
                info.update(ready=True, starting=False, phase='running')
                _save_state(self.state, info)
                if signals:
                    signals.commit()
                print(f'{self.name} ready; logs: {logs}', flush=True)
                # virtiofsd exits on QEMU disconnect; never signal it by a saved PID.
                shares.pop_all()
            except BaseException:
                info.update(starting=False, ready=False, phase='stopping')
                if machine.proc is not None:
                    info['pid'] = machine.proc.pid
                try:
                    with shares:
                        _stop_foreground(machine)
                    info.update(pid=None, phase='cleanup_pending')
                    self._cleanup(info)
                except Exception:
                    _save_state(self.state, info)
                    raise
                finally:
                    _diagnostic(f'up {self.name} failed; logs: {logs}')
                raise
            finally:
                if machine.logf:
                    machine.logf.close()

    def read(self):
        with _instance_file(self.state) as f:
            raw = f.read(65537)
            if len(raw) > 65536:
                raise ValueError('oversized instance metadata')
            info = json.loads(raw)
        if (not isinstance(info, dict) or info.get('name') != self.name
                or info.get('directory') != self.directory or not isinstance(info.get('image'), str)
                or not _valid_instance(info['image']) or 'pid' not in info
                or not isinstance(info.get('uuid'), str) or str(uuid.UUID(info['uuid'])) != info['uuid']):
            raise ValueError('invalid instance metadata')
        return info

    def status(self, info=None):
        if info is None:
            info = self.read()
        pid = info['pid']
        state = 'starting' if info.get('phase') == 'creating' or (info.get('starting') and pid is None) else 'stopped'
        if pid is not None:
            with _verified_pid(pid, info['uuid'], self.name) as fd:
                if fd is not None:
                    state = 'starting'
                    if info.get('ready') is True:
                        if (info.get('socket') != VMGroup._identity(self.sock, stat.S_IFSOCK)
                                or info.get('disk') != VMGroup._identity(self.disk, stat.S_IFREG)):
                            raise RuntimeError('instance file ownership changed')
                        state = 'running'
        return dict(name=self.name, image=info['image'], pid=pid, status=state)

    def _wait_record(self, token):
        try:
            info = self.read()
        except FileNotFoundError:
            return None
        if token is not None and token != info['uuid']:
            raise RuntimeError('instance replaced while waiting')
        return info

    def wait(self, target, timeout):
        deadline = time.monotonic() + timeout
        token = None
        while True:
            info = self._wait_record(token)
            if info is None:
                # up may publish state and create the disk between these reads.
                residual = False
                for path in (self.sock, self.disk):
                    try:
                        os.lstat(path)
                    except FileNotFoundError:
                        continue
                    residual = True
                    break
                info = self._wait_record(token)
                if info is None:
                    if residual:
                        raise RuntimeError('missing instance metadata with residual resources')
                    if target == 'stopped':
                        return
            if info is not None:
                token = info['uuid']
                # Only an explicit cleanup phase proves a null PID is terminal.
                if info['pid'] is not None or info.get('phase') == 'cleanup_pending':
                    try:
                        state = self.status(info)['status']
                    except FileNotFoundError:
                        if self._wait_record(token) == info:
                            raise RuntimeError('missing instance resource')
                    else:
                        if state == target and self._wait_record(token) == info:
                            return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise Timeout(f'timeout waiting for {target}')
            time.sleep(min(0.2, remaining))

    def inspect(self):
        info = self.read()
        row = self.status(info)
        for key, path, kind in (('socket', self.sock, stat.S_IFSOCK), ('disk', self.disk, stat.S_IFREG)):
            if key not in info:
                raise ValueError('incomplete instance metadata')
            row[key] = None
            if os.path.lexists(path):
                if info[key] != VMGroup._identity(path, kind):
                    raise RuntimeError('instance file ownership changed')
                row[key] = path
        row['logs'] = {}
        with self._log_directory(info) as fd:
            for key in ('serial', 'qemu'):
                filename = key + '.log'
                try:
                    with _instance_file(filename, fd):
                        row['logs'][key] = os.path.join(info['logs'], filename)
                except FileNotFoundError:
                    row['logs'][key] = None
        return row

    @contextmanager
    def _log_directory(self, info):
        logs = info.get('logs')
        if (not isinstance(logs, str) or os.path.dirname(logs) != self.directory
                or not re.fullmatch(re.escape(self.name) + r'-[a-z0-9_]{8}', os.path.basename(logs))):
            raise ValueError('invalid instance log directory')
        fd = os.open(logs, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
        try:
            st = os.fstat(fd)
            if 'logs_id' in info and info['logs_id'] != [st.st_dev, st.st_ino]:
                raise ValueError('instance log directory ownership changed')
            yield fd
        finally:
            os.close(fd)

    def logs(self, qemu, tail):
        with self._log_directory(self.read()) as fd:
            with _instance_file('qemu.log' if qemu else 'serial.log', fd) as f:
                if tail is not None:
                    size = f.seek(0, os.SEEK_END)
                    pos, needed = size, tail
                    while pos and needed:
                        start = max(0, pos - 65536)
                        f.seek(start)
                        block = f.read(pos - start)
                        if pos == size:
                            block = block.removesuffix(b'\n')
                        count = block.count(b'\n')
                        if count >= needed:
                            pos = start + len(block.rsplit(b'\n', needed)[0]) + 1
                            break
                        needed -= count
                        pos = start
                    f.seek(pos)
                import codecs
                decoder = codecs.getincrementaldecoder('utf-8')('replace')
                while chunk := f.read(65536):
                    sys.stdout.write(decoder.decode(chunk))
                sys.stdout.write(decoder.decode(b'', final=True))

    def reboot(self, timeout):
        _check_instance_directory(self.directory)
        deadline = time.monotonic() + timeout

        def remaining():
            seconds = deadline - time.monotonic()
            if seconds <= 0:
                raise Timeout('reboot deadline exceeded')
            return seconds

        def boot_id():
            result = guest.run(['cat', '/proc/sys/kernel/random/boot_id'], timeout=remaining())
            if result.returncode:
                raise RuntimeError('cannot read guest boot_id')
            return uuid.UUID(result.stdout.strip())

        with _directory_lock(self.directory, flags=os.O_NOFOLLOW):
            info = self.read()
            if info.get('rebootable') is not True:
                raise RuntimeError('requires a reboot-capable instance created by up')
            if self.status(info)['status'] != 'running':
                raise RuntimeError('instance not running')
            with _serial_lock(self.sock, instance=self.name, op='reboot', blocking=False,
                              hint=_QGA_BUSY_HINT):
                con = Console(self.sock)
                guest = Guest(None, con, self.directory)
                try:
                    con._startup_check = remaining
                    con.connect(remaining())
                    login_alpine(con, remaining())
                    before = boot_id()
                    if self.read() != info or self.status(info)['status'] != 'running':
                        raise RuntimeError('instance changed before reboot')
                    remaining()
                    info.update(ready=False, phase='rebooting')
                    _save_state(self.state, info)
                    # 丢弃旧提示符, 等新系统自行启动. 不向 SYSLINUX 发送回车.
                    token = uuid.uuid4().hex
                    con.sendline(f"printf '%s:reboot\\n' {token}; reboot && sleep 60")
                    con._startup_check = remaining
                    con.read_until(token.encode() + rb':reboot\r?\n', remaining())
                    login_alpine(con, remaining(), wake=False)
                    if boot_id() == before:
                        raise RuntimeError('guest boot_id unchanged')
                    if info.get('mounts'):
                        _mount_shares(guest, info['mounts'], remaining())
                    ready = dict(info, ready=True, phase='running')
                    if self.read() != info or self.status(ready)['status'] != 'running':
                        raise RuntimeError('instance changed during reboot')
                    remaining()
                    _save_state(self.state, ready)
                finally:
                    con.close()

    def down(self):
        if not os.path.lexists(self.directory):
            return
        with _directory_lock(self.directory, flags=os.O_NOFOLLOW):
            if not os.path.lexists(self.state):
                if os.path.lexists(self.sock) or os.path.lexists(self.disk):
                    raise RuntimeError(f'missing instance metadata: {self.state}')
                return
            VMGroup._identity(self.state, stat.S_IFREG)
            with open(self.state) as f:
                info = json.load(f)
            if (not isinstance(info, dict) or info.get('name') != self.name
                    or info.get('directory') != self.directory
                    or not {'uuid', 'pid', 'socket', 'disk'} <= info.keys()):
                raise RuntimeError(f'instance ownership mismatch: {self.state}')
            if info['pid'] is not None:
                # Keep the last verified state if stopping is refused or times out.
                _stop_group_pid(info['pid'], info['uuid'], self.name)
            elif info.get('phase') not in ('creating', 'cleanup_pending') and (
                    info.get('starting') or info.get('phase') is not None):
                raise RuntimeError('cannot verify interrupted startup without a PID')
            info.update(pid=None, ready=False, starting=False, phase='cleanup_pending')
            _save_state(self.state, info)
            self._cleanup(info)


def _cp_pair(src, dst, parser):
    # A colon before the first slash identifies the guest, as in scp.
    def endpoint(value):
        if not value:
            parser.error('cp requires file or directory paths')
        if ':' not in value.split('/', 1)[0]:
            return None, value
        name, _, path = value.partition(':')
        if not _valid_instance(name) or not path.startswith('/') or path.endswith('/'):
            parser.error('expected NAME:/absolute/guest/path')
        return name, path

    source, src = endpoint(src)
    target, dst = endpoint(dst)
    if bool(source) == bool(target):
        parser.error('exactly one endpoint must be NAME:/absolute/guest/path')
    return source or target, bool(source), (src, dst)


@contextmanager
def _attached_guest(sock, *, instance=None, op='exec', blocking=False, timeout=None,
                    deadline=None, check=None, hint=''):
    directory = os.path.dirname(sock) or '.'
    if instance is None:
        instance = os.path.basename(sock) or sock
    with _serial_lock(sock, instance=instance, op=op, blocking=blocking, timeout=timeout,
                      deadline=deadline, check=check, hint=hint):
        con = Console(sock)
        try:
            con.connect(10)
            login_alpine(con, 60)
            yield Guest(None, con, directory)
        finally:
            con.close()


def _cp_cli(ns, parser):
    name, download, paths = _cp_pair(ns.src, ns.dst, parser)
    try:
        _check_instance_directory(ns.dir)
        instance = _Instance(name, ns.dir)
        try:
            info = instance.read()
        except FileNotFoundError:
            info = None
        if info is not None:
            qga_path = instance._qga_socket(info)
            if qga_path:
                guest = Guest(None, None, info['logs'], instance=instance, instance_info=info,
                              qga_socket=qga_path, qga_dir=info['logs'], instance_name=name)
                try:
                    if download:
                        guest.get(*paths)
                    else:
                        guest.put(*paths)
                    return 0
                except _QgaUnavailable:
                    pass
        with _attached_guest(os.path.join(ns.dir, name + '.sock'), instance=name, op='cp',
                             blocking=True, timeout=_TRANSFER_TIMEOUT, hint=_QGA_BUSY_HINT) as guest:
            if download:
                guest.get(*paths)
            else:
                guest.put(*paths)
        return 0
    except KeyboardInterrupt:
        _diagnostic(f'cp {name}: cancelled')
        return 130
    except (Timeout, OSError, ValueError, RuntimeError) as error:
        _diagnostic(f'cp {name}: {error}')
        return 124 if isinstance(error, Timeout) else 125


def _exec_cli(ns, command, parser):
    if not ns.ssh and (ns.port is not None or ns.user is not None or ns.key is not None or ns.insecure):
        parser.error('--port, --user, --key, --insecure require --ssh')
    if (ns.ssh or ns.socket) and ns.dir is not None:
        parser.error('--dir requires an instance name')
    if not ns.target or not (ns.ssh or ns.socket or _valid_instance(ns.target)):
        parser.error('expected an instance name, --socket PATH or --ssh HOST')
    try:
        if ns.ssh:
            _shell_command(command, ns.timeout)
        else:
            _prepare_serial_command(command, ns.timeout)
    except ValueError as error:
        parser.error(str(error))
    try:
        if ns.ssh:
            ssh = SshConsole(ns.target, port=22 if ns.port is None else ns.port,
                             user='root' if ns.user is None else ns.user, keyfile=ns.key,
                             strict_host_checking=not ns.insecure)
            result = ssh.run(command, timeout=ns.timeout)
            if result.stderr:
                _diagnostic(result.stderr.removesuffix('\n'))
        else:
            directory = 'logs' if ns.dir is None else ns.dir
            if ns.socket:
                sock = ns.target
                label = os.path.basename(ns.target) or ns.target
            else:
                _check_instance_directory(directory)
                sock = os.path.join(directory, ns.target + '.sock')
                label = ns.target
            with _attached_guest(sock, instance=label, op='exec', blocking=False,
                                 hint=_QGA_BUSY_HINT) as guest:
                result = guest.run(command, timeout=ns.timeout)
    except (Timeout, OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        _diagnostic(f'exec {ns.target}: {error}')
        return 124 if isinstance(error, Timeout) else 125
    try:
        sys.stdout.write(result.stdout)
        sys.stdout.flush()
    except BrokenPipeError:
        _silence_broken_pipe(sys.stdout)
    except (OSError, ValueError) as error:
        _diagnostic(f'exec {ns.target}: stdout (rc={result.returncode}): {error}')
        return 125
    return result.returncode


def _cli() -> int:
    import argparse, json
    argv = sys.argv[1:]

    ap = argparse.ArgumentParser(
        prog="vmkit", formatter_class=argparse.RawDescriptionHelpFormatter,
        description="""使用本地镜像运行临时 VM. 先检查环境, 再选一次性测试或多轮操作:
  python3 vmkit.py doctor --deep
  python3 vmkit.py doctor --image alpine
  python3 vmkit.py run alpine --json -- uname -r

  python3 vmkit.py up alpine --name dev
  python3 vmkit.py cp ./app dev:/tmp/app
  python3 vmkit.py exec dev -- /tmp/app
  python3 vmkit.py down dev""")
    sub = ap.add_subparsers(dest="cmd", required=True)

    wait = sub.add_parser('wait', help='等待串口实例运行或停止, 不占用串口')
    wait.add_argument('name')
    wait.add_argument('--dir', default='logs')
    wait.add_argument('--for', dest='target', choices=('running', 'stopped'), default='running')
    wait.add_argument('--timeout', type=float, default=120, help='等待秒数, 默认 120')
    inspect = sub.add_parser('inspect', help='查看单个串口实例的状态和路径')
    inspect.add_argument('name')
    inspect.add_argument('--dir', default='logs')
    inspect.add_argument('--json', action='store_true')
    gc = sub.add_parser('gc', allow_abbrev=False, help='预览已停止实例的清理计划')
    gc.add_argument('--dir', default='logs')
    gc.add_argument('--json', action='store_true')
    gc.add_argument('--apply', action='store_true', help='在重新核对归属后清理, 保留日志')
    ps = sub.add_parser('ps', help='列出 up 创建的实例')
    ps.add_argument('--dir', default='logs')
    ps.add_argument('--json', action='store_true')
    logs = sub.add_parser('logs', help='读取实例启动日志')
    logs.add_argument('name')
    logs.add_argument('--dir', default='logs')
    logs.add_argument('--tail', type=int, metavar='N')
    logs.add_argument('--qemu', action='store_true')
    reboot = sub.add_parser('reboot', help='原地重启 up 实例并验证 boot_id')
    reboot.add_argument('name')
    reboot.add_argument('--dir', default='logs')
    reboot.add_argument('--timeout', type=float, default=120)
    up = sub.add_parser('up', help='启动独立串口实例并等登录就绪')
    up.add_argument('image')
    up.add_argument('-v', dest='mounts', type=_mount_spec, action='append', default=[], metavar='HOST:/PATH:ro',
                    help='只读 VirtioFS 共享, 可重复')
    up.add_argument('--name', required=True)
    down = sub.add_parser('down', help='停止实例并删除临时盘, 保留日志')
    down.add_argument('name')
    for parser in (up, down):
        parser.add_argument('--dir', default='logs', help='实例目录, 默认 logs')

    cp = sub.add_parser('cp', help='通过 Virtio Serial 复制文件或目录, 仅一端为 NAME:/PATH',
                        description='上传: cp LOCAL NAME:/PATH; 下载: cp NAME:/PATH LOCAL; '
                                    '支持文件、目录和符号链接, 覆盖已有目标')
    cp.add_argument('--dir', default='logs', help='串口目录, 默认 logs')
    cp.add_argument('src')
    cp.add_argument('dst')

    rp = sub.add_parser("run", allow_abbrev=False, help="启动一次性串口 VM 执行命令", usage="vmkit run IMAGE [--json] [-v HOST:/PATH:ro]... [--cp SRC DST]... [--kernel FILE [--initrd FILE] --append CMDLINE] [--timeout N] -- COMMAND [ARG ...]")
    rp.add_argument('-v', dest='mounts', type=_mount_spec, action='append', default=[], metavar='HOST:/PATH:ro',
                    help='通过 VirtioFS 只读共享目录, 必须指定 :ro, 可重复')
    rp.add_argument('--kernel', help='从宿主机内核文件直接启动, 需显式指定 --append')
    rp.add_argument('--initrd', help='可选的宿主机 initramfs 文件, 需 --kernel')
    rp.add_argument('--append', help='完整内核命令行, 指定实际 root 和 console=ttyS0')
    rp.add_argument('--cp', nargs=2, action='append', default=[], metavar=('SRC', 'DST'),
                    help='一端为 IMAGE:/PATH, 执行前上传或执行后下载, 可重复')
    rp.add_argument("--json", action="store_true", help="输出一个 JSON 对象, 区分 guest 返回码与运行错误")
    rp.add_argument("image")
    rp.add_argument("--timeout", type=float, default=30, help="命令超时秒数, 默认 30")

    dp = sub.add_parser("doctor", help="检查运行依赖和可选的本地镜像")
    dp.add_argument("--image", metavar="NAME", help="检查 images/NAME/image.json 及对应传输工具")
    dp.add_argument("--deep", action="store_true", help="暂停启动临时无网 VM 验证 KVM、覆盖盘和串口")
    dp.add_argument("--json", action="store_true", help="输出 JSON 检查结果")

    # qemu start/stop/status(zfs-compat 调用面)
    p = sub.add_parser("qemu", help="QEMU VM 生命周期(qcow2/hostfwd/q35 等 via spec json)")
    qsub = p.add_subparsers(dest="qcmd", required=True)
    qs = qsub.add_parser("start"); qs.add_argument("name"); qs.add_argument("spec")
    qstop = qsub.add_parser("stop"); qstop.add_argument("name"); qstop.add_argument("--pidfile")
    qstat = qsub.add_parser("status"); qstat.add_argument("name"); qstat.add_argument("--pidfile")

    # VMGroup
    lp = sub.add_parser("launch", help="从 group.json 起一组 VM")
    lp.add_argument("group")
    sp = sub.add_parser("stop", help="停掉 group.json 对应的一组 VM")
    sp.add_argument("group")

    # build
    bp = sub.add_parser("build", help="build_base(distro=...) 分发;spec 为构建器参数 JSON")
    bp.add_argument("distro"); bp.add_argument("spec")

    # provision-cloud:起 cloud 镜像 VM 跑 provisioning
    pc = sub.add_parser("provision-cloud",
                        help="起 cloud 镜像 VM 并跑 provisioning(spec 为 provision_cloud_vm 参数 JSON)")
    pc.add_argument("spec")

    # logfilter:按等级过滤 stdin 日志
    lfp = sub.add_parser("logfilter",
                         help="按 brief/normal/verbose 过滤 stdin 日志到 stdout")
    lfp.add_argument("level", nargs="?", default="normal")

    # status:扫描目录下的 *.pid
    st = sub.add_parser("status", help="扫描 pidfile 目录列出运行中 VM")
    st.add_argument("--dir", default=".")

    es = sub.add_parser('exec', allow_abbrev=False, help='通过实例名, 串口或 SSH 执行命令',
                        usage='vmkit exec (NAME | --socket PATH | --ssh HOST) [OPTIONS] -- COMMAND [ARG ...]',
                        description='透传命令退出码. 需要 shell 语法时使用 -- sh -c SCRIPT.')
    mode = es.add_mutually_exclusive_group()
    mode.add_argument('--socket', action='store_true', help='目标为 Alpine 串口路径')
    mode.add_argument('--ssh', action='store_true', help='目标为 SSH 主机')
    es.add_argument('--dir', help='实例目录, 默认 logs')
    es.add_argument('--timeout', type=float, default=30, help='命令超时秒数, 默认 30')
    es.add_argument("--port", type=int)
    es.add_argument("--user")
    es.add_argument("--key")
    es.add_argument("--insecure", action="store_true",
                    help="关闭 host key 校验(仅限可信/一次性环境)")
    es.add_argument('target', help='实例名, 串口路径或 SSH 主机')

    # port-free:端口是否可绑定(复用 port_free,供 shell 编排做端口预检)
    pf = sub.add_parser("port-free", help="端口是否可绑定（0=可绑定，1=已占用）")
    pf.add_argument("--host", default="127.0.0.1")
    pf.add_argument("--port", type=int, required=True)

    # seed-iso:把 user-data/meta-data 内容打包成 NoCloud seed ISO
    si = sub.add_parser("seed-iso", help="把 user-data/meta-data 内容打包成 cloud-init seed ISO")
    si.add_argument("--out", required=True)
    si.add_argument("--user-data", required=True, help="user-data 文件路径")
    si.add_argument("--meta-data", required=True, help="meta-data 文件路径")
    si.add_argument("--volume-label", default="cidata")

    # ssh:SSH 编排原语(wait=等可连 / wait-drop=等掉线)
    shp = sub.add_parser("ssh", help="SSH 编排原语（wait=等 SSH 可连，wait-drop=等 SSH 掉线）")
    sshsub = shp.add_subparsers(dest="scmd", required=True)
    sw = sshsub.add_parser("wait", help="等 SSH 可连（带退避），超时退出 1")
    swd = sshsub.add_parser("wait-drop", help="等 SSH 掉线，超时退出 1")
    for pp in (sw, swd):
        pp.add_argument("--host", default="127.0.0.1")
        pp.add_argument("--port", type=int, default=22)
        pp.add_argument("--user", default="root")
        pp.add_argument("--key")
        pp.add_argument("--insecure", action="store_true",
                        help="关闭 host key 校验(仅限可信/一次性环境)")
        pp.add_argument("--timeout", type=float, default=120.0)

    if argv[:1] in (['run'], ['exec']):
        split = argv.index('--') if '--' in argv else len(argv)
        ns = ap.parse_args(argv[:split])
        parser = es if ns.cmd == 'exec' else rp
        command = argv[split + 1:]
        if not command:
            parser.error('expected -- COMMAND [ARG ...]')
        if not math.isfinite(ns.timeout) or ns.timeout <= 0:
            parser.error('--timeout must be positive and finite')
        if ns.cmd == 'exec':
            return _exec_cli(ns, command, es)
        uploads, downloads = [], []
        for src, dst in ns.cp:
            name, download, paths = _cp_pair(src, dst, rp)
            if name != ns.image:
                rp.error(f'--cp guest must be {ns.image}:/PATH')
            (downloads if download else uploads).append(paths)
        boot = {key: getattr(ns, key) for key in ('kernel', 'initrd', 'append') if getattr(ns, key) is not None}
        if ns.mounts:
            boot['mounts'] = ns.mounts
        return _run_cli(ns.image, command, ns.timeout, uploads, downloads, ns.json, **boot)

    ns = ap.parse_args(argv)
    if ns.cmd in ('ps', 'logs', 'inspect', 'wait', 'gc'):
        if ns.cmd == 'wait' and (not _valid_instance(ns.name) or not math.isfinite(ns.timeout) or ns.timeout <= 0):
            wait.error('expected a valid instance name and a positive finite timeout')
        if ns.cmd == 'inspect' and not _valid_instance(ns.name):
            inspect.error('invalid instance name')
        if ns.cmd == 'logs' and (not _valid_instance(ns.name) or ns.tail is not None and ns.tail < 0):
            logs.error('expected a valid instance name and non-negative tail count')
        try:
            _check_instance_directory(ns.dir)
            if ns.cmd == 'gc':
                return _gc_instances(ns.dir, ns.apply, ns.json)
            if ns.cmd == 'ps':
                return _show_instances(ns.dir, ns.json)
            instance = _Instance(ns.name, ns.dir)
            if ns.cmd == 'wait':
                try:
                    instance.wait(ns.target, ns.timeout)
                except Timeout as error:
                    print(f'wait {ns.name}: {error}', file=sys.stderr)
                    return 124
                return 0
            if ns.cmd == 'logs':
                instance.logs(ns.qemu, ns.tail)
                return 0
            row = instance.inspect()
            if ns.json:
                print(json.dumps(row))
            else:
                for key in ('name', 'image', 'status', 'pid', 'socket', 'disk'):
                    print(f"{key}: {row[key] or '-'}")
                for key, path in row['logs'].items():
                    print(f"{key}.log: {path or '-'}")
            return 0
        except (OSError, ValueError, RuntimeError, RecursionError) as error:
            if ns.cmd == 'inspect':
                reason = 'instance or resource not found' if isinstance(error, FileNotFoundError) else 'invalid or unverifiable instance'
                print(f'inspect {ns.name}: {reason}', file=sys.stderr)
            else:
                print(f'{ns.cmd}: {error}', file=sys.stderr)
            return 125

    if ns.cmd in ('up', 'down', 'reboot'):
        if ns.cmd == 'reboot' and (not math.isfinite(ns.timeout) or ns.timeout <= 0):
            reboot.error('--timeout must be positive and finite')
        if not _valid_instance(ns.name):
            ap.error('invalid instance name')
        instance = _Instance(ns.name, ns.dir)
        try:
            if ns.cmd == 'up':
                with _RunSignals() as signals:
                    instance.up(ns.image, signals, ns.mounts)
            elif ns.cmd == 'reboot':
                instance.reboot(ns.timeout)
            else:
                instance.down()
            return 0
        except _RunCancelled as error:
            _diagnostic(f'up {ns.name}: cancelled')
            return 128 + error.args[0]
        except (Timeout, OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            _diagnostic(f'{ns.cmd} {ns.name}: {error}')
            return 124 if isinstance(error, Timeout) else 125

    if ns.cmd == 'cp':
        return _cp_cli(ns, cp)

    if ns.cmd == "doctor":
        report = doctor(ns.image, deep=ns.deep)
        if ns.json:
            print(json.dumps(report))
        else:
            for item in report["checks"]:
                print(f"{'PASS' if item['ok'] else 'FAIL'}  {item['name']}: {item['detail']}")
        return 0 if report["ok"] else 1

    if ns.cmd == "qemu":
        if ns.qcmd == "start":
            with open(ns.spec) as f:
                spec = json.load(f)
            vm = QemuVM.from_spec(ns.name, spec)
            vm.start()
            print(vm.pidfile or (vm.proc.pid if vm.proc else "started"))
            return 0
        name = ns.name
        pidfile = ns.pidfile or f"{name}.pid"
        vm = QemuVM(name, daemonize=True, pidfile=pidfile)
        if ns.qcmd == "stop":
            vm.kill()
            return 0
        # status
        if vm.is_alive():
            print("running")
            return 0
        print("stopped")
        return 1

    if ns.cmd == "launch":
        with open(ns.group) as f:
            g = json.load(f)
        grp = VMGroup(g["base_raw"], g["disks_dir"], g["logs_dir"])
        grp.launch(g.get("vms", {}))
        return 0

    if ns.cmd == "stop":
        with open(ns.group) as f:
            g = json.load(f)
        grp = VMGroup(g["base_raw"], g["disks_dir"], g["logs_dir"])
        grp.stop()
        return 0

    if ns.cmd == "build":
        with open(ns.spec) as f:
            spec = json.load(f)
        build_base(distro=ns.distro, **spec)
        return 0

    if ns.cmd == "provision-cloud":
        try:
            with open(ns.spec) as f:
                spec = json.load(f)
            if not isinstance(spec, dict):
                raise ValueError('spec must be a JSON object')
        except (OSError, ValueError) as e:
            print(f"provision-cloud: {e}", file=sys.stderr)
            return 2
        try:
            out, rc = provision_cloud_vm(**spec)
        except Timeout as e:
            print(f"provision-cloud: timeout: {e}", file=sys.stderr)
            return 124
        except (ValueError, TypeError) as e:
            print(f"provision-cloud: {e}", file=sys.stderr)
            return 2
        except (OSError, RuntimeError, subprocess.SubprocessError) as e:
            print(f"provision-cloud: {e}", file=sys.stderr)
            return 125
        if out:
            sys.stdout.write(out)
        return rc

    if ns.cmd == "logfilter":
        return logfilter(ns.level, sys.stdin.buffer, sys.stdout.buffer)

    if ns.cmd == "status":
        alive = []
        for name in sorted(os.listdir(ns.dir)):
            if not name.endswith(".pid"):
                continue
            path = os.path.join(ns.dir, name)
            try:
                pid = int(open(path).read().strip())
                os.kill(pid, 0)
                alive.append((name, pid))
            except (OSError, ValueError):
                pass
        for name, pid in alive:
            print(f"{name} {pid}")
        return 0

    if ns.cmd == "port-free":
        return 0 if port_free(ns.host, ns.port) else 1

    if ns.cmd == "seed-iso":
        with open(ns.user_data, encoding="utf-8") as f:
            user_data = f.read()
        with open(ns.meta_data, encoding="utf-8") as f:
            meta_data = f.read()
        make_seed_iso(ns.out, user_data=user_data, meta_data=meta_data,
                      volume_label=ns.volume_label)
        return 0

    if ns.cmd == "ssh":
        if not math.isfinite(ns.timeout) or ns.timeout <= 0:
            shp.error('--timeout must be positive and finite')
        s = SshConsole(ns.host, port=ns.port, user=ns.user, keyfile=ns.key,
                       strict_host_checking=not ns.insecure)
        try:
            if ns.scmd == "wait":
                s.connect(timeout=ns.timeout)
            else:
                s.wait_drop(timeout=ns.timeout)
        except Timeout as e:
            print(f"ssh {ns.scmd}: timeout: {e}", file=sys.stderr)
            return 1
        return 0

    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(_cli())
