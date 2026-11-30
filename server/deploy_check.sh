#!/usr/bin/env bash
# zhuikan.net 自动部署：单一 checkout /data1/htdocs/zhuikan.net 每 5 分钟 ff-pull
# 官网/端点文件 nginx 直接读盘，拉下来即生效；nginx conf 有变更则同步 + reload
# cron:  */5 * * * * /data1/htdocs/zhuikan.net/server/deploy_check.sh >> /tmp/zhuikan-net-deploy.log 2>&1
set -u

REPO=/data1/htdocs/zhuikan.net
CONF_DST=/data1/conf/nginx/conf.d/zhuikan.net.conf

before=$(git -C "$REPO" rev-parse HEAD)
if ! git -C "$REPO" pull --ff-only -q; then
  # 失败典型因：VPS 上直接改过文件（README 明令禁止）——静默卡住比报错更糟，显式退出
  echo "$(date -Is) git pull FAILED（checkout 有本地改动或不可 ff）——本次部署跳过，需人工处理"
  exit 1
fi
after=$(git -C "$REPO" rev-parse HEAD)

if [ "$before" = "$after" ]; then
  exit 0
fi
echo "$(date -Is) pulled $before..$after"

if git -C "$REPO" diff --name-only "$before" "$after" | grep -q '^server/zhuikan.net.nginx.conf$'; then
  [ -f "$CONF_DST" ] && cp "$CONF_DST" "$CONF_DST.bak"
  cp "$REPO/server/zhuikan.net.nginx.conf" "$CONF_DST"
  if docker exec nginx nginx -t; then
    docker exec nginx nginx -s reload
    rm -f "$CONF_DST.bak"
    echo "$(date -Is) nginx conf updated + reloaded"
  else
    # 坏 conf 不能留在 conf.d——否则下一次无关的 reload/restart 就会拿它起nginx
    [ -f "$CONF_DST.bak" ] && cp "$CONF_DST.bak" "$CONF_DST"
    echo "$(date -Is) nginx -t FAILED, conf 已回滚，旧 conf 继续运行；需人工修复"
  fi
fi
