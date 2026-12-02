# 火柴人跑酷游戏 — 部署包

把游戏部署到 Parker 自己的服务器、以 `https://yurizyf.xfane.com/ssb` 对外访问的完整发布包：
静态游戏文件 + 一个纯 Python 标准库后端（云端存成绩、唯一名字、排行榜）。

## 包里有什么

| 路径 | 内容 |
|---|---|
| `server/app.py` | 后端服务：纯 Python 3 标准库（不需要 pip 装任何东西）。托管静态文件，并提供查名/注册/改名/提交成绩/排行榜/最佳成绩 API，数据存 SQLite。 |
| `server/requirements.txt` | 说明文件：无第三方依赖。 |
| `public/` | 静态文件目录。已放入最新版 v16（build 5b13c4f4）的 `index.html`（69,904 字节，2026-12-01）及三个动作语音文件；不再是占位页，部署前逐文件校验过与 v16 源一致。 |
| `deploy.sh` | 服务器部署脚本（谨慎版）：先打印必看文件并停下，确认后才正式部署，并创建 systemd 服务 `ssb-game`。 |
| `nginx-ssb.conf.snippet` | nginx `/ssb` 反向代理示例片段（示例，必须按必看文件规定调整后再用）。 |

## 前置条件

- 服务器上先读完 `/root/AI的第一步必看`，后续一切以它的规定为准（技术栈、端口、目录、反代方式若与本包冲突，先确认再动）。
- 服务器有 Python 3（后端只用标准库）。
- 有 systemd（部署脚本用它常驻后端服务）。
- `yurizyf.xfane.com` 已解析到这台服务器、HTTPS 证书可用（在必看文件/现有配置里确认）。

## 部署步骤

1. **读必看文件（硬性第一步）**
   把整个包上传到服务器后，先运行：
   ```bash
   bash deploy.sh
   ```
   它只会找到并打印 `/root/AI的第一步必看`（文件或目录形式都可以），然后停下。仔细读完、确认与本包做法无冲突。
2. **游戏文件已就位（无需再放）**
   最新版 v16（build 5b13c4f4）的全部静态文件已在包里的 `public/`（`index.html` 69,904 字节 + 三个语音文件），2026-12-01 已逐文件校验与 v16 源一致。v16 含 v14 性能优化、v15 手机排版修复及 v16 积分纯文字、浪子顶部、障碍金币自顶部刷新。若以后更新游戏版本，再把新导出的文件复制进 `public/` 覆盖。注意所有资源引用必须是相对路径，这样在 `/ssb` 子路径下才不会 404。
3. **正式部署**
   ```bash
   DEPLOY_REVIEWED=1 bash deploy.sh
   ```
   脚本会：建应用目录（默认 `/opt/ssb-game`，已有数据库会先备份一份）→ 复制后端和静态文件 → 创建并启动 systemd 服务 `ssb-game`（后端只监听本机 `127.0.0.1:18080`）→ 做一次本机 API 自检。
4. **配反向代理**
   参考 `nginx-ssb.conf.snippet`，按必看文件的规定把 `location /ssb/` 加到该域名的 nginx 配置里（改前备份、`nginx -t` 通过再 reload）。关键点：`proxy_pass` 后不要带路径，后端需要收到完整的 `/ssb/...` 路径。
5. **验证**（见下一节）。

## 验证清单

打开 https://yurizyf.xfane.com/ssb ，逐项确认：

- [ ] 首屏是干净的游戏页（开始按钮），设置/说明在面板里。
- [ ] 能正常玩一局，资源无 404，语音/音效正常。
- [ ] 第一次进入按提示设一个名字：先试一个已被占用的名字，应被明确告知已被使用；再设一个新名字，应注册成功。
- [ ] 玩完一局提交成绩，排行榜（Top 50）里能看到自己的注册名和这条成绩。
- [ ] 换一台设备/浏览器打开排行榜，数据还在（说明存到了云端，不是本地）。
- [ ] 在设置里改名成功后，排行榜上的历史成绩跟着显示新名字。
- [ ] 重启服务（`systemctl restart ssb-game`）后数据仍在。

## 数据与备份

- 全部数据在一个 SQLite 文件里：部署后位于 `/opt/ssb-game/data/ssb.db`（两张表：`players` 玩家与唯一名字、令牌哈希；`scores` 成绩）。
- **备份就是拷这个文件**。建议先停服务或用 sqlite3 的 `.backup` 再拷，避免拷到写一半的文件：
  ```bash
  systemctl stop ssb-game
  cp /opt/ssb-game/data/ssb.db /path/to/backup/ssb-$(date +%F).db
  systemctl start ssb-game
  ```
- 建议每天/每周备一份、保留最近若干份；恢复时把备份文件拷回原路径再启动服务即可。

## 常用运维命令

```bash
systemctl status ssb-game     # 看状态
journalctl -u ssb-game -f     # 看日志
systemctl restart ssb-game    # 重启
```

## 说明

- 玩家身份：不用登录、不用密码；名字全服唯一靠服务器注册 + 设备本地令牌实现，服务器只存令牌哈希。玩家清掉浏览器数据会丢失名字归属，这一点要在游戏说明里提前讲清。
- 后端配置走环境变量：`SSB_PORT`、`SSB_DB_PATH`、`SSB_BASE_PATH`、`SSB_PUBLIC_DIR`（systemd 服务文件里已设好，一般不用改）。
