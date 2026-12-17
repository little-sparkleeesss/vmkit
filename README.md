# vmkit - 为 CI 和开发调试运行临时 Linux 虚拟机

当容器共用宿主机内核不够用时，用 vmkit 启动独立内核，测试程序、自定义内核或多机网络。单文件 `vmkit.py`，只用 Python 标准库，无需 root、常驻管理服务、网桥或 tap。`run` 和 `up` 默认没有网卡。

## 快速开始

宿主机需要 Linux、Python 3、`qemu-system-x86_64`、`qemu-img` 和当前用户可读写的 `/dev/kvm`。在项目根目录运行：

```bash
python3 vmkit.py doctor --deep
python3 vmkit.py doctor --image alpine
python3 vmkit.py run alpine -- uname -r
```

第一条不需要镜像。若第二条提示找不到 `images/alpine/image.json`，请先按下节准备本地镜像。`alpine` 是本地名称，不会自动下载。

| 目的 | 子命令（前面加 `python3 vmkit.py`） |
|---|---|
| 执行一次测试并销毁 VM | `run alpine --json -- uname -a` |
| 多次执行命令 | `up alpine --name dev`、`exec dev -- COMMAND`、`down dev` |
| 复制独立文件 | `cp ./app dev:/tmp/app` 或 `cp dev:/tmp/result ./result` |
| 反复读取构建目录 | `up alpine --name dev -v ./build:/work:ro` |
| 查看实例和启动日志 | `ps --json`、`inspect dev --json`、`logs dev --tail 50` |

CI 用 `run` 或按名称的 `exec` 直接获取 Guest 退出码。需要区别测试失败和环境故障时，用 `run --json` 检查 `error`。多个任务并发使用持久实例时，各自指定独立的 `--dir`。

## 本地镜像与运行自检

```bash
python3 vmkit.py doctor
python3 vmkit.py doctor --image alpine --json
python3 vmkit.py doctor --deep --json
```

默认仅做静态检查。不指定镜像时检查 `qemu-system-x86_64`、`qemu-img` 和 `/dev/kvm` 读写权限。指定镜像时还会校验镜像描述和文件可读性，仅 SSH 镜像需要 `ssh`。全部通过退出 `0`，检查失败退出 `1`。`--json` 输出一个包含 `ok` 和 `checks` 的对象，每项有 `name`、`ok`、`detail`。

`--deep` 额外在临时目录创建空白 raw 盘和 qcow2 覆盖盘，暂停启动无网卡的 QEMU，连接串口 Unix socket，并通过标准输入输出上的 QMP `query-kvm` 确认 KVM 加速已启用。无需 guest 镜像、ISO 或构建工具，不监听网络端口，不执行 guest 代码。可与 `--image` 合用，但探测始终使用临时空盘，不验证指定镜像的启动和登录。

把已有镜像的描述放在当前工作目录的 `images/<name>/image.json`。例如 `images/alpine/image.json`：

```json
{"disk":"base.raw", "format":"raw", "transport":"serial", "memory":256, "cpus":1}
```

`disk`、`format`（`raw` 或 `qcow2`）、`transport`（`serial` 或 `ssh`）必填。`memory`（MiB）和 `cpus` 默认分别为 256 和 1。SSH 镜像可以设置 `user`（默认 `root`）和 `keyfile`（仅填路径，不要写入私钥内容）。`disk` 和 `keyfile` 的相对路径以描述文件所在目录为准。Python 可用 `vmkit.load_image("alpine")` 获取解析后的字典。

### 从 ISO 构建第一个镜像

已有兼容的 base 盘时跳过。准备已校验的 Alpine virt x86_64 ISO，设置 `VMKIT_ISO` 为实际路径。构建需要联网访问 apk 仓库，并临时监听本机回环端口。示例要求新建目录，避免覆盖已有镜像。不要在使用中的 base 上重新构建，也不要提交生成的磁盘和日志。

```bash
export VMKIT_ISO=/path/to/alpine-virt-x86_64.iso
python3 - <<'PY'
import json
from pathlib import Path
import vmkit

folder = Path('images/alpine')
folder.mkdir(parents=True, exist_ok=False)
vmkit.build_base(out_raw=str(folder / 'base.raw'), packages=['iproute2'], http_port=49180)
profile = dict(disk='base.raw', format='raw', transport='serial')
(folder / 'image.json').write_text(json.dumps(profile) + '\n', encoding='utf-8')
PY
python3 vmkit.py run alpine -- uname -r
```

## 一次性串口测试

准备好上面的 `alpine` 镜像，要求支持 Alpine 串口登录、`sh` 和 `base64 -d`。`run` 暂不支持 SSH 镜像。默认没有网卡，每次创建独立的临时 qcow2 覆盖盘，不直接写入 base。

```bash
python3 vmkit.py run alpine -- uname -a
python3 vmkit.py run alpine --timeout 60 -- sh -c 'uname -r && test -e /dev/net/tun'
python3 vmkit.py run alpine \
    --cp ./build/app alpine:/tmp/app \
    --cp alpine:/tmp/result ./result \
    -- sh -c '/tmp/app > /tmp/result'
```

文件传输统一用 `cp 源 目标`。只有一端写成 `名称:/绝对路径`，在前表示取回，在后表示上传。一次性 `run` 的名称就是镜像名，`--cp` 可重复，先上传，再执行命令，最后取回。旧参数 `--copy LOCAL:/PATH` 和 `--collect /PATH:LOCAL` 仍可用。含冒号的本地文件名请加 `./` 前缀。

对已经启动并进入 Alpine shell 的 VM，直接用实例名，不会新建或停止 VM。默认连接 `logs/<名称>.sock`，其他串口目录用 `--dir` 指定。同一串口一次只连接一个客户端。

```bash
python3 vmkit.py cp ./input vm1:/tmp/input
python3 vmkit.py cp vm1:/tmp/result ./result
python3 vmkit.py cp --dir runs/test1/logs vm1:/tmp/report ./report
```

`cp`、`run --cp`、`Guest.put/get` 和 Lab 节点统一通过 Virtio Serial 双向传输二进制文件。`ttyS0` 只负责控制和日志。不依赖网络、SCP、共享目录或临时数据盘。旧的 `--upload-mode` 已移除。旧版运行中的实例没有数据端口，使用 `cp` 前请先保存需要的修改再重建实例。裸 `QemuVM` 和 `VMGroup` 不自动添加传输通道。

仅复制文件时需要 Guest 支持 `CONFIG_VIRTIO_CONSOLE`，能在 `/sys/class/virtio-ports` 找到 `vmkit.transfer`，并提供 `timeout`、`head -c`、`stat`、`mktemp` 和 `sha256sum` 等常用工具。缺少驱动时仍能执行命令，但复制会明确失败，不自动切换协议。请勿并发操作同一控制台。中断后请确认控制台可用，再从头重试。

上传普通文件每个最多 512 MiB，Guest 目标须为绝对路径，父目录须已存在。校验长度和 SHA-256 后才用同目录临时文件替换目标，权限为 `0600` 加源文件执行位。上传失败不执行测试命令。下载普通文件每个最多 256 MiB，宿主机目标必须是可信已有目录中的新文件，拒绝符号链接和覆盖。校验后以 `0600` 权限原子发布，文件系统须支持硬链接。Guest 内容仍须视为不可信。

每个文件默认限时 900 秒。`run` 在命令完成后即使返回非零也依次收集，命令超时或断线时不收集。首个收集失败时停止并返回 125（超时 124），已发布的文件不回滚。

`--` 后按参数原样传递，管道等 shell 语法请显式使用 `sh -c`。`--timeout` 只限制命令执行，默认 30 秒。stdout 只输出命令的串口文本（合并 guest stdout 和 stderr）。退出码跟随 guest，vmkit 超时返回 124、运行环境错误返回 125，guest 也可能返回相同的值。失败时 stderr 提示阶段和保留的日志目录。成功后删除临时目录，无法确认 QEMU 退出时保留覆盖盘。串口日志可能含命令和输出，请按敏感数据处理。

`python3 vmkit.py run alpine --json -- uname -r` 在参数解析成功后只向 stdout 输出一个 JSON 对象，进程退出码与文本模式相同。`ok` 表示命令和运行流程都成功。`phase` 为 `completed` 表示流程已完成，命令本身仍可能失败。`returncode` 和 `stdout` 是 guest 结果，未取得结果时分别为 `null` 和空字符串。`error` 为 `null` 时，即使返回码是 124 或 125 也来自 guest。vmkit 失败时 `error.code` 为 `timeout`、`cancelled` 或 `infrastructure`，`error.message` 和 `phase` 说明原因及阶段。`cleanup` 为 `not_needed`、`completed` 或 `failed`，`logs` 列出保留的日志文件，`collected` 列出已发布的宿主机路径。收集或清理失败不会丢弃此前取得的 guest 结果。

```python
import vmkit

with vmkit.vm("alpine") as guest:
    guest.put("./build/app", "/tmp/app")
    result = guest.run(["uname", "-r"], check=True)
    print(result.stdout, end="")
    guest.run("test -e /dev/net/tun", timeout=10, check=True)
    guest.get("/etc/os-release", "./guest-os-release")
```

`guest.run` 返回 `subprocess.CompletedProcess`，字符串按 shell 脚本执行，列表按 argv 执行。每条命令在独立的 shell 中运行，不继承上条命令的 `cd` 或 `export`。只支持短命令和文本输出，编码后的串口命令行须小于 4096 字节。命令超时后应退出上下文。

### 只读共享目录

```bash
python3 vmkit.py run alpine -v ./inputs:/mnt/inputs:ro -- ls /mnt/inputs
python3 vmkit.py up alpine --name dev -v ./build:/work:ro
python3 vmkit.py exec dev -- sh -c 'cp -a /work /tmp/work && /tmp/work/app'
python3 vmkit.py down dev
```

```python
with vmkit.vm("alpine", mounts=[("./inputs", "/mnt/inputs")]) as guest:
    guest.run(["ls", "/mnt/inputs"], check=True)

with vmkit.lab() as lab:
    node = lab.add("client", image="alpine", mounts=[("./build", "/work")])
    lab.start()
    node.run("ls /work", check=True)
```

`run`、`up` 和 Lab 节点均支持 VirtioFS。`-v` 可重复，必须显式指定 `:ro`；Python 的挂载一律只读。不允许 root、共享宿主机根目录、通过符号链接指定源目录或把 VM 临时目录包含在共享范围内。guest 目标必须是互不重叠的绝对非根路径，已有目录须为空。**只读不等于保密**：guest 能看到共享目录下可读的内容和运行期间的变化。只共享为测试单独准备的输入目录，不要共享含密钥、配置或私有数据的工作区。

`up` 共享在实例运行期间一直可用。`vmkit.py reboot` 会重新挂载，`down` 断开 QEMU 后辅助进程自行退出。不要移动共享目录。需要独立可写副本或本地文件系统语义时，在 Guest 内复制到普通目录再操作。

为了让 guest 重新打开文件时看到宿主机替换后的内容，使用 `--cache never`。共享不是快照，正在读取的文件仍可能改变。可运行 `VMKIT_TEST_IMAGE=alpine VMKIT_TEST_VIRTIOFS=1 python3 tests/test_kvm.py KVMTests.test_virtiofs -v` 验证当前环境。

需要支持 `--readonly`、`--cache never`、namespace 沙箱和 UID/GID 映射的 `virtiofsd`（优先查找 `PATH`，其次 `/usr/libexec/virtiofsd`），宿主机须允许非特权用户命名空间，QEMU 须支持共享 memfd 和 vhost-user-fs，guest 内核须支持 VirtioFS。每个目录使用独立的沙箱进程，启动失败时不关闭沙箱、不改用可写共享，日志保留在运行目录下的 `fsN.log`。未指定挂载时不需要这些依赖。

## 临时多机实验室

```python
import vmkit

with vmkit.lab() as lab:
    client = lab.add("client", image="alpine", networks=["lan"])
    router = lab.add("router", image="alpine", networks=["lan", "wan"])
    peer = lab.add("peer", image="alpine", networks=["lan"])
    server = lab.add("server", image="alpine", networks=["wan"])
    lab.start()
    print(router.networks, router.macs)
    client.run("ip link set eth0 up && ip addr add 192.0.2.1/24 dev eth0", check=True)
    peer.run("ip link set eth0 up && ip addr add 192.0.2.2/24 dev eth0", check=True)
    client.run("ping -c 1 192.0.2.2", check=True)
```

`lab.start()` 按添加顺序启动独立的临时串口 VM，登录成功后节点支持 `run`、`put` 和 `get`。`networks` 的顺序决定 QEMU 网卡顺序，`macs` 给出相应的 MAC 地址，guest 接口名请按镜像实际配置确认。省略 `networks` 就没有网卡。不会自动分配 IP 或配置路由。

同一实验中同名网络连接到同一个二层 Hub。每个有网络的实验额外启动一个无 guest 的 QEMU 进程，通过 Unix socketpair 转发，不创建宿主机网桥、不监听网络端口、不接外网。不同实验即使网络同名也互相隔离。要求 QEMU 支持 `socket` 和 `hubport` 网络后端。启动中途失败会回滚已启动的节点，离开上下文时自动停止 VM 和 Hub。

## 用自己的内核启动一次性 VM

`run` 和 `vm()` 可以绕过盘内引导程序，使用宿主机上的 Linux 内核和可选的 initramfs。仍使用原镜像的临时覆盖盘、无网卡配置和 Alpine 串口登录。以下仅示范根文件系统标签确实为 `test` 的情况：

```bash
python3 vmkit.py run alpine --kernel ./bzImage --initrd ./initramfs \
    --append 'root=LABEL=test ro console=ttyS0' -- uname -r
```

```python
with vmkit.vm("alpine", kernel="./bzImage", initrd="./initramfs",
              append="root=LABEL=test ro console=ttyS0") as guest:
    print(guest.run(["uname", "-r"], check=True).stdout)
```

指定 `kernel` 必须同时传入完整的非空 `append`。vmkit 不猜测 `root=`，也不自动补齐 `console=ttyS0`。请按实际镜像选择根设备和挂载选项，确保内核或 initramfs 支持 virtio 磁盘及对应文件系统。`initrd` 和 `append` 不能单独用于盘内引导。文件路径相对当前工作目录解析，启动前检查文件非空且可读，不验证内核与镜像兼容性。

## 多轮串口操作

```bash
python3 vmkit.py up alpine --name dev
python3 vmkit.py cp ./build/app dev:/tmp/app
python3 vmkit.py exec dev -- /tmp/app
python3 vmkit.py reboot dev --timeout 120
python3 vmkit.py down dev
```

`reboot NAME [--dir DIR] [--timeout N]` 仅支持新版 `up` 创建的串口实例。它在原 QEMU 进程内重启 guest，保留原覆盖盘，重新登录并确认 Linux `boot_id` 已变化才报告成功。重启期间不要并发使用该串口。发出重启请求后，实例在验证成功前标记为 `starting`。超时（默认 120 秒）返回 124，无法验证时返回 125，保留实例供 `down` 清理。`run` 和普通 `QemuVM` 的默认重启行为不变。

`up` 用独立 qcow2 覆盖盘启动无网卡的 Alpine 串口实例，等登录就绪后返回。`exec`、`cp` 结束不关机，`down` 停机并清理覆盖盘、串口和实例状态，可重复执行。每次启动的 QEMU 和串口启动日志保留在输出提示的独立目录。启动失败会尝试回滚。

```bash
python3 vmkit.py ps --json
python3 vmkit.py inspect dev --json
python3 vmkit.py logs dev --tail 50
python3 vmkit.py logs dev --qemu
python3 vmkit.py wait dev --for running --timeout 60
python3 vmkit.py gc --json
```

`gc [--dir DIR] [--json]` 默认只预览，确认后显式加 `--apply` 才执行。只清理已完成启动、进程确认退出、文件归属一致的 `up` 实例。执行前在目录锁内重新核对状态和资源，删除临时盘、串口及实例记录，保留日志。不发送信号，不扫描无状态资源或 VMGroup。启动中、运行中、状态损坏、归属不明或目录忙时跳过。JSON 返回数组，每项包含 `name`、`action`（`would_remove`、`removed`、`skipped` 或 `failed`）和 `reason`。跳过不算错误，执行清理失败返回 125。

`wait NAME [--dir DIR] [--for running|stopped] [--timeout N]` 默认等 `running`，限时 120 秒。它检查实例记录和进程身份，不占用串口，不探测 guest 当前响应。`stopped` 表示已确认记录的进程退出，或实例记录和磁盘、串口均已消失。等待期间若已观察到实例被同名新实例替换，或无法确认归属，返回 125。达到目标返回 0，超时返回 124。

`inspect NAME [--dir DIR] [--json]` 只读查询单个实例。JSON 返回 `name`、`image`、`status`、`pid`、`socket`、`disk` 和 `logs`（`serial`、`qemu`）。已不存在的资源路径显示为 `null`。状态记录缺失、损坏或无法确认归属时返回 125，错误写入 stderr，不输出原始状态或进程命令行。

`ps` 只列当前实例目录下 `up` 的状态记录。`--json` 返回数组。`running` 表示已完成登录且进程和磁盘、串口身份匹配，不保证 guest 当前仍响应。`starting` 表示启动尚未完成，`stopped` 表示记录的进程已退出或没有 PID，`unknown` 表示状态损坏或无法确认归属。`logs` 默认读取串口启动日志，`--qemu` 改读 QEMU 日志，`--tail N` 只显示末尾 N 行。`down` 删除状态后请按启动时提示的目录直接查看保留的日志。

这些命令默认使用 `logs`，可用 `--dir DIR` 指定同一个可信、仅本用户可写的目录。不要修改、移动 `NAME.vmkit.json` 或覆盖盘，不要在运行中重建 base。`up` 和 `down` 使用目录互斥锁，并发冲突时请稍后重试。`down` 依赖 Linux pidfd 和可读的 `/proc/<pid>/cmdline`，不能确认归属时会报错而非按名称清理。`down` 不用于 `launch` 创建的 VMGroup。

## 如何复用(他处使用)
vmkit 是单文件库,三种方式任选:
- **拷贝** `vmkit.py` 到你的项目,`import vmkit` 即可;
- 把本目录加入 `PYTHONPATH`(或 `sys.path.insert`),再 `import vmkit`;
- 或作为 **git submodule** 引入(见各项目自身说明)。

## 配置(.env)
机器/敏感配置(如 ISO 路径)经 `.env` 提供,**不入库**:
1. `cp .example.env .env`,填入本机实际值;
2. vmkit **导入时自动**从 CWD 向上查找 `.env` 并加载(`os.environ.setdefault`,不覆盖已 export 的变量)。

可配置项(见 `.example.env`):
- `VMKIT_ISO` -- Alpine virt ISO 路径(`build_base` **必填**)。
- `VMKIT_APK_REPOS` -- apk 源 URL 列表(逗号或空白分隔);缺省 USTC v3.24 main+community。
  换镜像/版本改这里(URL 含版本号,换版本改版本号)。常用镜像(官方/USTC/阿里/清华)见 `.example.env` 注释。

也可直接 `export` 这些变量;`.env` 仅在变量未设置时补值。

## 底层能力
- **构建 base 镜像**(`build_base`):**可插拔发行版构建器**(`register_builder(distro, fn)` 注册;
  `build_base(distro="alpine", **kw)` 分发,缺省 alpine=旧行为)。
  - `build_alpine`(注册名 `alpine`,引用实现):live ISO -> `setup-disk -m sys` -> `apk add --root` 装包 ->
    烘焙 ttyS0 autologin + tun + 任意文件。raw 盘。
  - `build_fedora_cloud`(注册名 `fedora-cloud`):下载 Fedora cloud qcow2 + cloud-init seed + SSH provision 后关机。
- **QEMU VM**(`QemuVM`,已泛化,全部可选参数缺省=旧行为):
  - 盘:`[path,...]`(raw)或 `[{"path","format","if","index",...}]` 混合;**qcow2 覆盖盘**由 QEMU 自动读 backing。
  - 机器:`machine="q35"` 等;`-enable-kvm/-cpu/-display/-no-reboot/-boot` 可配。
  - 串口:`serial="file:/x.log"`/`"none"` 或缺省 unix socket(`serial_sock`)。
  - 网络:`nics[].hostfwd` 追加进 user netdev(**hostfwd 进 SSH**);仍支持 `socket,mcast` 虚拟总线。
  - 生命周期:`daemonize=True, pidfile=...`(经 `-daemonize -pidfile`,kill/status 读 pidfile)。
  - `QemuVM.from_spec(name, dict)` 从 dict 构造。
- **通用辅助**:`create_overlay()`(qcow2 写时复制覆盖盘)、`port_free()`(hostfwd 端口预检)、
  `QemuVM` 上下文管理器与 `wait_exit()`、`SshConsole.reboot_and_wait()`(重启→等掉线→回连→校验)、
  `provision_cloud_vm()`(起 cloud 镜像 VM + SSH provision + 关机清理)。
- **日志过滤**:内置 `logfilter()` 函数与 `vmkit.py logfilter` 子命令,合并 `\r` 进度条重绘、按等级过滤、给结果标记着色。
- **起 N 个 VM**(`VMGroup`):从 base 稀疏克隆,挂虚拟 L2 总线/显式 MAC。仍可用。
- **编排**(两种并存):
  - 串口 `Console`/`login_alpine`/`run_cmd`:unix-socket,expect/send,marker 取 rc,去回显。OS 无关。
  - **SSH `SshConsole`**:`connect/run/scp_send/scp_recv`(hostfwd 进 guest sshd);`strict_host_checking`
    默认 True,仅对一次性测试 VM 显式关。
- **生命周期**:`VMGroup.launch/stop`;`QemuVM` 单 VM 亦可。

## 底层 API 片段（按需选用）
```python
import vmkit
# 构建 base(Alpine;iso 取自 $VMKIT_ISO/.env 或传 iso=)
vmkit.build_base(out_raw="disks/base.raw", packages=["frr","dnsmasq"],
                 bake_files=[("/path/to/bin","/usr/local/bin/bin")])
# 或 Fedora cloud(演示可插拔构建器)
vmkit.build_base(distro="fedora-cloud", out_qcow2="disks/base.qcow2", release=44)
# 注册自定义发行版构建器
def my_builder(*, out_img, **kwargs): ...
vmkit.register_builder("myos", my_builder)
# 起一组 VM
g = vmkit.VMGroup("disks/base.raw", "disks", "logs")
g.launch({"vm1": {"mem":256,"smp":1,"nics":[("socket,id=lan,mcast=230.0.0.1:1234","52:54:00:00:00:01")]}})
# 串口跑命令
con = vmkit.Console("logs/vm1.sock"); con.connect(); vmkit.login_alpine(con)
out, rc = vmkit.run_cmd(con, "uname -a")   # out 已去命令回显
g.stop()
# 泛化 QemuVM:qcow2 覆盖盘 + hostfwd + q35 + daemonize/pidfile
vm = vmkit.QemuVM("v", disks=[{"path":"/tmp/ovl.qcow2","format":"qcow2"}],
                  nics=[{"netdev":"user,id=n0","hostfwd":"hostfwd=tcp:127.0.0.1:2222-:22"}],
                  machine="q35", daemonize=True, pidfile="/tmp/v.pid",
                  serial="file:/tmp/v.serial")
vm.start(); vm.is_alive(); vm.kill()
# 上下文管理器:退出自动 kill
with vmkit.QemuVM("v2", disks=[...]) as vm2:
    vm2.start(); ...
# 通用辅助
vmkit.create_overlay("disks/base.qcow2", "disks/ovl.qcow2")
vmkit.port_free("127.0.0.1", 2222)          # True=可绑定
out, rc = vmkit.provision_cloud_vm(out_qcow2="disks/base.qcow2", host_port=2222,
                                   ssh_user="zfsbuild", seed_iso="seed.iso",
                                   provision_script="provision.sh")
# SSH 编排(hostfwd 进 guest sshd;strict_host_checking 默认 True)
s = vmkit.SshConsole("127.0.0.1", port=2222, user="zfsbuild",
                     keyfile="/k", strict_host_checking=False)
s.connect(); out, rc = s.run("uname -r"); s.scp_send("/a", "/tmp/a")
s.reboot_and_wait(verify="uname -r")
```

## 底层 CLI 和兼容接口
```bash
python3 vmkit.py exec <sock> '<cmd>'     # 串口(旧接口,向后兼容)
python3 vmkit.py exec --ssh [--port] [--user] [--key] [--insecure] <host> '<cmd>'
python3 vmkit.py qemu start <name> <spec.json>   # 起 VM(spec 字段同 QemuVM)
python3 vmkit.py qemu stop <name> [--pidfile]
python3 vmkit.py qemu status <name> [--pidfile]  # exit 0=running 1=stopped
python3 vmkit.py launch <group.json>     # 起一组 VM
python3 vmkit.py stop <group.json>
python3 vmkit.py build <distro> <spec.json>      # 分发 build_base
python3 vmkit.py provision-cloud <spec.json>     # 起 cloud 镜像 VM 跑 provisioning
python3 vmkit.py logfilter <brief|normal|verbose> < log   # 终端日志分级过滤
python3 vmkit.py status [--dir DIR]      # 扫 *.pid 列运行中 VM
```

按名称执行 `exec NAME [--dir DIR] [--timeout N] -- COMMAND [ARG ...]` 与 `cp` 连接同一个 Alpine 串口，默认 `logs/NAME.sock`，不创建或停止 VM。命令默认限时 30 秒，超时只停止等待，不保证 guest 中的命令已停止。`--` 后按 argv 传递，stdout 只包含命令的串口输出，退出码跟随 guest，等待超时返回 124，基础设施错误返回 125。

```bash
python3 vmkit.py exec vm1 -- uname -r
python3 vmkit.py exec vm1 --dir runs/test1/logs --timeout 60 -- sh -c 'ip link && ip route'
```

旧的 socket 路径和 SSH 形式默认打印命令输出和 `[rc=N]`，收到命令结果后退出码为 `0`。CI 请使用 `--check`，输出格式不变，但退出码跟随串口命令或 SSH 客户端。`--check` 也会透传 SSH 连接失败的退出码。

```bash
python3 vmkit.py exec --check logs/vm1.sock 'test -e /dev/net/tun'
python3 vmkit.py exec --ssh --check --port 2222 --user tester 127.0.0.1 'uname -r'
```

### VMGroup 运行目录与清理

`launch` 和 `stop` 使用同一份 `group.json`，从同一工作目录执行。例如：

```json
{
  "base_raw": "disks/base.raw",
  "disks_dir": "runs/test1/disks",
  "logs_dir": "runs/test1/logs",
  "vms": {"vm1": {"nics": []}}
}
```

每组使用独立、可信且仅本用户可写的运行目录。已有同名磁盘、串口或组状态时拒绝启动，不自动覆盖。`launch` 等待每台 VM 建立串口，不代表系统已登录。部分启动失败时回滚已创建的资源。`stop` 可重复执行，保留 QEMU 日志。

`logs_dir/vms.pid` 仍为每行 `name pid`，另有 `vms.json` 记录进程 UUID 和文件身份。跨进程清理需要 Linux pidfd 支持和可读的 `/proc/<pid>/cmdline`。身份不符、无法停止或无法清理时会报错并保留状态，排查后用原配置重试 `stop`。请勿编辑或移动运行目录。旧版运行组只有 `vms.pid`，请在升级前用原版本停止并核查残留文件，不能只凭 PID 判定进程归属。

## 默认值(可覆盖)
- **ISO**:`$VMKIT_ISO`(.env 或 export)或 `build_base(iso=...)`,**必填**(无默认机器路径)。
- apk 源:`$VMKIT_APK_REPOS` 覆盖;缺省 USTC v3.24 main+community。换版本改 URL 版本号,常用镜像见 `.example.env`。
- 网络:`socket,mcast` 虚拟总线(L2 hub,转发所有帧含多播);构建期用 slirp(静态 `10.0.2.15`,host=`10.0.2.2`)。

## 通用踩坑(已内置处理,供他场景参考)
- **`setup-disk -m sys` 的 lbu overlay 不带 `/etc/apk/world` 额外包** -> 包改 `apk add --root /mnt` 后装;
  非 /etc 文件(如二进制)同理由 `bake_files` post-copy(lbu 只备份 /etc)。
- busybox `pkill -x <name>` 常失效(用 `kill -9 $(pidof <name>)`);busybox getty 无 `-a` 自动登录
  (用 `getty -n -l /etc/autologin.sh` + `exec /bin/login -f root`);`udhcpc` 前台挂起(构建期静态配 slirp)。
- **串口驱动**:`re.search(bytearray)` 的 group 别名到原 buffer,`del` 后失效变空 -> 须在 `bytes(buf)` 副本上 search。
- **OSPFv3 等需唯一链路本地**:多 VM 默认 MAC 碰撞 -> fe80:: DAD 失败 -> 给每 NIC 显式 MAC。
  且 QEMU 拒绝单字符十六进制段(`52:54:00:00:00:a` 非法),必须两位(`52:54:00:00:00:0a`)。
- **非 Alpine 发行版**:`login_alpine` 是 Alpine 登录流程;其他发行版需自行实现等价的 `login_*`。
  串口驱动(`Console`/`run_cmd`)本身 OS 无关。

## CI 取消与实机回归

取消任务时向 `run` 进程发送 SIGTERM 或 SIGINT，并预留清理时间。CLI 在下一个检查点取消，正常清理后分别返回 143 或 130，JSON 的 `error.code` 为 `cancelled`。SIGKILL 无法触发清理。Python 上下文不接管调用方的信号处理。

实机测试默认跳过。准备好 `alpine` 串口镜像后，在项目根目录运行：

```bash
VMKIT_TEST_IMAGE=alpine python3 tests/test_kvm.py -v
# 同时测试只读共享时，需要 virtiofsd
VMKIT_TEST_IMAGE=alpine VMKIT_TEST_VIRTIOFS=1 python3 tests/test_kvm.py -v
```

测试并发文件往返、非零退出、超时及取消，检查临时资源与日志，并比较测试前后的 base SHA-256。测试期间不要重建镜像。

## 开发:pre-commit 钩子
自包含、零外部依赖(bash + python3 标准库),随仓库版本管理(`hooks/`):
- 检测项:空白错误 / Python 语法(`ast.parse`,不落 `__pycache__`)/ 密钥 / 冲突标记 / 文件尾换行,仅扫暂存新增行。
- 启用:`bash hooks/install.sh`(`core.hooksPath=hooks`,幂等);跳过:`git commit --no-verify`。
- merge/rebase 进行中自动跳过(冲突标记为合法内容)。
