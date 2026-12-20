# 更新说明

> 面向使用者。相关文档：
> [项目当前状态](project_state.md) ·
> [维护记录（技术明细）](maintainer-log.md) ·
> [待办清单](TODO.md) ·
> [返回 README](../README.md)

---

## 状态持久化与可靠恢复（重点）

**解决的核心问题**：程序重启后，"哪些分段录完了、传没传、清理没有"不再丢失。

- **新增状态库**（`logs/dmr_state.db`，SQLite）。录制场次、每个分段的产物、上传组
  归属都会落库。首次运行自动创建，默认配置无需修改。
- **重启后自动继续处理**：上次没上传、没渲染完的分段会在启动时被重新送回处理链
  （渲染 → 上传 → 清理），不再需要人工翻找。
- **录到一半的文件不再无人认领**：进程中途退出留下的 `[正在录制]xxx-Part000-*.mkv`
  会在重启时自动**改名**并继续上传。
- **同一场直播仍进同一稿件**：重启后复用已记录的稿件 id，新分段追加为分 P，
  不会把一场直播拆成多个稿件。

**安全边界**

- 已上传 / 已清理的产物**永不重跑**，不会重复投稿。
- 校验未通过的中断产物**不自动处理**，避免上传不完整文件。
- 判定默认不依赖 ffprobe：文件名带 `[正在录制]` 标记 **且** 大小达标（默认 50MB）即视为正常（仅在显式配置 `min_valid_duration > 0` 时调用 ffprobe 探测时长）。
- 若状态库中存在当前配置里没有的任务，程序会**拒绝启动**并给出指引 —— 防止误删历史进度。

**新增配置**（不写则用默认值）

```yaml
state:
  db_path: logs/dmr_state.db

recovery:
  on_interrupted_file: ask      # 录到一半的文件：ask(默认) / keep / discard
  resume: true                  # 重启后是否自动继续处理未完成的产物
  on_unusable_file: skip        # 不满足恢复条件时：skip(默认，保留文件) / discard / ask
  min_valid_duration: 0         # 秒；默认 0 不依赖 ffprobe，显式 > 0 时启用时长校验
  min_valid_size_mb: 50         # 「录到一半的文件是否可信」的大小阈值（MB）
  stale_after: 604800           # 非终态产物超过此时长无进展则抛弃（秒）

uploader_kernel_args:
  idle_release: 86400           # 上传引擎实例（内存池）空闲释放（秒）
  upload_group_expires: 604800  # 上传组空闲删除（秒），~ = 永不过期
```

---

## 修复

### 上传组不会过期 / 取稿件数据失败被当成"稿件被删"

- **上传组 7 天失效**：状态持久化后 bvid 被永久复用，旧版"7 天没有新文件上传就换新
  稿件"的行为失效。现在上传组空闲超过 `uploader_kernel_args.upload_group_expires`
  （默认 7 天）时，会在该组下一次被上传器查询时**删除记录**，本次上传新建稿件；
  需要长期复用同一稿件时把它设为 `~`。
- **内存池只作缓存**：上传引擎实例按 `uploader_kernel_args.idle_release`
  （默认 24 小时）释放，释放后从状态库重新读取 bvid，因此不影响续传。
- **刷新稿件失败不再误判**：`biliwebapi.get_remote_data()` 现在**重试 3 次**，只有
  接口明确返回 `-404` 才认定为稿件不存在；网络异常重试仍失败后才回退为新建稿件。

### 上传成功却"记不上账"、清理不触发（重要）

B站稿件**已上传成功**，但状态库里大量产物停在"已录制/上传中"，自动清理不再执行。

根因：上传器回包的消息目标缺少 `replay/` 前缀，被引擎**静默丢弃**，
导致"上传完成"事件从未被处理。现已**彻底移除 `replay/` 前缀约定**，全链路统一使用裸任务名路由，并顺带修复：

- 任务名含 `/` 时不再被截断；
- 插件名可能被同名任务遮蔽；
- 路由失败时日志缺少发送方与事件名（现可定位）；
- 配置热更新（`check_config_update`）新增/重载任务时自动注入 `state_repo`。

### 事件生命周期、渲染/上传失败落库与非上传自动清理

- **失败不再静默**：补全 `render/error`、`uploader/error`、`cleaner/end`、`cleaner/error` 事件监听，新增 `ArtifactState.ERROR`（持久化到 SQLite，包含 `last_error` 与重试计数 `attempts`，供后续 WebUI 查询重试）。
- **非上传自动清理与防误删**：当 `auto_upload=False` 且 `auto_clean=True` 时，分段完成、直播结束及重启恢复均会触发对 `'ready'` 产物的自动清理；当下游 `dm_video` / `src_video` 仍在渲染/转码时自动保护源视频不被提前删除。
- **恢复链补全转码与渲染**：`resume_recovered()` 支持按任务配置重新派发 `auto_transcode` 与 `auto_render`（带弹幕文件检查），并将异常恢复的 `DANMAKU_VIDEO` 渲染中产物重置为 `PLANNED`。
- **引擎与事件总线修复**：修复 `DMREngine.start()` 循环解包字典导致的非幂等崩溃（`ValueError`），以及 `ReplayTask.add_event` 覆盖既有处理器和 list 嵌套的问题。

### 其他

- **渲染中途切分辨率保护**：`DmRender` 默认 `-vf` 路径在 `subtitles` 滤镜前自动插入 `scale/pad/setsar` 统一帧尺寸（同时将默认配置中的 `advanced_render_args.filter_complex` 置为留空 `~` 使其默认生效），避免直播中途画质/分辨率切换触发 `libass` 断言崩溃；若分辨率探测失败则放弃缩放参数直接按原视频渲染。
- **cookies 过期导致上传失败**：上传器实例长期复用，期间重新登录后实例内旧 cookies
  会失效。现改为**每次上传前重新读取** cookies 文件；读取失败保留原 cookies 继续尝试。
- **非实时上传崩溃**：所有分段都短于 `min_length` 时抛 `IndexError`，中断整个事件处理。
- **未清理的文件被当作已清理**：清理状态被无条件设置，导致状态提前释放。
- **引擎与 WebUI 停止保护**：修复 `DMREngine.stop()` 未启动崩溃，以及清理 `WebService.stop()` 不可达死代码。
- **单点运行时缺陷修复**：
  - `DanmakuDownloader` 在 `dm_filter=None` 或缺键时不再抛 `TypeError`/`UnboundLocalError`；
  - `FFmpegDownloader` 修正时间解析分钟字段读取 `[1]`（原误读小时 `[0]`），并避免缺 `bitrate` 异常；
  - `StreamDownloadTask` 正确解析三元列表/元组格式的 `restart_interval`；
  - `Cleaner` 修复多文件清理时局部替换覆写目标路径模板 `dest` 的问题。
- **非交互与 WebUI 安全加固**：
  - 工具检测（`toolsmgr`）在非交互环境（或设 `DMR_NO_AUTO_INSTALL`）缺少 `ffmpeg`/`biliup` 时不再阻塞 `input()` 或调用 `exit(0)`，改为记录错误日志并返回 `1`；
  - WebUI 配置编辑/创建/删除接口新增目录穿越校验与 `global.yml` / `example-*.yml` 保护。

---

## 优化

**下载引擎内存占用**（实测数据）

- `Popen` 的管道缓冲参数导致每个子进程多占 **约 190MB** 内存 —— 改为行缓冲。
- ffmpeg 输出队列无上界，生产快消费慢时 10 秒可积压 150 万行、内存 **+800MB** —— 加上界。
- streamlink 日志文件整体读入（56MB 日志峰值 170MB）—— 改为只读尾部，峰值降到 **0.13MB**。

---

## 新增

- **B站 fmp4 原画探测**：仅在接口未返回满足用户条件的普通原画（`AVC FLV` 最优先，
  其次 `fmp4` 等普通原画）时，对 fmp4 流尝试“去掉画质后缀、不带参数”探测真原画；
  同时严格优先满足用户的 `stream_cdn` / `stream_type` / `quality` / `engine` 配置，
  可通过 `stream_option.bili_origin_probe: False` 关闭。
  详见 [B站 fmp4 原画探测](bilibili_fmp4_origin.md)。
- **斗鱼登录态取流**：新增 `douyu_watch_cookies`，可获取**长期有效的原画流**
  （不再 5 分钟后失效）。cookies **只用于取流**，开播判断与房间信息始终匿名。
- **XML 弹幕支持**：渲染器与虚拟录制可直接处理 B站格式的 `.xml` 弹幕
  （需额外安装 `dmconvert`；本程序自行录制的 `.ass` 不受影响）。
- **测试基座**：新增 `unit_tests/`（**515 个用例全量通过**，仅用标准库，零新增依赖，移除了未声明的 `psutil` 测试依赖）。

运行测试：

```bash
python -B -m unittest discover -s unit_tests -t .
```

---

## 配置基准补齐（`DMR/Config/default.yml`）

配置基准（`default.yml`）此前**缺少若干代码已支持的键**，导致这些功能**无法通过配置文件设置**
（键不在基准里就无法被用户配置覆盖）。现已补齐：

- **`download_args.virtual`**：虚拟录制的完整参数段（此前基准里根本没有这一段）。
- **`upload_args.custom.realtime`**：自定义上传**必须启用**，此前基准里缺失，
  照文档配好也会因为该键为空而不生效。
- **`upload_args.bilibili`**：补充 `charging_pay` / `is_only_self` / `hires` /
  `open_subtitle` / `no_disturbance` / `sort_videos` / `epid` / `credits` / `extra_args`
  （主要供 `biliwebapi` 引擎）。
- **`webservice_kernel_args`**：补充 `port` / `host` / `force_login` / `username` / `password`。
  ⚠️ `host` 默认取 **`127.0.0.1`（仅本机）**，而不是 `0.0.0.0`：默认凭据是 `admin/admin`，
  绑定到 `0.0.0.0` 会把管理界面暴露给同网段所有人。如需外部访问请先改密码。
- **`download_args.live.advanced_video_args`**：补充 `max_fn_length` / `min_video_size` /
  `min_video_duration` / `restart_interval` / `streamlink_quality` / `bili_force_origin`。
- **`download_args.live.dm_filter.dm_type`**、**`download_args.live.sync`**。
- **修正键名**：`dmr_engine_args` 曾写 `dynamic_config_path`，而代码读取的是 `config_path`
  —— 按基准改这一项**不会生效**。现已改为 `config_path`。

`configs/global.yml` 与 `default.yml` 现在内容一致，可作为完整配置参考。

---

## 升级注意

1. **无需修改配置**：新增的 `state` / `recovery` 段都有默认值。
2. **首次运行会创建状态库**（`logs/dmr_state.db`）。它记录未完成的进度，
   **删除等同于放弃全部未完成工作**。
3. **旧版本遗留的 `[正在录制]` 残file**：新版会在重启时自动改名并继续上传，无需人工处理。
4. **旧版本因上述路由缺陷卡在"上传中"的记录**：超过 7 天无进展后自动标记为跳过，
   其场次随后回收，同样无需人工干预。
5. **若你改过 `dmr_engine_args.dynamic_config_path`**：该键从未生效，请改用 `config_path`。

---

## 已知问题（尚未修复）

| 问题 | 影响 |
|---|---|
| B站弹幕 `uid` 解析后未写入注册包（`bili_dm_cookies` WIP 暂缓） | 带 cookie 获取详细弹幕发送者名称的新功能尚未完成 |
| B站弹幕改写类级共享 `headers` | 跨任务可能污染 |
| `bili_dm_cookies` 无法通过配置设置 | 只能硬编码 |
| `huya_mobile_api` 参数不可配置 | 代码仍透传，配置无此键 |
