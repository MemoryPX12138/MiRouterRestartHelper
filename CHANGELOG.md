# 更新日志

本项目的版本号遵循 [语义化版本](https://semver.org/lang/zh-CN/)：`主版本.次版本.修订号`。

- **主版本**：不兼容变更（配置结构、命令行参数大改）
- **次版本**：向后兼容的功能新增 / 重要 bug 修复
- **修订号**：向后兼容的小修补

> 本项目约定：**每次发版都必须有对应的 GitHub Release 说明**，并同步更新本文件与 `VERSION`。

---

## v1.1.1

**发布日期**：2026-12-11
**主题**：文档 —— 改为优先推荐 Docker 部署

### 背景

两种部署方式（Docker / 源码 + systemd）在 README 里是平级的，用户容易照第一个看到的方式装，
结果撞上 Python 版本、systemd 单元、路径带空格、权限这些本来可以完全避开的问题。

Docker 方式把这些全解决了：容器里自带调度器（`panel.py --schedule`），
不需要装 Python、不需要配 systemd、升级只是换镜像。

### 改动

- README「快速开始」重构：**Docker 提为「方式一（推荐）」**，源码方式降为「方式二」
- README 开篇与特性表明确点出推荐 Docker
- 原「Docker 部署」章节改名为「Docker 部署详解」，去掉与快速开始重复的入门步骤，
  只保留踩过坑的细节（host 网络、内置调度器、不能和 systemd 定时器同时开、PUID/PGID、挂载权限）
- 新增「升级到新版本」小节，说明 `docker compose down && up -d --build`
- 补充 Docker 下执行命令行工具的写法（`docker compose exec ...`）
- `install.sh` 结尾提示优先考虑 Docker
- `AGENTS.md` 新增「部署方式约定」：所有面向用户的文档/脚本/回复都必须优先推荐 Docker

### 影响

**无代码变更，不影响任何已有部署。** 已装好的用户不需要做任何事。

### 升级说明

只是想看到新文档的话，拉一下仓库即可：

```bash
git pull
```

Docker 用户如果要跟到本版本（仅文档变化，可选）：

```bash
cd docker && docker compose down && docker compose up -d --build
```

---

## v1.1.0

**发布日期**：2026-12-11
**主题**：修复「重启后回连判定错误」——设备身份改用 MAC

### 背景

v1.0.0 的判定逻辑以**固定 IP 是否响应**为依据。而路由器重启后 DHCP 会重新分配地址，
导致日志与面板状态互相矛盾：日志写「AX6S 回线成功」，面板却显示离线；
日志写「某台终检未在线」，实际它已经在线。

实测证据（一次全屋重启后）：

| 设备 | MAC（真实身份） | 重启前 | 重启后 |
|---|---|---|---|
| Redmi AX6S (RB03) | `AA:BB:CC:DD:EE:50` | 192.168.1.50 | **192.168.1.51** |
| BE3600 Pro (RN01) | `AA:BB:CC:DD:EE:60` | 192.168.1.60 | **192.168.1.61** |

一个缺陷同时造成两类错误：

1. **假阳性** —— IP 被别的设备占用或有短暂响应时，`probe()` 只看「有没有 HTTP 200 + JSON」，
   不校验是谁，于是把「别的设备」当成「目标设备回来了」
2. **假阴性** —— 设备换了 IP，旧 IP 永不响应，被判为回连失败

此外终检在网关刚起来时立刻执行，挂在网关后面的子节点（如 `.152` 下面的 `.99` / `.116`）
还没启动完就被误判失败。

### 修复内容

**核心：设备身份改为 MAC，IP 只作为「它现在在哪」的缓存。**

- 新增 `arp_table()` —— 读 `/proc/net/arp`，只认 `flags & 0x2` 且 MAC 非全零的条目
- 新增 `identify()` —— 探测时校验 MAC，IP 被他人占用不再算「在线」
- 新增 `scan_routers()` —— 扫网段时同时采集 MAC，返回 `{MAC: 设备信息}`
- 新增 `locate()` —— 按 MAC 找设备当前 IP（先试上次 IP，再扫网段）
- 新增 `adopt_by_hardware()` / `adopt_by_name_hint()` —— 配置里还没有 MAC 时，
  按硬件型号 / 名称里的型号线索认领（**唯一匹配才认**，避免误配）
- 新增 `resolve_nodes()` —— 两轮解析：先按配置 IP，再对未响应的按 MAC → 型号 → 名称认领
- 重写 `wait_down()` —— 掉线判据改为「该 MAC 不再在原 IP 应答」，连续 2 次确认
- 重写 `wait_up()` —— 回线判据改为「按 MAC 在任意 IP 找到」，连续 2 次且 IP 稳定；
  并记录 `moved_from`，通知里会写明 IP 从哪变到哪
- 新增 `verify_all()` —— 终检增加宽限期（默认 180 秒），持续找不到才算失败
- 新增 `sync_node_ips()` —— IP 漂移后自动回写 `config.yml`
- 重写 `cmd_reboot()` —— 全程以 MAC 为身份；发送前按 MAC 重新定位当前 IP
- 重写 `cmd_probe()` —— 三级解析，能识别并自动修正 IP 漂移
- 新增 `gateway_ip_map()` —— 用网关 `device_list` 拿 MAC→IP 权威映射（面板状态用）
- 面板状态改用 MAC 定位，UI 在设备行旁标出「现在 192.168.x.x」
- 配置自动补齐 `mac` / `hardware` 字段

**顺带修复**

- **容器内飞牛通知发不出去** —— `docker-compose.yml` 未挂载 `/run/trim_srv.socket`，
  导致容器部署时通知静默失败。已补上挂载。
- **`wait_up` 的 `moved_from` 丢失** —— 第 2 次确认时上次 IP 已被更新，变化信息变成 None
- **名称线索歧义** —— `Pro` 这类通用词会同时命中网关和 BE3600 Pro，改为优先用带数字的型号词
- **版本号写死在代码里** —— 改为统一从 `VERSION` 文件读取，两个脚本新增 `--version`

### 新增配置项

```yaml
timing:
  verify_confirm: 2      # 掉线/回线都要连续确认几次（防误判）
  final_grace: 180       # 终检宽限期（秒）
  down_timeout: 120      # 从 90 上调
auto_update_ips: true    # IP 漂移后是否自动回写 config.yml
nodes:
  - ip: 192.168.31.2
    mac: AA:BB:CC:DD:EE:01   # 新增：设备真实身份
    hardware: RD18           # 新增：硬件代号，自动补齐
```

### 升级说明

**兼容 v1.0.0 的配置，无需手工改动。**

升级后建议先跑一次预检，它会自动补齐 `mac` / `hardware` 并修正已经漂移的 IP：

```bash
python3 mi_router_restart.py --probe
```

Docker 部署：

```bash
cd docker && docker compose down && docker compose up -d --build
```

### 验证

5 组模拟测试全部通过：

| 测试 | 结果 |
|---|---|
| IP 漂移能被识别，`moved_from` 正确记录 | ✓ |
| 慢启动设备在宽限期内回来，不误判失败 | ✓ |
| 真不回来能正确判失败 | ✓ |
| 名称线索歧义时拒绝认领，不误配 | ✓ |
| IP 被别的设备占用时不产生假阳性（旧逻辑必错） | ✓ |

实机：6/6 设备上线，配置自动修正 2 台漂移 IP。

---

## v1.0.0

**发布日期**：2026-12-10
**主题**：首个公开版本

### 功能

- **多节点重启** —— 每台节点直连自己的 IP 登录、独立重启、独立计时
- **自动识别登录算法** —— 从登录页的 `newEncryptMode` 判断 SHA1 / SHA256，
  新老固件混用（如 AX6S 老固件 + BE 系列新固件）也能正常工作
- **自动识别 mesh 上下级** —— 读网关 `device_list` 的 `parent` 关系还原拓扑，
  按「深的先重启、网关最后」排序，避免先断上游导致指令发不出去
- **网段扫描** —— 并发探测 `/24`，自动发现所有小米/Redmi 路由，标出未配置的
- **图形设置面板** —— 标准库 HTTP 服务 + 纯 HTML/CSS/JS，零构建步骤
  - 账号登录（PBKDF2-HMAC-SHA256，20 万次迭代）
  - 一次性设置码防局域网抢注
  - CSRF 防护、登录限速、防 clickjacking
- **通知可插拔** —— 飞牛 NAS 本地 socket（断网可用）/ 通用 Webhook / 关闭
- **Docker 部署** —— 内置调度器（`--schedule`），容器里不依赖 systemd
- **systemd 定时器** —— 安装后三重自检（`systemd-analyze verify` / `is-active` / 下次触发时间）

### 实测支持设备

| 型号 | 硬件代号 | 登录算法 |
|---|---|---|
| 小米路由器 BE6500 Pro | RD08 | SHA256 |
| 小米路由器 BE5000 | RD18 | SHA256 |
| 小米全屋路由 BE3600 Pro | RN01 | SHA256 |
| Redmi 路由器 AX6S | RB03 | SHA1 |

### 已知问题

- 设备重启后 DHCP 会重新分配 IP，而判定逻辑以固定 IP 为依据，
  导致回连状态误判（v1.1.0 已修复）
- 容器部署时未挂载 `/run/trim_srv.socket`，飞牛通知发不出去（v1.1.0 已修复）
