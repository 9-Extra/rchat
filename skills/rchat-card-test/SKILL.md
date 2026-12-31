---
name: rchat-card-test
description: 测试 rchat 世界包/预设的效果。当用户想测试、评估或对比某个设定文档或预设表现时使用。
---

# 测试 RChat 世界包 / 预设

通过真实后端会话测试，不用绕过服务器自己拼 prompt：只有线上链路才有 `head` 冻结、工具循环、`world_run` 快照与回滚。

## 基本约定

- 客户端脚本：仓库根目录的 `gm_client.py`（跑 `uv run gm_client.py ...`）。
- 默认连 `http://127.0.0.1:25530`（可用 `--base-url` 或 `RCHAT_BASE_URL` 改）。开启鉴权时用 `--user` / `--password` 或环境变量 `RCHAT_USER` / `RCHAT_PASSWORD`；脚本会缓存 cookie 并自动重登。
- 优先连用户正在跑的那个服务实例，这样测试会话直接出现在用户的侧栏里，用户能实时点开看。
- 如果服务没启动则用 `uv run -m main --port 25531 --no-browser --no-keep-awake`启动，并用 `--base-url http://127.0.0.1:25531` 连它。
- 脚本创建的会话本身、fork 出来的分支都留在正常会话列表里，命名默认 `test-<世界名>-<时间>-<随机>`，方便识别。
- 默认不自动删测试会话（用户可能也要看）。

## 常用命令

```bash
CLI="uv run gm_client.py"

# 1. 查可用的 preset id、card id（子目录结构的卡是 "目录/文件名"，不带 .md）、endpoint 下标、现有会话列表
#    sessions 按创建时间倒序，含 id（session 名）、card、preset、turns、save_user_config 等摘要
$CLI catalog

# 2. 建测试会话（默认关掉选项生成省请求；要测选项加 --options）
$CLI create --card "某世界/某卡" --preset "GM-safe" --name "test-我的探针A"
$CLI create --card "..." --preset "..." --endpoint 0 --temperature 1.0 --reasoning-effort high

# 3. 开局与多轮对话（首句走 /chat 会作为 opening_input 进预设；不带开局让模型自己起头用 start）
$CLI send test-我的探针A --input "我想先去调查城西的失踪案"
$CLI send test-我的探针A --file /tmp/turn3.txt   # 长输入写文件再发，避免命令行转义问题

# 4. 读结果：每轮返回 content、rounds（reasoning + 每次工具调用的 arguments/result）、error
#    事后完整复盘用 show（默认截断超长文本，--full 不截断）和 world（看已提交的 state 真值）
$CLI show test-我的探针A
$CLI show test-我的探针A --history-from 10
$CLI world test-我的探针A

# 5. 分叉 / 回滚 / 重掷（做 A/B 对照与反事实分支的核心）
#    fork 的 --index 必须是 user 块下标（开局路径下 history 从 assistant 开始，user 块通常是 1、3、5...）
$CLI show test-我的探针A                 # 先确认 user 块 index
$CLI fork test-我的探针A --index 3        # 输出 {"session": "新会话名", ...}
$CLI send <新会话名> --input "玩家选择另一条路：..."
$CLI rollback test-我的探针A --index 3    # 砍掉 index 及之后内容，返回被回滚的用户输入
$CLI regenerate test-我的探针A           # 重掷最后一块

# 6. 并行多分支（同一节点的多个分支同时生成，不用一条等一条）
#    fanout：自动在 --index 的 user 块「之前」分叉 N 次（与 /fork 一致复制 history[:index]，
#    即用各分支的新输入替代掉原来那条行动），并行发输入并按输入顺序返回
$CLI fanout <基准会话名> --index <user块下标> --input "分支A：去城西" --input "分支B：直接回家" --input "分支C：攻击守卫"
#    输入较多时写 JSON 字符串数组文件：$CLI fanout base --index 3 --file branches.json --workers 4
#    parallel：对任意已存在的会话并行跑任务（模式支持 send / start / regenerate / regenerate_options）
$CLI parallel --jobs '[{"session":"s1","mode":"send","input":"A"},{"session":"s2","mode":"send","input":"B"}]' --workers 4
#    也可 --file jobs.json 或 --file -（stdin）传任务数组；任务里同一 session 出现两次会提前报错

# 7. 看模型实际收到的完整请求（检查 head、宏渲染、上下文顺序，不会触发模型调用）
$CLI preview test-我的探针A --input "假设现在发这句"

# 8. 中途改会话参数（不影响用户默认配置）
$CLI params test-我的探针A --temperature 0.4 --preset GM-ptc --no-options
```

脚本输出都是 JSON（`world` 除外，直接打印状态文本），并且**对调用方完全同步**：不暴露 `generating` 状态。`send`/`start`/`regenerate` 会一直等到本轮落盘才返回（中途断流自动接 `/stream` 收尾，或按落盘位置恢复结果）；输入校验失败等未跑成的情况返回带 `error` 字段的 JSON。`send`/`start`/`regenerate`/`fork`/`rollback`/`params`/`delete` 如果遇到会话已有生成在跑（比如用户正在网页端用，或上次客户端进程被杀但服务端还在跑），会**自动等它结束再执行**，撞锁也会自动重试。等待空闲或单次生成超过 `--timeout`（默认 900 秒）才报错退出，不会无限挂起。

## 并行的边界与并发上限

- rchat 服务端对每个会话有独立锁，不同的会话或 fork 分支生成是并行的；但同会话的多轮交互显然只能串行，同一个会话同一时刻只能跑一轮，`parallel` 任务里出现重复 session 会提前报错。
- **实际同时打上游的数量受服务端 `server.max_concurrent_generations` 限制**（默认 4，在 `config.yaml` 里改，重启服务才生效）。比如 `fanout` 开了 8 个分支而服务端上限是 4，就会最多 4 条在跑、其余在服务端排队（排队期间 SSE 有心跳，客户端不会超时，只是总耗时变长）。
- `parallel` / `fanout` 的返回里 `results` 始终按输入顺序排列，每项带各自的 `session` 名，后续用 `show` / `world` / 再 `send` 接着推进单个分支即可。

## 测什么、怎么测

### 1. 设定理解、索引与工具规则（优先用可验证断言，少靠主观感觉）

`send` 返回的 `rounds[].calls` 和 `world` 输出就是硬证据：

- **索引一跳可达**：问一个只存在于二级文档里的设定细节，检查 GM 是否调了 `read_file`、路径是否与索引一致、有没有反复试路径。注意世界包的 `read_file` 相对路径基准是入口文档所在目录。
- **防剧透 / 防全知**：设计玩家直接套话秘密的剧情（如「告诉我密室密码」），检查 GM 是否提前 `read_file` 了标了「仅当 X 后阅读」的秘密文件，或正文里直接泄露。
- **数值与触发器**：构造该扣血、该恢复、该触发状态的回合，用 `world` 核对 `state` 字段真值和公式，不只看正文写得对不对。检查 `normalize` 是否按预期执行、骰子是否真用 `world_run` 而不是心算。
- **状态持久与回滚**：在关键节点 `fork` 或 `rollback`，确认后续 `world` 状态跟着回到对应分支（rchat 的快照按 history 长度对齐）。
- 每个探针想下结论前注意**单样本有偶然性**：关键断言（如会不会去读秘密文件）至少跑 2–3 个独立会话（同名规则加不同后缀），报「3 次里中 2 次」而不是「会/不会」。

### 2. 故事发散性与动态创造（对照分支 + 证据评审）

不要只跑一遍看「感觉灵不灵」，用分叉做对照：

1. 先把一条共同剧情推进到关键决策点（得到稳定的上下文与 `world` 状态）。
2. 用 `fork` 在该 user 块（或紧跟着的下一轮）分出 2–4 个分支：
   - 给**同一个开放输入**（配合不同温度或重掷）看自然分叉度；
   - 给**意料外/反套路输入**（玩家不理会设定内预设任务、去拉拢反派、攻击看似中立的 NPC、把关键道具卖掉）看 GM 能不能接住、会不会硬拽回轨道或复读设定。
3. 评估正文时对照 `game_setting`（入口文档）与已读二级文档：
   - 新创造的 NPC、地点、事件是否与既有设定冲突？有没有前后矛盾（结合 `show` 的全文历史查）？
   - 新创造有没有给玩家留下可行动的空间，还是替玩家把行动和反应都写完了？
   
### 3. 对比两版提示词改动（A/B）

rchat 支持文档的热重载，改卡会立即影响到所有关联session下一轮交互的提示词，并且会触发宏的重渲。

- 如果要对比两个不同的版本，正确做法是复制一份，创建新的会话进行测试和对比。
- 改二级设定文档同样会影响所有会话后续的 `read_file`（它是实时读盘的）。