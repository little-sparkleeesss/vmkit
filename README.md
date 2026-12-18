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
| 复制文件或目录 | `cp ./app dev:/tmp/app` 或 `cp dev:/tmp/result ./result` |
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

`build_alpine` 会自动加入 `qemu-guest-agent` 包（调用方已列出则不重复），并在目标系统启用其 OpenRC 服务。示例中的 `packages` 无需再手动写它。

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

文件或目录传输统一用 `cp 源 目标`。只有一端写成 `名称:/绝对路径`，在前表示取回，在后表示上传；支持文件、目录和符号链接。一次性 `run` 的名称就是镜像名，`--cp` 可重复，先上传，再执行命令，最后取回。含冒号的本地文件名请加 `./` 前缀。

两端都使用精确路径：上传时归档顶层名映射为目标 basename，必要时 `mkdir -p` 创建 guest 父目录；下载时解包到本地目标路径，覆盖已有目标（目录按 tar 语义合并）。本地路径末尾的 `/` 会被忽略；guest 路径须为绝对路径且不能以 `/` 结尾。

对已经启动并进入 Alpine shell 的 VM，直接用实例名，不会新建或停止 VM。默认连接 `logs/<名称>.sock`，其他串口目录用 `--dir` 指定。同一串口一次只连接一个客户端。

```bash
python3 vmkit.py cp ./input vm1:/tmp/input
python3 vmkit.py cp vm1:/tmp/result ./result
python3 vmkit.py cp --dir runs/test1/logs vm1:/tmp/report ./report
```

`cp`、`run --cp`、`Guest.put/get` 和 Lab 节点统一通过 Virtio Serial 数据传输端口发送 tar 流。数据面始终走 `vmkit.transfer`，不依赖网络、SCP、共享目录或临时数据盘。旧的 `--upload-mode` 已移除。旧版运行中的实例没有数据端口，使用 `cp` 前请先保存需要的修改再重建实例。裸 `QemuVM` 和 `VMGroup` 不自动添加传输通道。

控制面优先使用 Guest 内的 `qemu-guest-agent`：vmkit 通过同一 virtio-serial 总线的 `org.qemu.guest_agent.0` 端口执行短控制脚本，脚本再在 `vmkit.transfer` 端口完成 ready 握手和 tar 流传输。Agent 模式下 `ttyS0` 完全不参与传输，因此可以在复制文件的同时用 `exec` 操作同一实例。Agent 模式要求 Guest 加载 `virtio_console` 并安装、启用并运行 `qemu-guest-agent`。Alpine 构建器会自动安装并启用 `qemu-guest-agent` 服务，并把 `virtio_console` 与 `tun` 写入 `/etc/modules`；自定义构建器也应做同样处理。`qemu-guest-agent` 对基本复制是可选的，但要在 `exec` 同时传输文件则是必需的。

没有安装、未运行或不支持 `guest-exec` 的自定义/旧镜像仍可复制：探测失败后回退到原有的串口控制路径（`ttyS0` 只发控制标记，tar 仍走 `vmkit.transfer`）。回退模式下串口独占：`cp` 会排队等待（默认超时 900 秒，超时返回 124），期间 `exec`/`reboot` 会立即失败返回 125，并报告占用者（pid/操作）及安装启用 `qemu-guest-agent` 的提示，不会卡在串口提示符等待。实例元数据没有 `qga` 字段或 agent 探测失败时也会自动回退；没有数据端口的旧实例同样需要重建。

Guest 侧需要 `CONFIG_VIRTIO_CONSOLE`，能在 `/sys/class/virtio-ports` 找到 `vmkit.transfer`，并提供 `tar`（Alpine busybox tar 即可）、`timeout`、`mkdir`、`sh` 和 `base64` 等常用工具。缺少驱动时仍能执行命令，但复制会明确失败，不自动切换协议。请勿并发操作同一串口控制台；agent 模式的并发传输由主机侧锁串行化。中断后请确认控制台可用，再从头重试。

主机侧按实例使用文件锁保护串口控制台（`<name>.sock.lock`）和单客户端 `qemu-guest-agent` 通道（实例日志目录的 `qga.lock`）：同类 `cp` 排队执行，agent 传输与 `exec` 互不阻塞。等待时默认只在 stderr 是 TTY 且等待超过短暂延迟后用单行 `\r` 刷新提示，取得锁或失败后清除，不会向 stdout 写进度。`VMKIT_PROGRESS=auto|always|never` 可控制：`auto`（默认）仅 TTY 延迟后显示，`always` 连非 TTY 也向 stderr 输出单行提示，`never` 静默。进度写入失败（如 broken pipe）不会影响操作。

上传和下载不设大小上限，也不做校验和或原子发布；失败时目标可能留下部分文件。归档承载文件、目录、符号链接（及硬链接）、权限、uid/gid 和 mtime；Host 解包使用安全过滤并限制特殊权限位。上传由 Guest 的 `tar` 解包到目标父目录（必要时创建，覆盖/合并已有目标）。下载先解包到目标父目录旁的安全临时目录再替换或合并到本地目标：拒绝绝对路径、`..`、越界的符号链接/硬链接目标以及不支持的成员类型；要求本地父目录存在且路径上无符号链接，拒绝覆盖已有符号链接目标，合并已有目录时不跟随其中的符号链接。已有普通文件和目录会被覆盖或合并。拷贝期间修改源文件属于未定义行为。仍请只在可信测试镜像中使用，不要把它当作恶意 Guest 隔离机制。

每个文件默认限时 900 秒。`run` 在命令完成后即使返回非零也依次收集，命令超时或断线时不收集。首个收集失败时停止并返回 125（超时 124），已取得的文件不回滚，失败可能留下部分文件。

`--` 后按参数原样传递，管道等 shell 语法请显式使用 `sh -c`。`--timeout` 只限制命令执行，默认 30 秒。stdout 只输出命令的串口文本（合并 guest stdout 和 stderr）。退出码跟随 guest，vmkit 超时返回 124、运行环境错误返回 125，guest 也可能返回相同的值。失败时 stderr 提示阶段和保留的日志目录。成功后删除临时目录，无法确认 QEMU 退出时保留覆盖盘。串口日志可能含命令和输出，请按敏感数据处理。

`run` 在命令和收集完成后、`up` 在实例就绪后提交结果。提交前收到 SIGINT 或 SIGTERM 会取消操作并尝试清理，提交后收到的信号不会再把结果改为取消。清理失败或提交前检查发现 QEMU、共享进程异常退出，仍按运行环境错误处理并保留日志。

`python3 vmkit.py run alpine --json -- uname -r` 在参数解析成功后只向 stdout 输出一个 JSON 对象，进程退出码与文本模式相同。`ok` 表示命令和运行流程都成功。`phase` 为 `completed` 表示流程已完成，命令本身仍可能失败。`returncode` 和 `stdout` 是 guest 结果，未取得结果时分别为 `null` 和空字符串。`error` 为 `null` 时，即使返回码是 124 或 125 也来自 guest。vmkit 失败时 `error.code` 为 `timeout`、`cancelled` 或 `infrastructure`，`error.message` 和 `phase` 说明原因及阶段。`cleanup` 为 `not_needed`、`completed` 或 `failed`，`logs` 列出保留的日志文件，`collected` 列出已取得的宿主机路径。收集或清理失败不会丢弃此前取得的 guest 结果。

```python
import vmkit

with vmkit.vm("alpine") as guest:
    guest.put("./build/app", "/tmp/app")
    result = guest.run(["uname", "-r"], check=True)
    print(result.stdout, end="")
    guest.run("test -e /dev/net/tun", timeout=10, check=True)
    guest.get("/etc/os-release", "./guest-os-release")
```

`guest.run` 返回 `subprocess.CompletedProcess`，字符串按 shell 脚本执行，列表按 argv 执行。每条命令在独立的 shell 中运行，不继承上条命令的 `cd` 或 `export`。只支持短命令和文本输出，编码后的串口命令行须小于 4096 字节。命令超时后应退出上下文。更长的脚本请先写入 Guest 文件再执行。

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

`reboot NAME [--dir DIR] [--timeout N]` 仅支持新版 `up` 创建的串口实例。它在原 QEMU 进程内重启 guest，保留原覆盖盘，重新登录并确认 Linux `boot_id` 已变化才报告成功。重启会占用实例串口锁（非阻塞）；串口被 `exec` 或串口回退 `cp` 占用时立即返回 125 并提示占用者，而不是等待。发出重启请求后，实例在验证成功前标记为 `starting`。超时（默认 120 秒）返回 124，无法验证时返回 125，保留实例供 `down` 清理。`run` 和普通 `QemuVM` 的默认重启行为不变。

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

`ps` 只列当前实例目录下 `up` 的状态记录。`--json` 返回数组。`running` 表示已完成登录且进程和磁盘、串口身份匹配，不保证 guest 当前仍响应。`starting` 表示启动尚未完成，`stopped` 表示进程已退出或已进入待清理阶段，`unknown` 表示状态损坏或无法确认归属。`logs` 默认读取串口启动日志，`--qemu` 改读 QEMU 日志，`--tail N` 只显示末尾 N 行。`down` 删除状态后请按启动时提示的目录直接查看保留的日志。

这些命令默认使用 `logs`，可用 `--dir DIR` 指定同一个可信、仅本用户可写的目录。新实例的 `--dir` 及其祖先不能是符号链接。旧实例如使用了带符号链接祖先的路径，仍可用创建时的路径执行 `down`。不要修改、移动 `NAME.vmkit.json` 或覆盖盘，不要在运行中重建 base。`up` 和 `down` 使用目录互斥锁，并发冲突时请稍后重试。`down` 依赖 Linux pidfd 和可读的 `/proc/<pid>/cmdline`，不能确认归属时会报错而非按名称清理。`down` 不用于 `launch` 创建的 VMGroup。

`up` 和 `launch` 在发布磁盘、串口前记录文件身份，保存 PID 后才允许子进程执行 QEMU。运行目录需要支持硬链接和 Unix socket。启动中断后，用原参数重试 `down` 或 `stop`。如果只能确认进程已停止，但资源尚未清理，`wait --for stopped` 可以成功，仍需重试 `down`。缺失日志目录不阻止清理，目录被替换或旧记录无法确认归属时则保留现场，不自动接管同名资源。

## 在其他项目中使用

最简单的方式是把 `vmkit.py` 复制到项目根目录。这样既能运行 `python3 vmkit.py`，也能在同目录的测试脚本里 `import vmkit`。如果多个项目需要共用同一份代码，可以把 vmkit 所在目录加入 `PYTHONPATH`，或用 Git 子模块固定版本。

**从哪个目录运行很重要。** `images/` 和 `logs/` 默认相对于当前工作目录，而不是 `vmkit.py` 所在目录。镜像描述里的相对路径则以 `image.json` 所在目录为准。

### 配置 Alpine 构建环境

只运行已有镜像时，无需设置以下变量。需要反复构建时，可以把本机配置写入 `.env`。仓库提供了[配置模板](.example.env)，请勿提交实际的 `.env`。

| 变量 | 用途 | 默认值 |
|---|---|---|
| `VMKIT_ISO` | Alpine virt ISO 路径，也可直接传 `build_base(iso=...)` | 无，构建 Alpine 时必须提供其中一种 |
| `VMKIT_APK_REPOS` | apk 仓库 URL，多个地址用逗号或空白分隔 | USTC 的 Alpine v3.24 `main` 和 `community` |

vmkit 在导入时从当前工作目录向上查找 `.env`，不覆盖已经导出的环境变量。更换 Alpine 版本时，记得检查仓库 URL 中的版本号是否与 ISO 匹配。

## 什么时候需要底层接口？

大多数测试用 `run`、`up` 或 `lab()` 就够了。需要控制虚拟硬件、连接已有 VM，或维护旧脚本时，再选择下面的接口。

| 任务 | Python 接口 | CLI 入口 |
|---|---|---|
| 构建或定制基础镜像 | `build_base()`、`register_builder()` | `build`、`provision-cloud` |
| 指定磁盘、网卡、启动参数或虚拟设备 | `QemuVM`、`create_overlay()` | `qemu start`、`qemu status`、`qemu stop` |
| 连接已有串口或 SSH 服务 | `Console`、`SshConsole` | `exec`、`ssh wait`、`ssh wait-drop` |
| 从同一块 raw 盘克隆多台 VM | `VMGroup` | `launch`、`stop` |
| 过滤串口日志和进度输出 | `logfilter()` | `logfilter brief`、`logfilter normal`、`logfilter verbose` |

### 定制基础镜像

如果每次测试都要安装同一组软件，可以在[构建第一个镜像](#从-iso-构建第一个镜像)时把包名加入 `packages`。要把宿主机上的可执行文件放进镜像，使用 `bake_files`，每一项依次是宿主机源文件和 Guest 目标路径。

```python
import vmkit

vmkit.build_base(
    out_raw="disks/network.raw",
    packages=["iproute2", "dnsmasq"],
    bake_files=[("./build/app", "/usr/local/bin/app")],
)
```

**构建会替换输出磁盘**，请使用未被占用的新路径。Alpine 构建器在 `setup-disk` 完成后向目标系统安装额外软件包、复制文件并配置串口自动登录。构建期间使用 QEMU 用户态网络，与 `run` 默认无网卡的环境不同。

使用 Fedora Cloud 时，`build_base(distro="fedora-cloud", ...)` 下载 qcow2 镜像，通过 cloud-init 和 SSH 配置系统。已有云镜像可以直接用 `provision_cloud_vm()`。`extra_disks` 与 `QemuVM.disks` 使用相同的字典格式，每项必须包含 `path` 和 `format`，可选 `if`、`index`、`extra`，例如 `[{"path": "disks/data.qcow2", "format": "qcow2"}]`。制作 NoCloud 引导盘需要 `mkisofs` 或 `genisoimage`。这条路径使用 SSH，不适用前面的 Alpine 串口登录流程。

从 CLI 调用时，`build` 的 JSON 文件填写对应构建器的参数，`provision-cloud` 的 JSON 文件填写 `provision_cloud_vm()` 的参数。它们和 `run` 使用的 `image.json` 用途不同。`provision-cloud` 配置错误返回 `2`，超时返回 `124`，运行环境错误返回 `125`。

### 自定义 QEMU 配置

`QemuVM` 直接使用传入的磁盘，不会自动创建覆盖盘。下面的示例从已配置的 `alpine` 镜像创建临时覆盖盘，指定 `q35` 机型，登录后读取内核版本。退出时先关闭串口和 VM，再删除临时目录。

```python
from contextlib import closing
from tempfile import TemporaryDirectory
import vmkit

image = vmkit.load_image("alpine")
with TemporaryDirectory() as work:
    disk = vmkit.create_overlay(
        image["disk"], f"{work}/test.qcow2", backing_format=image["format"]
    )
    sock = f"{work}/serial.sock"
    with vmkit.QemuVM(
        "test",
        disks=[{"path": disk, "format": "qcow2"}],
        serial_sock=sock,
        machine="q35",
        extra=["-nic", "none"],
    ) as machine:
        machine.start()
        with closing(vmkit.Console(sock)) as console:
            console.connect()
            vmkit.login_alpine(console, wake=False)
            result = console.run(["uname", "-r"])
            print(result.stdout, end="")
            raise SystemExit(result.returncode)
```

`QemuVM.from_spec(name, spec)` 接受同样的配置字段。每块磁盘必须指定 `path` 和 `format`，可选 `if`、`index`、`extra`。`serial_sock` 与 `serial` 互斥。要传入额外设备或启动参数，可以使用 `extra`。`mac` 可省略（例如单机 slirp 网卡）；显式写出时必须是六段两位十六进制数，例如 `52:54:00:00:00:0a`。手动配置多张网卡或多台 VM 时，请为每张卡分配唯一 MAC 地址。

如果需要分多次调用 CLI 管理同一台 QEMU，请在 `spec.json` 中设置 `"daemonize": true` 和独立的 `pidfile`。以下示例假定配置中的 PID 文件为 `logs/test.pid`：

```bash
python3 vmkit.py qemu start test spec.json
python3 vmkit.py qemu status test --pidfile logs/test.pid
python3 vmkit.py qemu stop test --pidfile logs/test.pid
```

`qemu status` 返回 `0` 表示进程在运行，返回 `1` 表示已停止。`status --dir logs` 按 PID 文件列出进程；查看 `up` 创建的实例请用 `ps`。

### 连接已有 VM

使用 `up` 创建的实例，建议按名称执行命令。`--` 后的参数会原样传给 Guest，退出码跟随命令。`--timeout` 默认 30 秒，超时返回 `124`，只停止等待，不保证 Guest 中的命令已经停止。

```bash
python3 vmkit.py exec dev -- uname -r
python3 vmkit.py exec dev --dir runs/test1/logs --timeout 60 -- sh -c 'ip link && ip route'
```

只有串口路径或 SSH 地址时，使用下面的形式。SSH 示例假定 Guest 的 22 端口已转发到宿主机的 `127.0.0.1:2222`，并已配置登录身份和主机密钥。

```bash
python3 vmkit.py exec --socket logs/vm1.sock -- test -e /dev/net/tun
python3 vmkit.py ssh wait --port 2222 --user tester --timeout 60
python3 vmkit.py exec --ssh --port 2222 --user tester 127.0.0.1 -- uname -r
```

三种目标都必须用 `--` 分隔命令和选项。需要 shell 语法时使用 `-- sh -c '...'`，普通命令直接分参数写。`run` 和 `exec` 只接受完整选项名。实例名和 `--dir` 仍要求可信的非符号链接目录；`exec --socket PATH` 直接连接指定路径，不套用实例目录的符号链接限制。以 `-` 开头的相对路径请写成 `./-name`。

`exec` 不追加状态行，退出码跟随命令或 SSH 客户端。参数错误返回 `2`，vmkit 等待超时返回 `124`，串口断线或无法启动 SSH 客户端等环境错误返回 `125`。串口模式以非阻塞方式获取实例串口锁；已被 `cp` 串口回退或 `reboot` 占用时立即返回 `125`，stderr 给出占用者 pid/操作以及 `qemu-guest-agent` 提示，不会等待串口提示符超时。串口模式使用 `Guest.run`，需要 Guest 有 `base64` 和 `sh`，编码后的命令行须小于 4096 字节，更长的脚本请先写入 Guest 文件再执行；输出包含串口上的错误信息。SSH 模式单独转发 stderr，无法解码的字节替换为占位字符。连接或主机密钥校验失败通常返回 `255`，远端命令也可能返回同一个值。

`Console.run()`、`Guest.run()` 和 `SshConsole.run()` 都接受 shell 字符串或参数列表，返回 `subprocess.CompletedProcess`，保留末尾换行。传 `check=True` 时，命令失败抛出 `subprocess.CalledProcessError`。串口的 `stderr` 为 `None`，SSH 单独捕获 `stderr`。

在 Python 中，`Console` 提供 `expect()` 和 `sendline()`，可用于编写其他发行版的登录流程。`SshConsole` 默认校验主机密钥，支持 `connect()`、`run()`、`reboot_and_wait()`，以及已有的 `scp_send()` 和 `scp_recv()`。这些 SSH 接口与 `vmkit.py cp` 的 Virtio Serial 通道相互独立。

### 维护已有的 VMGroup 脚本

新写多机网络测试时，优先使用[临时多机实验室](#临时多机实验室)。如果已有脚本使用 `VMGroup`，可以继续用 `launch` 和 `stop` 管理。`launch` 从 raw 基础盘为每个节点创建稀疏副本，不使用 `up` 的实例状态。

例如，将以下配置保存为 `group.json`，并把 `base_raw` 改成实际的磁盘路径：

```json
{
  "base_raw": "images/alpine/base.raw",
  "disks_dir": "runs/test1/disks",
  "logs_dir": "runs/test1/logs",
  "vms": {"vm1": {"nics": []}}
}
```

在同一工作目录下使用同一份配置启动和停止：

```bash
python3 vmkit.py launch group.json
python3 vmkit.py stop group.json
```

- `nics` 与 `QemuVM` 使用同样的字典列表，例如 `[{"netdev": "user,id=n0", "mac": "52:54:00:00:00:01"}]`。`VMGroup` 要求每张网卡显式填写格式正确且组内唯一的 `mac`；空列表表示不创建网卡。
- 每组使用独立、可信且仅当前用户可写的目录。同名磁盘、串口或组状态已存在时，`launch` 会拒绝启动。
- `launch` 等待串口建立，不保证 Guest 已登录。部分启动失败时会尝试回滚。`stop` 可以重复执行，保留 QEMU 日志。
- `vms.pid` 每行记录 `name pid`，`vms.json` 用于核对进程和文件归属。跨进程清理需要 Linux pidfd 支持和可读的 `/proc/<pid>/cmdline`。无法确认归属时会保留状态，排查后可用原配置重试 `stop`。

如果旧版运行目录只有 `vms.pid`，请在升级前用原版本停止 VM 并核查残留文件。不要手动修改或移动正在使用的运行目录。

## CI 与本地开发

### 取消正在运行的测试

取消任务时，向 `run` 进程发送 SIGTERM 或 SIGINT，并预留清理时间。正常清理后分别返回 `143` 或 `130`，JSON 中的 `error.code` 为 `cancelled`。SIGKILL 无法触发清理。Python 上下文不接管调用方的信号处理。

### 运行实机回归测试

实机测试默认跳过。准备好 `alpine` 串口镜像后，在项目根目录运行：

```bash
VMKIT_TEST_IMAGE=alpine python3 tests/test_kvm.py -v
```

如果宿主机还安装了 `virtiofsd`，可同时测试只读共享：

```bash
VMKIT_TEST_IMAGE=alpine VMKIT_TEST_VIRTIOFS=1 python3 tests/test_kvm.py -v
```

测试覆盖文件/目录/符号链接往返、并发隔离、实例重启、命令超时和取消清理。测试前后会比较基础镜像的 SHA-256，期间不要重建镜像。

### 启用提交前检查

在本仓库开发时，可以选择启用随仓库提供的 Git 钩子。它只需要 Bash 和 Python 标准库。

```bash
bash hooks/install.sh
```

安装脚本将当前仓库的 `core.hooksPath` 设为 `hooks`。提交前会检查空白错误、Python 语法、疑似密钥、冲突标记和文件末尾换行。合并或变基期间会自动跳过。
