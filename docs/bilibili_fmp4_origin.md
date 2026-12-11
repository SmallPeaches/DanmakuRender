# B站 fmp4 原画探测（绕过强制二压）

> 相关文档：[使用文档](usage.md) · [更新说明](CHANGELOG.md)

## 要解决的问题

B站 会对观看人数较多的直播间开启**强制二压**：开播几分钟后，取流接口
`getRoomPlayInfo` 的“原画”档（`qn=10000`）不再返回源流，而是返回 1080P 的
蓝光转码流——URL 路径里带 `_bluray` / `_prohevc` 等画质后缀。此时重新取流
只能拿到 1080P。

## 方法

思路来自 BililiveRecorder issue #796：**部分 CDN 节点对 fmp4 HLS 不校验 URL 签名**，
把地址里的画质后缀去掉、不带任何参数访问，拿到的就是真原画；而且这类地址里
没有 `expires`，不会在 60 分钟后断流。

```
API 返回：.../live_a4k2q_Shn1pVd_5vi9c_bluray/index.m3u8
改为：    .../live_a4k2q_Shn1pVd_5vi9c/index.m3u8      ← 真原画
```

会被去掉的后缀：`_bluray`、`_prohevc`、`_proav1`、`_av1`、`_2500`、`_1500`、
`_4000`、`_8000`（锚定在 `/index.m3u8` 或 `.m3u8` 之前）。

## 实现与优先级

`DMR/LiveAPI/bilibili.py` 在正常取流之后按以下规则工作：

1. **用户配置优先**：
   - 若用户指定了与 `fmp4` 不兼容的 `stream_type`（如 `flv`、`flv-avc`），或显式指定了非原画 `quality`（如 `400`），直接跳过探测；
   - 若用户指定了 `stream_cdn` 或 `stream_type`（如 `fmp4-hevc`、`hevc`），只收集并探测符合用户要求的节点与编码；
   - 最终选流时严格只在符合用户 `stream_cdn` / `stream_type` / `quality` 要求的候选内选择，不因追求原画而突破用户配置，也不改写用户配置的 `engine`。
2. **普通原画优先于探测原画**：
   - 若接口本身已返回满足用户条件的普通原画（`suffix=origin`），直接跳过探测并使用普通原画；其中存在 `AVC FLV` 原画时最优先（避免 HLS 丢分片导致丢帧），否则优先 `fmp4` 原画；
   - 仅当不存在满足条件的普通原画时，才从接口返回里收集满足条件的 fmp4 `host + base_url`，去掉画质后缀并**不带任何 query** 请求 `index.m3u8`，校验：
     - HTTP 200
     - 内容以 `#EXTM3U` 开头
     - 至少有一个分片
     - **首个分片** 返回 200/206（防止拿到空壳播放列表）
   - 校验通过即作为探测原画录制；若首轮未命中，再取一次接口换一批 CDN 节点重试；
   - 普通原画与探测原画均不存在时，按最高可用画质回退录制（保留 `pro*` 优先及容器偏好）。

探测最多尝试 12 个地址、总耗时上限 8 秒。

## 实测（2026-11-29，房间 3770753）

- 接口此时只返回 `1920x1080` 的 `bluray` / `prohevc`；
- 去后缀后在 `cn-jsyz-ct-03-101 / 102` 节点拿到：

  ```
  ffmpeg: h264 (High), 2560x1440 @ 8903 kbps, 59.94 fps
  ```

- 连续拉流 20 秒无任何 403/错误；
- 24 个 host/编码组合里 10 个可用；`d1--cn-gotcha208/209` 等节点仍返回 403；
- `requests` 无法代替校验：有的节点播放列表返回 200，但里面没有分片。

## 日志

```
Bilibili 3770753: fmp4 原画探测成功 cn-jsyz-ct-03-101.bilivideo.com avc -> ['live_a4k2q_Shn1pVd_5vi9c', 'index.m3u8']
```

探测失败时只打 `debug`，不影响正常录制。

## 开关

在配置 `download_args.live.stream_option` 中设置 `bili_origin_probe`：

- 默认 `True`（开启）；
- 关闭：在任务配置或 `configs/global.yml` 的 `stream_option` 下设为 `bili_origin_probe: False`。

## 已知限制

- **只有 fmp4 流可用**；只有 FLV 流的直播间（或指定了 `stream_type: flv`）不适用。
- 成功率取决于 CDN 节点，工具会自动挑能用的；个别房间可能全部 403。
- 这属于绕过 CDN 鉴权的做法，B站 可能随时修复；失效时自动回退到接口返回的流。
- 探测会增加启动时的几次 CDN 请求（失败时最多约 8 秒），但不会影响已有录制。
