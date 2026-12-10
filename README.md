<div align="center">

# MiRouterRestartHelper

**小米 / Redmi Mesh 路由定时重启助手**

给家里的全屋 mesh 路由做定时重启 —— 主路由、子路由全覆盖，带图形设置面板。<br>
不刷机、不开 SSH、不改路由器任何配置，卸载就是删几个文件。

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.9%2B-blue.svg)](https://www.python.org/)
[![Platform](https://img.shields.io/badge/platform-Linux%20%2F%20systemd-lightgrey.svg)](#快速开始)
[![](https://img.shields.io/badge/version-1.1.2-4D6BFE?style=flat-square)](CHANGELOG.md)
[![](https://img.shields.io/badge/powered_by-dsh-4D6BFE?style=flat-square&logo=deepseek&logoColor=white)](https://github.com/deepseek-ai/deepseek-harness)

[功能](#功能特性) · [截图](#界面截图) · [快速开始](#快速开始) · [Docker 部署](#docker-部署详解) · [构建与打包](#构建与打包) · [原理](#工作原理) · [FAQ](#常见问题)

</div>

---

## 这个项目是干什么的

小米路由器的官方 App 里有「定时重启」，但**它只能重启主路由**。如果你家是 mesh 全屋组网，
那几台子路由是管不到的 —— 它们常年不重启，内存越吃越多，偶尔就会出现某个房间网速变慢、
设备连不上、要手动去拔电源。

这个项目补上这块：

- 每天定时把**全部**路由（主路由 + 所有子路由）重启一遍
- 顺序自动排对 —— **先重启叶子节点，最后重启主路由**，不会因为先断了上游而把指令发丢
- 带一个**图形设置面板**，改设备、改时间、看在线状态、点按钮执行，全程不用碰命令行
- 重启结果推到**飞牛 NAS 通知**（也支持通用 Webhook），断了网也能发

技术路线是**调用路由器自带的 Web 管理接口**（LuCI），不刷机、不开 SSH、不改任何配置，
所以既不会变砖，也不影响保修。

> **部署推荐用 Docker** —— 一条 `docker compose up -d` 就完事，容器自带调度器，
> 不需要在宿主机装 Python、不需要配 systemd。详见 [快速开始](#快速开始)。

> 如果你只有一台路由器，官方 App 就够了，不需要这个项目。
> 这个项目是为「mesh 子路由没人管」这个具体痛点写的。

## 界面截图

### 主面板 —— 设备列表、在线状态、登录算法一目了然

![主面板](docs/images/03-dashboard.png)

每台设备都显示型号、固件版本、登录算法（新老固件算法不同，工具会自动识别）、
以及网关标记。列表顺序就是重启顺序，可以上下拖动调整。

### 一键扫描网段 —— 自动发现设备 + 自动识别上下级

![扫描网段](docs/images/04-discover.png)

不用手抄 IP。扫一遍整个网段（`/24` 约 5 秒）就能找全所有小米/Redmi 路由，
并且登录路由器读出真实的 mesh 拓扑，标出每台设备的**上级**和**层级**。
点「⇅ 按拓扑排序」就能把重启顺序自动排对。

### 执行输出 —— 逐台计时，失败可见

![执行输出](docs/images/05-run.png)

每台设备的登录结果、重启指令是否送达、掉线时刻、回线耗时，全部实时可见。
跑完会汇总成一条通知推送出去。

### 首次设置 —— 强制创建管理员账号

![首次设置](docs/images/01-setup.png)

面板必须登录才能用。首次访问需要输入终端里打印的**一次性设置码**才能完成注册，
防止局域网里有人抢先注册。密码用 PBKDF2-HMAC-SHA256（20 万次迭代）存储。

![登录](docs/images/02-login.png)

## 功能特性

| | |
|---|---|
| 🔁 **真·多节点重启** | 每个节点直连自己的 IP 登录，独立重启、独立计时回线 |
| 🌳 **自动识别 mesh 上下级** | 从路由器读真实拓扑，自动排出「深的先重启、网关最后」 |
| 🔍 **一键扫描网段** | 并发探测整个 `/24`，自动发现所有小米/Redmi 路由，标出未配置的 |
| 🧠 **自动识别登录算法** | 同一网络里 SHA1（老固件）和 SHA256（新固件）混用也能跑 |
| 🖥 **图形设置面板** | 纯 HTML/CSS/JS，无 npm、无构建步骤，clone 下来直接跑 |
| 🔔 **通知可插拔** | 飞牛 NAS 系统通知（本地 socket，断网可用）/ 通用 Webhook / 关闭 |
| 📋 **可审计** | 两个依赖（`requests` + `PyYAML`），约 1900 行 Python + 860 行前端，无框架 |
| 🐳 **Docker 部署（推荐）** | 一条 `docker compose up -d` 搞定，内置调度器，容器里不需要 systemd |
| 🪶 **零侵入** | 不刷机、不改路由器配置，卸载零残留 |

## 支持的设备

已在下列设备实机验证：

| 型号 | 硬件代号 | 登录算法 |
|---|---|---|
| 小米路由器 BE6500 Pro | RD08 | SHA256 |
| 小米路由器 BE5000 | RD18 | SHA256 |
| 小米全屋路由 BE3600 Pro | RN01 | SHA256 |
| Redmi 路由器 AX6S | RB03 | SHA1 |

理论上所有带 LuCI Web 管理页（`http://<路由器IP>/cgi-bin/luci/web/home` 能打开）的
小米/Redmi 路由都适用。

**欢迎提交你实测过的型号** —— 跑一次 `python3 mi_router_restart.py --probe`，
它会直接打印出型号、固件版本和登录算法，把输出贴到 issue 里即可。

## 快速开始

> ### 🐳 推荐用 Docker 部署
>
> 一条命令搞定，不用在宿主机装 Python、不用配 systemd、升级就是换镜像。
> 容器里自带调度器，不依赖任何系统服务。

### 方式一：Docker（推荐）

#### 环境要求

- 任何能跑 Docker 的 Linux（NAS / 软路由 / 小主机 / 树莓派都行）
- 能访问路由器的局域网

#### 部署

```bash
git clone https://github.com/MemoryPX12138/MiRouterRestartHelper.git
cd MiRouterRestartHelper

cp config.example.yml config.yml
printf '%s' '你的路由器管理密码' > .router-password
chmod 600 .router-password

# 先改 config.yml 填上你的设备（也可以起来之后在面板里点「扫描网段」自动发现）
cd docker
PUID=$(id -u) PGID=$(id -g) docker compose up -d

docker compose logs -f      # 看启动日志，里面有一次性的设置码
```

浏览器打开 `http://<这台机器的IP>:17865`，用设置码创建管理员账号。

> ⚠️ 三个必须知道的点（必须用 host 网络、定时靠内置调度器、不能和宿主机 systemd 定时器同时开）
> 见 [Docker 部署详解](#docker-部署详解)。

#### 日常操作

```bash
cd docker
docker compose logs -f        # 跟进日志
docker compose restart        # 重启面板
docker compose down           # 停止
```

#### 升级到新版本

```bash
cd docker
docker compose down
docker compose up -d --build  # 会按 Dockerfile 重新构建
```

> 升级前建议先看一眼 [CHANGELOG.md](CHANGELOG.md)，里面写了每个版本的变更和兼容性说明。
> 如果新版要求改配置，那里会明确写出来。



### 方式二：直接跑源码（没有 Docker 的环境）

#### 环境要求

- Linux（面板的 systemd 定时器需要 systemd；纯跑命令不要求）
- Python 3.9+
- 能访问路由器的局域网

#### 安装

```bash
git clone https://github.com/MemoryPX12138/MiRouterRestartHelper.git
cd MiRouterRestartHelper

pip3 install -r requirements.txt

cp config.example.yml config.yml
printf '%s' '你的路由器管理密码' > .router-password
chmod 600 .router-password
```

也可以用一键脚本（会检查 Python 版本、装依赖、初始化配置）：

```bash
bash install.sh                  # 不装定时器
bash install.sh --timer          # 额外安装 systemd 定时器
bash install.sh --panel-service  # 额外把面板装成开机自启服务
```

#### 打开面板

```bash
python3 panel.py
```

浏览器打开 `http://127.0.0.1:17865`，按提示创建管理员账号（终端会打印一次性设置码）。

从局域网访问的话，把 `config.yml` 里的 `panel.host` 改成 `0.0.0.0`：

```yaml
panel:
  host: 0.0.0.0     # 0.0.0.0 = 局域网可访问；127.0.0.1 = 仅本机
  port: 17865
```

#### 装定时器（systemd）

```bash
python3 mi_router_restart.py --install-timer
```

装之前请先在面板里跑通「预检 → 试登录 → 单台重启」，确认无误再装。
细节见 [定时器](#定时器)。

### 建议的上手顺序

不管用哪种部署方式，面板里都从上往下点一遍，每步都可以停：

1. **🔍 扫描网段** —— 确认设备都找全了，点「⇅ 按拓扑排序」排好顺序，保存
2. **① 预检设备** —— 只读，确认型号和登录算法都对
3. **② 试登录** —— 验证密码正确，不发重启指令
4. **单台重启** —— 用设备行里的「重启」按钮，先拿最不重要的那台试水
5. **⏱ 安装定时器** —— 确认无误后再装（Docker 部署自带内置调度，不需要这步）

### 命令行

```bash
python3 mi_router_restart.py --discover        # 扫描网段 + 读拓扑，给出重启顺序
python3 mi_router_restart.py --topology        # 只看 mesh 上下级关系和推荐顺序
python3 mi_router_restart.py --probe           # 只读预检，不需要密码
python3 mi_router_restart.py --dry-run         # 试登录，不重启
python3 mi_router_restart.py --only 192.168.1.20   # 只重启指定设备
python3 mi_router_restart.py --install-timer   # 安装 systemd 定时器
python3 mi_router_restart.py --status          # 看配置和定时器状态
python3 mi_router_restart.py --version         # 看版本
python3 mi_router_restart.py                   # 立刻全量执行一次
```

> Docker 部署下这些命令同样可用，在容器里执行：
> `docker compose exec mi-router-restart-helper python3 mi_router_restart.py --probe`

## Docker 部署详解

部署步骤见 [快速开始 · 方式一](#方式一docker推荐)。这里只讲那些「踩过才知道」的细节。

### 不用 compose 的话

```bash
docker build -t mi-router-restart-helper:1.1.2 .

docker run -d --name mi-router-restart-helper \
  --restart unless-stopped \
  --network host \
  -e TZ=Asia/Shanghai \
  --user "$(id -u):$(id -g)" \
  -v "$PWD/config.yml:/app/config.yml" \
  -v "$PWD/.router-password:/app/.router-password" \
  -v "$PWD/logs:/app/logs" \
  -v "$PWD/data:/app/data" \
  mi-router-restart-helper:1.1.2
```

### 部署后的样子

![Docker 部署后的面板](docs/images/06-docker.png)

注意顶栏的绿色徽标 **「内置调度 · 下次 06:00:00」** —— 容器里没有 systemd，
面板会自动切换成内置调度器，并显示下一次执行时间。用 systemd 部署时这里显示的是
「定时器 · 下次 …」，两者不会同时出现。

### 三个必须知道的点

**1. 必须用 `--network host`**

网段扫描（`--discover`）靠容器所在网卡推断 `/24`。桥接模式下容器拿到的是 `172.x` 的
docker 内网地址，会去扫一个根本不存在的网段，一台设备都扫不到。
host 模式让容器直接用宿主网卡，扫得对网段，面板端口也直接开在宿主上。

**2. 定时靠内置调度器，不是 systemd**

容器里没有 systemd，装不了 timer。所以 `panel.py` 加了 `--schedule` 参数：
进程内起一个线程，到点就调 `start_job("reboot")` —— 走的是和面板按钮**完全相同**的路径
（同一把锁、同样的日志、同样的通知）。Dockerfile 的 `CMD` 已经带上了。

> 默认**错过不补跑**：容器在 06:30 启动不会立刻重启一次（正好 06:00 启动则正常触发）。
> 想补跑的话把 `config.yml` 的 `panel.catch_up` 设成 `true`。

**3. 和宿主机 systemd 定时器只能留一个**

两边都开就是一天重启两次。切到 Docker 后请把宿主机的关掉：

```bash
sudo systemctl disable --now mi-router-restart.timer
```

### PUID / PGID

容器以非 root 用户运行，需要和你宿主机的用户 uid/gid 对齐，否则写不进 `logs/` 和 `data/`。
compose 里用 `PUID=$(id -u) PGID=$(id -g)` 传进去即可。

如果面板报「读不到密码文件」或日志写不进去，先查这个。

### 挂载与权限

`config.yml` 和 `.router-password` 是**可写**挂载 —— 面板里的「保存设置」「保存路由器密码」
会直接写这两个文件，挂成只读的话这两个按钮会报 `Read-only file system`。

改配置有两条路，都行：

- 面板里改（推荐，改完立即生效）
- 直接编辑宿主机上的 `config.yml`，然后 `docker compose restart`

`data/` 里存面板账号（`.panel-auth.json`），`logs/` 里存运行日志。这两个目录必须让容器
用户能写 —— 这就是为什么要传 `PUID` / `PGID`。

## 构建与打包

项目**没有编译步骤** —— 是纯 Python + 静态前端，`git clone` 下来就能跑。
"构建"指的是打发布包。

### 方式一：跑源码（不需要打包）

```bash
pip3 install -r requirements.txt
python3 panel.py
```

### 方式二：用安装脚本一键部署

```bash
curl -fsSL https://raw.githubusercontent.com/MemoryPX12138/MiRouterRestartHelper/main/install.sh | bash
```

或者先把仓库拉下来再执行：

```bash
bash install.sh                  # 装依赖 + 初始化配置（不装定时器）
bash install.sh --timer          # 额外安装 systemd 定时器
bash install.sh --panel-service  # 额外把面板装成开机自启服务
```

脚本做的事：检查 Python 版本 → 装依赖 → 生成 `config.yml` 和 `.router-password`（若不存在）
→ 可选安装 systemd 定时器 / 面板服务。**不会覆盖已有的配置和密码。**

> ⚠️ **定时器默认不装。** 装了就真的会到点重启设备。请先在面板里跑通
> 「预检 → 试登录 → 单台重启」，确认无误后再加 `--timer`。
> 脚本还会检查 `config.yml` 里是不是还留着示例 IP（`192.168.31.1/2/3`），
> 是的话直接拒绝安装 —— 这几个地址恰好是小米出厂默认网关，很多人家里真是它。

### 方式三：打发布包

```bash
bash scripts/build-release.sh
```

产物在 `dist/` 下：

```
dist/MiRouterRestartHelper-<version>.tar.gz    # 源码包（已排除本机配置/密码/日志）
dist/MiRouterRestartHelper-<version>.zip
```

解压即用，不包含任何本机私有数据。

### 方式四：systemd 服务（面板常驻）

```bash
bash install.sh --panel-service
```

脚本会按当前实际路径生成并启用 `mi-router-restart-panel.service`。
手动管理：

```bash
systemctl status mi-router-restart-panel
sudo systemctl disable --now mi-router-restart-panel
```

## 配置说明

完整字段见 [config.example.yml](config.example.yml)。

| 字段 | 说明 |
|---|---|
| `schedule` | `HH:MM`，每天几点重启（系统本地时区） |
| `nodes[].ip` | 路由器局域网地址 |
| `nodes[].name` | 显示用的名字 |
| `nodes[].gateway` | `true` = 主路由，放到第二阶段最后重启 |
| `password_file` | 路由器管理密码所在文件（相对配置目录） |
| `notify.driver` | `fnos` / `webhook` / `none` |
| `timing.recover_timeout` | 等回线的上限，默认 600 秒 |
| `panel.host` / `panel.port` | 面板监听地址和端口 |

### 顺序很重要

`nodes` 的列表顺序 = 重启顺序。**叶子节点在前，父节点在后，网关最后。**

原因：重启指令是直连目标节点 IP 发的。如果先重启父节点，通往子节点的链路就断了，
子节点的重启指令根本送不到。

不想手动排的话，用面板的「⇅ 按拓扑排序」，或者命令行 `--topology` 看推荐顺序。

## 网段扫描

```bash
python3 mi_router_restart.py --discover
python3 mi_router_restart.py --discover --subnet 10.0.0.0/24
```

做法是对网段内每个地址请求 `/cgi-bin/luci/api/xqsystem/init_info`，
返回带 `model` 字段的 JSON 就判定为小米/Redmi 路由。**全程只发 GET，不登录、不改配置。**

- 默认自动猜网段（本机 IP 所在的 `/24`），可用 `--subnet` 或配置里的 `subnet` 覆盖
- 96 线程并发，扫一个 `/24` 约 **5 秒**
- 上限 `/21`（2048 个地址），避免误扫大网段
- 自动识别默认网关（读 `/proc/net/route`），标成「网关」
- 对比当前配置，标出哪些是「★ 新发现」

## 怎么判断「到底回没回来」——以 MAC 为准，不用 IP

这是这个项目最容易做错、也是踩过坑的地方，单独写清楚。

### 为什么不能用 IP 当身份

路由器重启后 **DHCP 会重新分配地址**，设备重启后拿到的新 IP 通常和旧的不一样：

```
子路由 A   192.168.1.50 → 192.168.1.51
子路由 B   192.168.1.60 → 192.168.1.61
```

> 示例中的 IP / MAC 均为虚构，仅用于说明。

如果用「某个固定 IP 有没有响应」来判断，必然出错，而且是两种错法同时出现：

| 错法 | 后果 |
|---|---|
| **假阳性**：IP 被别的设备抢走 | 探测成功，但根本不是原来那台 —— 日志写「回线成功」，其实设备没回来 |
| **假阴性**：设备换了 IP，旧 IP 永远不响应 | 日志写「回线失败」，其实设备早就在线了 |

再加上「网关刚起来就立刻做终检」，挂在网关后面的子节点还没启动完就被判失败。
这就是为什么会出现「日志说在线、面板说离线」这种自相矛盾。

### 现在怎么做的

**设备的身份是 MAC，IP 只是「它现在在哪」的缓存。**

```
① 建立基线：逐台确认 MAC（首次运行会把 MAC / 型号写进配置）
② 发送重启：每台发送前按 MAC 重新定位当前 IP（上一阶段可能已经让它换地址了）
③ 掉线判定：该 MAC 不再在原 IP 应答，连续 2 次确认
④ 回线判定：按 MAC 在**任意 IP** 上找到它，连续 2 次、IP 稳定才算恢复
⑤ 终检：宽限期内（默认 180 秒）反复确认，只有持续找不到才判失败
⑥ 回写配置：IP 变了自动更新 config.yml，并在通知里列出变化
```

具体实现：

| 环节 | 做法 |
|---|---|
| 拿 MAC | 读 `/proc/net/arp`（只认已解析完成、MAC 非全零的条目），容器里也不用装 iproute2 |
| 身份校验 | 探测时比对 ARP 里的 MAC，对不上就认为「这个 IP 上不是我们要找的设备」 |
| 找回变动设备 | 先试上次 IP → 按 MAC 扫网段 → 按硬件型号认领 → 按名称里的型号线索认领（都是唯一匹配才认） |
| 连续确认 | 掉线和回线都要求连续 2 次一致，避免「正在关机」/「半启动」的误判 |
| 面板状态 | 优先用网关 `device_list` 拿 MAC→IP 权威映射（1 次登录），比扫网段便宜得多 |

> IP 漂移后面板会在设备行旁边标出「现在 192.168.x.x」，点一次「预检设备」即可自动修正配置。

## 自动识别 mesh 上下级

登录路由器读 `/api/xqsystem/device_list`，其中每个 AP 条目带 `parent`（上级路由的 MAC），
用 MAC → IP 映射还原整棵树，算出每台设备的层级：

```
192.168.1.1  (网关)
├── 192.168.1.10   第 1 层
├── 192.168.1.11   第 1 层
└── 192.168.1.12   第 1 层
    ├── 192.168.1.20   第 2 层
    └── 192.168.1.21   第 2 层

重启顺序：.20 → .21 → .10 → .11 → .12 → 网关
```

> 示例中的 IP、设备名均为虚构，仅为说明结构。

> 没填路由器管理密码时拓扑读不出来，会退化成「网关 + 其它平铺」的顺序 ——
> 仍能工作，只是顺序不保证最优。

细节见 [docs/protocol.md](docs/protocol.md)。

## 定时器

```bash
python3 mi_router_restart.py --install-timer
python3 mi_router_restart.py --print-timer     # 只打印将生成的单元文件，不安装
```

> `--print-timer` 的输出里含本机绝对路径和用户名。贴到 issue 前记得打码。

安装过程有三重自检，装不上会直接说原因：

1. **单元文件语法与路径** —— 跑 `systemd-analyze verify`
2. **`systemctl is-active`** —— 「装上了但没跑起来」是另一种静默失败
3. **下次触发时间** —— 打印出来给你核对

排查命令：

```bash
systemctl status mi-router-restart.timer
systemctl list-timers mi-router-restart.timer
sudo journalctl -u mi-router-restart.service -n 50
```

> 定时器用了 `Persistent=true`：NAS 关机/休眠错过执行时间时，开机后会补跑一次。
> 首次安装不会立即触发，下次执行时间看 `list-timers` 的 `NEXT` 列。

## 通知

| 驱动 | 说明 |
|---|---|
| `fnos` | 飞牛 NAS（fnOS）系统通知，走 `/run/trim_srv.socket`，断网可用 |
| `webhook` | 通用 `POST {"title","content","level","source"}`，可接自建网关、ntfy、Bark 等 |
| `none` | 只写日志 |

### 飞牛通知的两个坑（实测）

飞牛的 `sendNotify` 对 `uid` 和正文格式很挑，配错了**不会报错**，
只会把 JSON 原样显示在通知里：

| 组合 | 结果 |
|---|---|
| `uid=1` + `format=text` | ✅ 正常显示（**默认**） |
| `uid=0` + `format=text` | ❌ 被拒，`errno=0xFFFF` |
| `uid=0` + `format=i18n` | ⚠️ 返回成功，但通知里显示的是一整段 JSON |
| `uid=1` + `format=fields` | ✅ 能收（未验证渲染效果） |

`uid`：`0` = 所有管理员，`1` = 所有用户。飞牛只在广播（`uid=1`）时接受纯文本正文。

```yaml
notify:
  driver: fnos
  uid: 1
  format: text
```

## 工作原理

全部走路由器自带的 HTTP 接口，不刷机、不开 SSH：

```
① GET  /cgi-bin/luci/web/home                  抓 key 与 newEncryptMode
② nonce = "0_<deviceId>_<unix秒>_<随机数>"
③ pwd   = 双层哈希(nonce + 内层哈希(管理密码 + key))
④ POST /cgi-bin/luci/api/xqsystem/login        拿 token
⑤ POST /cgi-bin/luci/;stok=<token>/api/xqsystem/reboot?client=web
```

新老固件的哈希算法不同（SHA1 / SHA256），工具会从登录页的 `newEncryptMode` 自动识别。
回线检测用免登录的 `/api/xqsystem/fac_info`，不需要密码、不受 token 过期影响。

完整的逆向笔记（含 mesh 拓扑接口、飞牛通知的二进制协议）见 [docs/protocol.md](docs/protocol.md)。

## 常见问题

**Q：重启后全家断网多久？**
网关重启约 2–3 分钟。脚本会等所有设备回线后才结束，超时会告警。

**Q：会不会把路由器刷坏？**
不会。全程只是 HTTP 请求，没有写入固件、没有改配置。

**Q：官方 App 已经有定时重启了，要不要关掉？**
**要关。** 两套定时器都管主路由会互相打架 —— 如果官方先跑、主路由正在重启，
本项目的任务会看到网关离线而误报失败，子节点的指令也可能送不到。

但建议**先确认本项目能跑通再关**（比如先单台重启验证一次）。

**Q：路由器重启后 IP 变了，会不会就管不住了？**
不会。设备身份以 MAC 为准，IP 变了会自动找回来并回写配置。
前提是配置里有 `mac` 字段 —— 首次运行 `--probe` 或 `--discover` 会自动补齐。

**Q：固件升级后失效了怎么办？**
先跑 `python3 mi_router_restart.py --probe`，看打印出来的登录算法还是不是预期的。
小米换过一次算法（SHA1→SHA256），以后还可能换。这是逆向接口的固有风险。

**Q：密码错了几次，管理后台进不去了？**
路由器的登录页写着「多次密码错误，将禁止继续尝试」。本项目故意不做登录重试，
就是避免把后台锁死。等一段时间会自动解封。

**Q：没有飞牛 NAS 能用吗？**
能。`notify.driver` 设成 `webhook` 或 `none`。定时器也不依赖飞牛，任何 Linux + systemd 都行。

**Q：面板密码忘了怎么办？**
`python3 panel.py --reset-account`，重启面板后会打印新的设置码。

## 已知限制

- **逆向接口**：小米不承诺兼容，固件升级可能失效
- **不做幂等保护**：手动多跑几次就真重启几次
- **不做登录重试**：故意的，防止触发路由器封禁
- **systemd only**：定时器生成依赖 systemd；用 cron 的话自己写一行
  `0 6 * * * /usr/bin/python3 /path/mi_router_restart.py` 即可
- **飞牛通知是私有 RPC**：飞牛升级后可能变，失效时降级为只写日志，不影响重启本身
- **面板是 HTTP 明文**：只适合局域网，不要映射到公网

## 安全

- 路由器管理密码存在 `.router-password`（权限 600）
- 面板账号存在 `.panel-auth.json`（PBKDF2-HMAC-SHA256 哈希，权限 600）
- 两者都已加入 `.gitignore`
- 面板必须登录才能用，首次访问需用终端打印的一次性设置码注册
- 写操作强制带 `X-MMH` 请求头防 CSRF，登录失败按 IP 限速

提交前请确认 `git status` 里没有 `config.yml` / `.router-password` / `.panel-auth.json` / `.env`。

## 目录结构

```
MiRouterRestartHelper/
├── mi_router_restart.py   核心逻辑 + 命令行
├── panel.py               图形设置面板（标准库 HTTP 服务）
├── static/                面板前端（纯 HTML/CSS/JS，无构建）
├── CHANGELOG.md           版本更新日志
├── VERSION                版本号（单一来源，代码从这里读）
├── config.example.yml     配置模板
├── Dockerfile             Docker 镜像定义
├── docker/docker-compose.yml  Docker Compose 部署
├── docs/protocol.md       逆向出来的协议说明
├── docs/images/           README 截图
├── install.sh             一键安装脚本
├── scripts/build-release.sh  打发布包
├── systemd/               生成的单元文件
├── logs/                  运行日志
└── data/                  Docker 部署时的面板账号（宿主机目录）
```

## 开发

```bash
# 语法检查
python3 -m py_compile mi_router_restart.py panel.py
node --check static/app.js

# 只读自检（不需要密码）
python3 mi_router_restart.py --probe
```

调试时把 `config.yml` 的 `notify.driver` 设成 `none`，避免测试通知刷屏。

## 版本与发布

当前版本：**v1.1.2**（见 [CHANGELOG.md](CHANGELOG.md)）

### 版本号约定

遵循 [语义化版本](https://semver.org/lang/zh-CN/)：

| 变化类型 | 版本位 | 例子 |
|---|---|---|
| 不兼容变更（配置结构、命令行参数大改） | 主版本 `x.0.0` | 1.0.0 → 2.0.0 |
| 新功能 / 重要 bug 修复 | 次版本 `x.y.0` | 1.0.0 → 1.1.0 |
| 小修补 | 修订号 `x.y.z` | 1.1.0 → 1.1.1 |

### 发版流程（每次修改都要走）

1. 改 `VERSION` 文件（**版本号唯一来源，代码从它读，不要写死在 .py 里**）
2. 在 `CHANGELOG.md` 顶部新增一节，按「背景 / 修复内容 / 影响 / 升级说明」分条写清
3. 提交，然后打标签：`git tag -a v1.1.0 -m "..."`，推送 `git push origin main --tags`
4. **必做**：在 GitHub 上创建对应的 Release，说明直接从 `CHANGELOG.md` 对应小节取

> 约定：**任何 bug 修复都不能只提交代码了事**，必须同时带上版本号小更迭 + Release 说明。
> 这样用户才能一眼看出「要不要升级」。

### 查看当前版本

```bash
python3 mi_router_restart.py --version    # MiRouterRestartHelper 1.1.2
python3 panel.py --version                # MiRouterRestartHelper panel 1.1.2
cat VERSION
```

## License

[MIT](LICENSE) © MemoryPX12138

思路来自 [wzpan/MiMeshHelper](https://github.com/wzpan/MiMeshHelper)（MIT）与
[sbilly/pyMiWiFi](https://github.com/sbilly/pyMiWiFi)。
本项目是针对新固件的重写：修掉了老项目只支持 SHA1、以及「多节点重启实际只重启主路由」两个问题。

