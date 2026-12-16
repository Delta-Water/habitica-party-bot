<div align="center">

[English](/README/README_en.md)

</div>

# Habitica Party Bot

面向 Habitica 小队的轻量自动化运维脚本，支持成员活跃度检测与自动清理、旅馆休假宽限、邀请队列对账与自动拉新、被移除老成员私信自助重邀、机器人防卡副本与自动发车，以及每日小队简介更新。

## 主要功能

- **批量接口与合规限流**：通过 `GET /api/v3/groups/party/members?includeAllPublicFields=true` 单次拉取全部成员活跃与旅馆状态，内置请求节流与 `429 Retry-After` 自动退避。
- **不活跃清理与三重防误踢**：默认超过 `30` 天未活跃自动移除，旅馆休息（Resting in the Inn）成员享有 `60` 天宽限期；自动排除机器人自身、当前小队队长与 `HABITICA_EXEMPT_USER_IDS` 白名单。
- **邀请队列对账、迎新与自动拉新**：通过 `state/invite_queue.json` 自动收敛已加入（发送简短欢迎）、已入他队、已注销（404）与已失效邀请，安全邀请 `looking-for-party` 玩家。
- **私信自助重邀（防滥用有界设计）**：轮询 `GET /api/v3/inbox/messages`，被移除老成员发送任意私信即可自动重发小队邀请；内置首次运行水位线、180 天有效期、单人最多自动重入 2 次、24 小时冷却、他队检测与满员保护。
- **机器人防卡副本与自动发车**：自动维持机器人常驻旅馆并自动拒绝待表态副本邀请；支持按规则（默认次日 `15:00 UTC` 或满 `10` 小时且当日活跃成员基本表态完毕）自动 `force-start` 副本。
- **每日更新小队简介**：拉取每日一句（含内置降级文案）并更新真实成员活跃榜（自动隐藏机器人自身，标注 `(Resting)`）。
- **日志轮转与敏感头脱敏**：日志自动轮转，响应错误日志自动脱敏 `Set-Cookie`、`x-api-key` 等敏感头。

## 快速开始

1. **安装依赖**（推荐 Python 3.10+）

   ```bash
   pip install -r requirements.txt
   ```

2. **配置环境变量**

   复制 `.env.example` 为仓库根目录 `.env` 并填写配置（兼容旧路径 `scripts/.env`，根目录优先）：

   ```env
   HABITICA_USER_ID=机器人用户ID
   HABITICA_API_KEY=机器人API密钥
   HABITICA_INACTIVE_DAYS=30
   HABITICA_RESTING_INACTIVE_DAYS=60
   HABITICA_EXEMPT_USER_IDS=受保护用户ID1,受保护用户ID2
   ```

   > **权限提示**：Habitica API 要求**小队队长**权限才能更新小队简介、移除成员、取消过期邀请及强制开启副本。请将机器人账号设为小队队长，并将个人主号加入 `HABITICA_EXEMPT_USER_IDS`。

3. **运行与定时调度建议**

   - **每日任务**（如每天 `00:00 UTC`）：执行 `python start.py`（顺序运行 `manage_members.py` 与 `update_description.py`）。
   - **周期轮询**（如每 15 分钟）：执行 `python scripts/poll_party.py`（机器人旅馆/副本防卡、自动副本发车、私信自助重邀；空闲时仅消耗 2 次 GET）。

4. **运行单元测试**

   ```bash
   python -m unittest discover -s tests -v
   ```
