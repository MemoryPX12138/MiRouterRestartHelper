# 协议说明

本项目所有能力都来自小米路由器自带的 LuCI Web 管理接口，没有刷机、没有 SSH。
这里记录逆向出来的细节，方便别人适配新固件、新型号，或移植到别的语言。

> 实测环境：小米路由器 BE6500 Pro（RD08）、小米路由器 BE5000（RD18）、
> Redmi 路由器 AX6S（RB03）。下文示例中的 IP、MAC、设备名均为虚构。

---

## 1. 免登录接口

这几个接口不需要 token，可以用来做探活和型号识别。**做健康检查时优先用它们，不消耗登录次数。**

| 接口 | 说明 |
|---|---|
| `GET /cgi-bin/luci/api/xqsystem/fac_info` | 出厂信息。响应小，适合做探活 |
| `GET /cgi-bin/luci/api/xqsystem/init_info` | 型号能力位。含 `displayName` / `model` / `hardware` / `romversion` / `isSupportMesh` |
| `GET /cgi-bin/luci/web/home` | 登录页 HTML，里面内嵌了 `key` 和 `newEncryptMode` |

`fac_info` 响应示例：

```json
{"telnet":false,"init":true,"wl0_ssid":"F999_5G","ssh":false,
 "rtc":"...","version":"1.1.96","facmode":false,"4kblock":false,
 "secboot":true,"wl1_ssid":"F999","uart":false}
```

`init_info` 响应示例（节选）：

```json
{"hardware":"RD08","romversion":"1.1.96","model":"xiaomi.router.rd08",
 "displayName":"小米路由器BE6500 Pro","isSupportMesh":1,"mesh_nodes":[],
 "newEncryptMode":1,"secAcc":1,"countrycode":"CN"}
```

注意 `secboot: true` —— 安全启动是开着的，这基本堵死了刷机路线，也是本项目坚持走 HTTP 接口的原因。

---

## 2. 登录

### 2.1 取 key 和算法标记

从 `/cgi-bin/luci/web/home` 返回的 HTML 里用正则抓：

```js
var newEncryptMode = parseInt('1')
var Encrypt = {
    key: 'a2ffa5c9be07488bbb04a3a47d3c5f6a',
    iv: '64175472480004614961023454661220',
```

- `key` 是固件内置常量，同一固件版本下所有设备一致
- `newEncryptMode` 决定用哪套哈希。**老固件（如 AX6S 1.0.57）页面里没有这个变量**，按 0 处理

### 2.2 构造 nonce

```js
nonceCreat: function () {
    var type = 0;
    var deviceId = '00:a0:c9:a1:29:8b';
    var time = Math.floor(new Date().getTime() / 1000);
    var random = Math.floor(Math.random() * 10000);
    return [type, deviceId, time, random].join('_');
}
```

格式：`0_<deviceId>_<unix秒>_<0..9999的随机数>`

> ⚠️ **关键坑**：页面里的 `deviceId` 是写死的 `00:a0:c9:a1:29:8b`（Intel 网段，明显是占位值），
> 而路由器真实 MAC 是别的（例如 `AA:BB:CC:11:22:33`）。
> 这说明**服务端不校验 nonce 里的 deviceId**，它只是哈希里的一段盐。
>
> 这也正是 [MiMeshHelper](https://github.com/wzpan/MiMeshHelper) 的致命缺陷：
> 它以为把子节点 MAC 塞进 nonce 就能「指定重启哪台」，但请求 URL 始终是 `http://miwifi.com`
> （= 主路由），所以拿到的永远是主路由的 token，重启的永远是主路由。
> **要重启哪台，就必须连哪台的 IP。**

### 2.3 算密码哈希

```js
oldPwd: function (pwd) {
    if (newEncryptMode == 1) {
        return SHA256( nonce + SHA256(pwd + key) );
    } else {
        return SHA1( nonce + SHA1(pwd + key) );
    }
}
```

Python 实现：

```python
import hashlib

def build_password(nonce: str, password: str, key: str, mode: int) -> str:
    algo = hashlib.sha256 if mode == 1 else hashlib.sha1
    inner = algo((password + key).encode()).hexdigest()
    return algo((nonce + inner).encode()).hexdigest()
```

**这是新老固件最大的不兼容点。** 2021 年的老工具只实现 SHA1，遇到 `newEncryptMode=1` 必然登录失败。

### 2.4 登录请求

```
POST /cgi-bin/luci/api/xqsystem/login
Content-Type: application/x-www-form-urlencoded

username=admin&logtype=2&password=<哈希>&nonce=<nonce>
```

成功响应：

```json
{"code":0,"token":"a1b2c3d4...","url":"http://192.168.31.1/cgi-bin/luci/;stok=a1b2c3d4.../web/home"}
```

`token` 字段是新固件才有的；老固件只能从 `url` 里截 `;stok=([^/]+)`。两个都兼容一下。

失败响应：

```json
{"code":401,"msg":"..."}   // 或密码错误类
```

> ⚠️ 登录页的 JS 里有这句：`if (pwdErrorCount >= 4) { errMsg = '多次密码错误，将禁止继续尝试' }`。
> 所以**不要写重试循环**，一次不成就报错退出。

---

## 3. 重启

```
POST /cgi-bin/luci/;stok=<token>/api/xqsystem/reboot?client=web
```

成功返回 `{"code":0}`。部分老固件只接受 GET，所以实践上是 POST 优先、GET 兜底。

指令返回 `code: 0` 只代表**指令被接受**，不代表设备马上就断。实测通常 2–10 秒后才掉线，
所以判断「重启是否生效」的正确做法是：先轮询到它**掉线**，再轮询到它**回线**。

---

## 4. 其它可能有用的接口（需登录）

> ⚠️ `xqsystem/topo` **不存在**（返回 404）。网上很多资料写的是错的，别再试了。

| 接口 | 说明 |
|---|---|
| `GET .../api/misystem/topo_graph` | Mesh 拓扑树（嵌套 `leafs`） |
| `GET .../api/xqsystem/device_list` | 全设备列表，**含 mesh 上下级关系** |
| `GET .../api/misystem/status` | 系统状态（内存、CPU、在线数、AP 数） |
| `GET .../api/xqnetwork/wifi_detail_all` | 各频段 WiFi 详情 |
| `GET .../api/xqnetwork/set_all_wifi?...` | 改 WiFi 参数（含信号强度 `txpwr`：`max`/`mid`/`min`） |

信号强度那组接口就是 MiMeshHelper 第二个功能（定时切穿墙/节能）用的，本项目没实现。

### 4.1 怎么判断谁是上游、谁是下游

这是本项目能自动排序重启顺序的关键。实测有**两个**数据源，可靠性不一样：

#### 数据源 A：`device_list`（推荐，最全）

每个条目里 `isap != 0` 就是一台 AP（mesh 节点），`parent` 字段是**上级路由的 MAC**：

```json
{
  "ip": "192.168.31.20",
  "mac": "AA:BB:CC:DD:EE:20",
  "isap": 8,
  "parent": "AA:BB:CC:DD:EE:10",      // ← 上级是 192.168.31.10
  "origin_name": "MiWiFi-RB03"
}
```

`parent` 为空字符串表示**直连主路由**。用 MAC → IP 映射还原出整棵树，深度 = 沿 parent 往上数几层。

实测这套还原出来的拓扑和路由器 App 里显示的一致，而且**比 `topo_graph` 更全** ——
实测有个别型号（如某些 RN01 固件）在 `topo_graph` 里根本不出现，`device_list` 里却有。

#### 数据源 B：`topo_graph`（兜底）

```json
{
  "code": 0,
  "graph": {
    "ip": "192.168.31.1", "mode": 0,
    "leafs": [
      { "ip": "192.168.31.10", "link_type": "wired", "leafs": [] },
      { "ip": "192.168.31.11", "link_type": "wired",
        "leafs": [
          { "ip": "192.168.31.20", "link_type": "wired" },
          { "ip": "192.168.31.21", "link_type": "wireless" }
        ] }
    ]
  }
}
```

`mode`：`0` = 主路由，`1` = 子节点（父路由视角），`3` = 节点自己查自己。
`link_type`：`wired` / `wireless`，可以判断回程方式。

缺点是**会漏节点**（见上），所以本项目只在 `device_list` 拿不到数据时才用它。

#### 为什么要按深度排序

重启指令是**直连目标节点 IP** 发的。如果先重启父节点，通往子节点的链路就断了，
子节点的重启指令根本送不到。所以必须**深的先重启、浅的后重启、网关最后**。

#### 没有密码怎么办

`device_list` 和 `topo_graph` 都要登录。没填路由器管理密码时，本项目会退化成
「默认网关 + 其它设备平铺」的顺序，仍能工作，只是顺序不保证最优。

### 4.2 顺带发现的两个判据

- `misystem/status` 的 `count.all` 与 `count.all_without_mash` 之差 = mesh 节点数 + 1（网关）
- 同一个响应里 `dev[].isap` 非 0 的设备就是 AP

---

## 5. 飞牛（fnOS）系统通知

飞牛的通知中心可以不经 HTTP，直接走本地 Unix socket 的二进制 RPC。

- socket：`/run/trim_srv.socket`，权限 `0666`，普通用户（`TrimApiUsers` 组）即可发
- 命令号：`0x0200` = `sendNotify`
- 字节序：全部小端

请求包：

| 偏移 | 类型 | 含义 |
|---|---|---|
| `0x00` | u32 | 总长度 = `28 + len(title)+1 + len(content)+1 + len(from)+1` |
| `0x04` | u32 | 命令号 `0x0200` |
| `0x08` | u64 | 会话号（任意非 0 值，用于关联响应） |
| `0x10` | u32 | 目标 uid（`0` = 所有管理员） |
| `0x14` | u32 | 类别（`0` 普通 / `1` 存储 / `1000` 实时） |
| `0x18` | u32 | 级别（`0` 提示 / `1` 警告 / `2` 错误 / `3` 紧急） |
| `0x1c` | — | 三个 NUL 结尾的 UTF-8 字符串：`title`、`content`、`from` |

响应包固定 16 字节：`u32 长度(16)` + `u64 回显的会话号` + `u32 errno`（`0` = 成功）。

**正文格式和 uid 强相关，配错不报错、只会显示错内容。** 实测矩阵：

| uid | 正文 | 结果 |
|---|---|---|
| 1（广播） | 纯文本 | ✅ 正常显示 |
| 0（管理员） | 纯文本 | ❌ `errno=0xFFFF` |
| 0 | `{"eventId":"","data":{},"title":"…","content":"…"}` | ✅ 接受 |
| 0 | `{"template":{"zh":"…"}}` | ⚠️ 接受但**通知里显示整段 JSON** |

> `template` 是 i18n **key**，不是「语言 → 文本」的映射。填一段中文进去，
> 飞牛查不到对应 key 就退化成把整个 JSON 字符串当正文存下来 —— 通知里就是一坨 JSON。
> 这是本项目踩过的坑，**别用 `template`**。

最稳的组合是 `uid=1` + 纯文本正文，标题用独立的 `title` 字段（两者互不影响）。

因为是本地 socket，**主路由重启、全家断网期间照样能发通知** —— 这是本项目选它而不是 HTTP webhook 的原因。

---

## 6. 适配新固件时怎么查

1. `curl http://<路由IP>/cgi-bin/luci/web/home | grep -E "newEncryptMode|key:"`
   看算法标记和 key 有没有变
2. 打开浏览器 F12，在路由器管理页手动登录一次，看 `login` 请求的 form 字段有没有增减
3. 手动点一次「重启」，看 `reboot` 请求是 GET 还是 POST、URL 有没有变
4. 如果登录后响应里既没有 `token` 也没有 `url`，看 Network 面板里浏览器实际用了什么

改完跑 `python3 mi_router_restart.py --probe` 和 `--dry-run` 验证，别直接上全量重启。


---

## 7. 实践教训：设备身份要用 MAC，不要用 IP

这一条不是协议细节，但比协议更容易踩，记在这里免得后人重复掉坑。

### 现象

一次全屋重启后，脚本日志和面板状态互相矛盾：

```
日志：  192.168.1.50 已回线（55s）      ← 说 AX6S 回来了
面板：  192.168.1.50 离线               ← 说 AX6S 不在线
日志：  192.168.1.30 终检未在线          ← 说父节点失败
实际：  所有设备都在线
```

### 原因

重启后 DHCP 重新分配了地址：

| 设备 | 重启前 | 重启后 |
|---|---|---|
| Redmi AX6S (RB03) | 192.168.1.50 | **192.168.1.51** |
| BE3600 Pro (RN01) | 192.168.1.60 | **192.168.1.61** |

判定逻辑如果建立在「固定 IP 是否响应」上，就会同时出现假阳性和假阴性：

- 假阳性：AX6S 换到 .117，但 .116 当时仍有短暂响应（或后来被别的设备占用），
  `probe()` 只看「有没有 HTTP 200 + JSON」，不校验是谁 → 误判回线成功
- 假阴性：设备实际在新 IP 上线，旧 IP 永远不响应 → 误判失败
- 终检时机错：网关刚回来就立刻检查，挂在网关后面的子节点还没启动完 → 误判失败

### 正确做法

1. **MAC 才是身份**。可以从两个地方拿：
   - 本机 `/proc/net/arp`（探测一次就会填充；注意只认 `flags & 0x2` 且 MAC 非全零的条目）
   - 网关 `device_list` 的 `mac` 字段（最权威，且能拿到 mesh 节点的 `parent`）
2. **探测时校验身份**：拿到 HTTP 响应后比对 MAC，不符就认为「这个 IP 上不是目标设备」
3. **回线要在任意 IP 上按 MAC 找**，而不是死守原 IP
4. **掉线和回线都要连续确认 2 次**，避免「正在关机」/「半启动」误判
5. **终检给宽限期**（实测 180 秒够用），只有持续找不到才算真失败
6. **IP 变化要回写配置**，否则下次运行继续用过期地址

### 顺带发现

mesh 是 L2 桥接的，所以子节点（挂在其它节点下面的）在本机 ARP 里
显示的也是**它自己的 MAC**，不是父节点的 —— 这一点让纯 ARP 方案可行：

```
192.168.1.20   ARP=AA:BB:CC:DD:EE:20   ← 它自己
192.168.1.30  ARP=AA:BB:CC:DD:EE:30   ← 它的父节点
```

如果哪天遇到非桥接的组网（三层 mesh），ARP 会退化成网关/父节点 MAC，
这时必须改用网关 `device_list` 作为唯一来源。
