# zhuikan.net 站点

全部部署在**同一台 VPS**（nginx in Docker + certbot），**零后端进程**——
更新端点是纯静态文件服务，插件上报数据经 nginx access_log 进统计管线：

```
zhuikan.net/
  public/            # 官网（nginx root 指到 checkout 的 public/ 子目录）
    index.html / *.html / style.css / favicon.svg
  server/
    latest.json            ★ 事实源：改它 = 发新版本公告（改完 git push 生效）
    versions.json          （cron 生成，不跟踪入 git）/v1/versions 数据源
    zhuikan.net.nginx.conf nginx 配置（/data1/conf/nginx/conf.d/）
    deploy_check.sh        cron */5min：ff-pull + conf 变更自动 reload nginx
    fetch_versions.py      cron */30min：npm dist-tags → versions.json
    report_stats.py        cron 每日：轮转 jsonl → markdown 报表 → push 私有仓
```

数据管线：

```
插件 GET /v1/check?pkg=..&version=..&companions=..
  → nginx 发静态 latest.json（query 落进 /data1/log/nginx/news-update.jsonl，含完整来源 IP）
  → report_stats.py 每日轮转解析 → state.db 首装追踪
  → reports/{日,weekly/周,monthly/月}.md push → github.com/terry2010/zhuikan-stats（private）
```

## 一、DNS（已完成）

`zhuikan.net` / `www` / `news-update` 三条 A 记录 → VPS IP。

## 二、git 拉代码 + 报表仓

```bash
git clone https://github.com/terry2010/zhuikan.net.git /data1/htdocs/zhuikan.net

# 私有报表仓：VPS 生成 deploy key（只授权 zhuikan-stats 一个仓的写权限）
ssh-keygen -t ed25519 -f /root/.ssh/zhuikan-stats -N ''
cat /root/.ssh/zhuikan-stats.pub   # → GitHub 仓 Settings → Deploy keys → Add（勾 write）
GIT_SSH_COMMAND='ssh -i /root/.ssh/zhuikan-stats -o IdentitiesOnly=yes' \
  git clone git@github.com:terry2010/zhuikan-stats.git /data1/service/zhuikan-stats
# 持久化该 key：/root/.ssh/config 加
#   Host github.com-stats
#     HostName github.com
#     IdentityFile /root/.ssh/zhuikan-stats
# 然后 git -C /data1/service/zhuikan-stats remote set-url origin git@github.com-stats:terry2010/zhuikan-stats.git
```

## 三、签证书 + 放 nginx 配置（certbot webroot）

```bash
certbot certonly --webroot -w /data1/webroot \
  -d zhuikan.net -d www.zhuikan.net -d news-update.zhuikan.net

cp /data1/htdocs/zhuikan.net/server/zhuikan.net.nginx.conf /data1/conf/nginx/conf.d/zhuikan.net.conf
docker exec nginx nginx -t && docker exec nginx nginx -s reload
```

续期全自动：`/etc/cron.d/certbot` 每 12h renew + `sync-certs.sh` deploy hook
拷证书到 `/data1/certs/` 并 reload 容器。

## 四、cron 三条

```
*/5  * * * * /data1/htdocs/zhuikan.net/server/deploy_check.sh >> /tmp/zhuikan-net-deploy.log 2>&1
*/30 * * * * /usr/bin/python3 /data1/htdocs/zhuikan.net/server/fetch_versions.py >> /tmp/zhuikan-versions.log 2>&1
0 0 * * * /usr/bin/python3 /data1/htdocs/zhuikan.net/server/report_stats.py >> /tmp/zhuikan-stats.log 2>&1
```

report_stats.py 同日任意次运行安全：切片按轮转时刻命名不覆盖，报表按每条记录的
北京日期归桶——盘中手动跑（或加 cron 时间点）会连 live 日志一起统计，刷新当天
"（进行中）"报表；00:00 的例行跑同时定稿昨日报表。手动/并发触发有文件锁
（`/tmp/zhuikan-stats.lock`）——已有实例在跑时后来者直接跳过，不会并发轮转/推送。

**手动刷新统计**：调 zhuikan-api 的 `POST https://api-site.zhuikan.com/stats-refresh`
（`Authorization: Bearer $ZK_DATA_UPLOAD_TOKEN`，频控 1/min）写
`/data1/service/zhuikan-api/.stats_requested` 旗标，zhuikan-api 的 root cron
`deploy_check.sh` 下一分钟消费并执行本脚本。管理后台顶栏「📊 刷新统计」按钮走
zhuikan-stats 仓的 GitHub CI（`.github/workflows/stats-refresh.yml`）回调同一端点。
RetroVid 段数据源可用时，0 行的北京日也会生成 0 数据报表（近 32 天窗口内补齐），
只有数据库/表都不可用才整体跳过该段；报表合并桌面端 `retrovid_checks` 与 Android
专用表 `retrovid_android_checks`，并在日/周/月报中拆分桌面端与 Android 独立安装数。

## 五、发新版本公告

**改仓库里的 `server/latest.json` 然后 push**（不要在 VPS 上直接改——
会弄脏 checkout 导致 ff-pull 卡住）：

```json
{ "latest": "1.3.0", "url": "https://github.com/.../releases/tag/v1.3.0",
  "notes": "一句话公告（阅读器横幅显示，≤200 字符纯文本）",
  "companions": { "dsh-rss-news-zhuikan": { "latest": "0.3.0" } } }
```

nginx 每请求重读文件，deploy_check 拉下来即生效。官网版本徽标不用管——
`fetch_versions.py` 每 30 分钟从 npm 自动刷新 versions.json。

## 六、自检

```bash
curl -I https://zhuikan.net/                        # 官网 200
curl https://news-update.zhuikan.net/healthz        # {"ok":true}
curl https://news-update.zhuikan.net/v1/versions    # 4 个包版本（需先跑过一次 fetch_versions.py）
curl https://news-update.zhuikan.net/v1/check       # latest.json 内容
curl 'https://news-update.zhuikan.net/v1/check?pkg=dsh-rss-news-daily&version=1.2.0&companions=%7B%7D'
tail -1 /data1/log/nginx/news-update.jsonl          # 应看到带 args 的 jsonl 行，ip 是完整来源 IP
```

看报表：github.com/terry2010/zhuikan-stats 的 `reports/` 目录（日报 `YYYY-MM-DD.md`、
周报 `weekly/YYYY-Www.md`、月报 `monthly/YYYY-MM.md`，README 自动索引，git log 即历史）。

## 隐私口径

- 落盘 IP 为完整来源 IP（`$remote_addr`，未截断），只存在于 VPS `/data1/log/nginx/` 切片与 state.db
- 轮转出的 `news-update.jsonl.*` 切片保留 180 天自动删（report_stats.py 内清理）
- state.db 存 iid/来源 IP + 首见日期（永久留存，统计口径需要），在私有仓目录且被 .gitignore 排除
