#!/bin/sh
# 启用仓库自带的 git 钩子 (scripts/git-hooks/)。每个克隆跑一次。
#
# 用 core.hooksPath 指向仓库内目录, 而不是复制到 .git/hooks —— 更新钩子只需
# 改仓库文件, 所有人下次提交自动生效。

set -e
repo_root=$(git rev-parse --show-toplevel)
chmod +x "$repo_root/scripts/git-hooks/"* 2>/dev/null || true
git -C "$repo_root" config core.hooksPath scripts/git-hooks
echo "已启用 scripts/git-hooks (core.hooksPath)"
echo "跳过版本递增: SKIP_VERSION_BUMP=1 git commit ..."
