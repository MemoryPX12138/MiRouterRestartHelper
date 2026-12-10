# 开发约定

给在本仓库里干活的人（和 AI 助手）看的。改代码之前先读一遍。

---

## 一、发版规则（最重要）

**任何 bug 修复都不能只提交代码了事。** 必须同时做到：

1. **版本号小更迭** —— 修改根目录 `VERSION` 文件
2. **更新 `CHANGELOG.md`** —— 在顶部新增一节
3. **打标签 + 推送** —— `git tag -a vX.Y.Z` 然后 `git push origin main --tags`
4. **创建 GitHub Release** —— 说明直接从 `CHANGELOG.md` 对应小节取

漏了任何一步，用户就不知道「该不该升级」，这个规则没有例外。

### 版本号怎么选

遵循 [语义化版本](https://semver.org/lang/zh-CN/)：`主版本.次版本.修订号`

| 变化 | 版本位 | 例子 |
|---|---|---|
| 不兼容变更（配置结构、命令行参数大改） | 主版本 | 1.1.0 → **2**.0.0 |
| 新功能 / 重要 bug 修复 | 次版本 | 1.0.0 → 1.**1**.0 |
| 小修补（文案、注释级） | 修订号 | 1.1.0 → 1.1.**1** |

> 判断标准：**用户需要知道并可能采取行动**（升级、改配置、重装）就至少升次版本。

### 版本号只有一个来源

`VERSION` 文件。代码里不许写死版本号：

```python
from mi_router_restart import project_version
project_version()   # -> "1.1.0"
```

---

## 二、发布说明怎么写

`CHANGELOG.md` 每节按这个结构，缺一不可：

```markdown
## vX.Y.Z

**发布日期**：YYYY-MM-DD
**主题**：一句话说清这次解决了什么

### 背景 / 问题        ← 现象是什么、怎么发现的、有什么证据
### 修复内容          ← 分条列清楚，每条说清改了什么
### 影响 / 升级说明   ← 用户要不要动配置？怎么升级？
### 验证              ← 怎么证明修好了（测试、实机）
```

「背景」写清证据（日志片段、实测数据），「验证」写清怎么验的。
没有验证过的修复不要发版。

---

## 三、部署方式约定

**所有面向用户的文档、安装脚本、Issue 回复，都必须优先推荐 Docker 部署。**

理由：容器里自带调度器（`panel.py --schedule`），用户不需要装 Python、不需要配 systemd、
不需要处理权限和路径空格问题，升级只是换镜像。源码方式只作为「没有 Docker 的环境」的备选。

具体做法：

- README 的「快速开始」把 Docker 放成「方式一（推荐）」，源码方式降为「方式二」
- `install.sh` 结尾要提示优先考虑 Docker
- 新增部署相关内容时，先想 Docker 怎么做，再想源码怎么做
- Docker 特有的坑（必须 host 网络、内置调度器、不能和 systemd 定时器同时开、PUID/PGID）
  在 README 的「Docker 部署详解」里维护，不要在别处重复

---

## 四、代码约定

### 设备身份一律用 MAC，不要用 IP

路由器的 IP 是 DHCP 租约，重启后会变（实测过 `.116→.117`、`.141→.142`）。
任何「设备在不在线」的判断都必须按 MAC 来找，IP 只能当缓存。

```python
identify(ip, expected_mac)   # 探测时校验 MAC
locate(mac, hint_ip)         # 按 MAC 找当前 IP
wait_up(devices, ...)        # 按 MAC 等回线，不是等 IP
```

### 破坏性操作要有连续确认

掉线、回线都要求**连续 2 次**一致才算数。单次探测会被「正在关机」和
「刚启动但 mesh 还没连上」骗过去。

### 网络失败要有宽限期

路由器重启后子节点要几十秒才恢复。终检给宽限期（`final_grace`，默认 180 秒），
持续找不到才算失败。

### 不要静默失败

- 拿不到日志/配置/密码时，记 `log.error` 并说清原因
- HTTP 请求失败记 `log.debug`（区分超时/拒连）
- 500 响应不要把内部异常文本返回给前端（会泄露路径）

### 测试

改动涉及判定逻辑时，写模拟测试再提交。可以直接 monkeypatch 内部函数：

```python
core.identify = fake_identify
core.scan_routers = fake_scan
up, missing = core.wait_up(devices, timeout=5, poll=0.1)
```

**涉及重启的测试一律用假 IP**，别拿真实设备试。

---

## 五、安全底线

- `.env`、`config.yml`、`.router-password`、`.panel-auth.json` 绝对不能进版本库
- 提交前跑一遍：`git status --short` + `git check-ignore -v .env`
- 面板默认只监听 `127.0.0.1`；绑公网地址必须让用户显式确认
- 不要把 token、密码写进命令行参数或日志
